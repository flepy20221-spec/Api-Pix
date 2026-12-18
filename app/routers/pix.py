import logging
import math
import re
import sqlite3
import sys
import traceback
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel

from app import journal
from app.journal import history as _history
from app.core import (
    fluxo_pix_por_chave,
    _ensure_auth,
    _parse_body,
    poll_status,
    fluxo_pix_por_contato,
    post_pix_payment_by_key,
    get_pix_contact_overview,
    get_pix_keys,
    get_pix_participants,
    get_creditcards,
    get_balance,
    build_integrity_hash,
    PixError,
    PixPreparationError,
    _reference,
)
from app.models.schemas import (
    KeyType,
    PixAmount,
    PixKeyRequest,
    PixContactRequest,
    PixResponse,
    BalanceResponse,
    PixLookupResponse,
    HistoryResponse,
    TransactionRecord,
    IntegrityHashResponse,
)
from app.responses import PrettyJSONResponse
from app.utils.pix_keys import normalize_pix_key_value

router = APIRouter(prefix="/pix", tags=["Pagamentos PIX"])
log = logging.getLogger("recargapay.pix")


def _format_brl(amount: str) -> str:
    """Formata um valor decimal como moeda brasileira sem caracteres especiais."""
    try:
        value = Decimal(str(amount)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return f"R$ {amount}"

    formatted = f"{value:,.2f}"
    formatted = formatted.replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {formatted}"


def _as_float(value) -> float:
    try:
        number = float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        number = math.nan
    if not math.isfinite(number):
        raise HTTPException(502, "Saldo inválido na resposta do provedor.")
    return number


def _format_receiver(
    receiver: dict,
    key_type: str | None = None,
    key_value: str | None = None,
) -> dict:
    """Mantém somente os dados públicos e úteis do destinatário."""
    owner = receiver.get("owner") if isinstance(receiver.get("owner"), dict) else {}
    account = receiver.get("account") if isinstance(receiver.get("account"), dict) else {}

    institution = {
        "name": account.get("participantName"),
        "ispb": account.get("participant"),
        "branch": account.get("branch"),
        "account_number": account.get("accountNumber"),
        "account_type": account.get("accountType"),
    }

    return {
        "name": owner.get("name"),
        "document": owner.get("taxIdNumber"),
        "owner_type": owner.get("type"),
        "same_owner": owner.get("isSameOwner"),
        "key": key_value or receiver.get("key"),
        "key_type": key_type or receiver.get("keyType"),
        "institution": (
            institution
            if any(value is not None for value in institution.values())
            else None
        ),
    }


def _format_balance_response(result: dict) -> dict:
    """Resume o saldo e remove do retorno todas as contas internas zeradas."""
    if not isinstance(result, dict) or "amount" not in result:
        raise HTTPException(502, "O provedor não retornou o saldo.")
    accounts = result.get("accounts", {})
    if not isinstance(accounts, dict):
        raise HTTPException(502, "Contas inválidas na resposta do provedor.")
    sources = []

    for source_id, source in accounts.items():
        if not isinstance(source, dict):
            raise HTTPException(502, "Origem de saldo inválida.")

        amount = _as_float(source.get("amount", 0))
        blocked = _as_float(source.get("blocked", 0))
        if amount == 0 and blocked == 0:
            continue

        tags = source.get("tags") if isinstance(source.get("tags"), list) else []
        sources.append({
            "id": source_id,
            "amount": amount,
            "blocked": blocked,
            "formatted_amount": (
                source.get("formattedAmount") or _format_brl(source.get("amount", 0))
            ),
            "tags": [str(tag) for tag in tags],
        })

    sources.sort(key=lambda source: abs(source["amount"]), reverse=True)

    available = _as_float(result["amount"])
    blocked = _as_float(result.get("blocked", 0))
    return {
        "success": True,
        "message": "Saldo consultado com sucesso.",
        "wallet_available": bool(result.get("walletOk", False)),
        "balance": {
            "available": available,
            "blocked": blocked,
            "available_for_discounts": _as_float(
                result.get("amountForDiscounts", available)
            ),
            "currency": str(result.get("currency") or "BRL"),
            "formatted_available": (
                result.get("formattedAmount") or _format_brl(available)
            ),
            "formatted_blocked": (
                result.get("formattedBlocked") or _format_brl(blocked)
            ),
        },
        "sources": sources,
    }


def _format_lookup_response(result: dict, key_type: str, key_value: str) -> dict:
    """Converte a consulta de chave em uma resposta curta e previsível."""
    try:
        pix_id = _reference(result, "id")
        receiver = result.get("receiver")
        if not isinstance(receiver, dict) or result.get("success") is False:
            raise ValueError
        owner = receiver.get("owner")
        name = owner.get("name") if isinstance(owner, dict) else None
        key = receiver.get("key")
        if not any(isinstance(field, str) and field.strip() for field in (name, key)):
            raise ValueError
    except (AttributeError, ValueError):
        raise HTTPException(502, "O provedor não confirmou o destinatário.") from None
    return {
        "success": True,
        "found": True,
        "message": "Chave Pix encontrada.",
        "pix_id": pix_id,
        "receiver": _format_receiver(
            receiver,
            key_type=key_type.upper(),
            key_value=key_value,
        ),
    }


def _get_receipt_url(result: dict) -> str | None:
    """Extrai somente o link do comprovante do retorno interno do provedor."""
    actions = result.get("callToActions", [])
    if not isinstance(actions, list):
        return None

    for action in actions:
        if not isinstance(action, dict):
            continue
        url = action.get("url")
        right_url = (
            action.get("right", {}).get("url")
            if isinstance(action.get("right"), dict)
            else None
        )
        candidate = right_url or url
        if isinstance(candidate, str) and ("voucher" in candidate.lower() or "receipt" in candidate.lower()):
            return candidate
    return None


def _get_transaction_status(result: dict, pix_id: str) -> str:
    """A revisão e a resposta inicial exigem a mesma evidência terminal."""
    status = str(result.get("status", "")).strip().lower()
    title = str(result.get("title", "")).strip().lower()
    action = str(result.get("action", "")).strip().lower()
    if action == "require-pin" or status == "pending_authentication":
        return "pending_authentication"
    if result.get("done") is not True or status in {"pending", "processing", "queued"}:
        return "processing"

    receipt = _trusted_receipt(result)
    try:
        order = _reference(result, "orderId")
    except ValueError:
        order = None
    negative = any(word in title for word in (
        "não realizado", "não foi realizado", "nao realizado", "nao foi realizado",
        "não concluído", "falhou", "cancelado", "recusado", "insuficiente",
    ))
    if status in {"failed", "rejected", "cancelled", "canceled"}:
        # Indícios contraditórios não autorizam uma segunda transferência.
        if order or _get_receipt_url(result) or "pix feito" in title or "pix realizado" in title:
            return "processing"
        return "failed"
    if result.get("success") is False or result.get("currency", "BRL") != "BRL":
        return "processing"
    if negative or status not in {"1", "100", "101", "approved", "completed", "success"}:
        return "processing"
    try:
        _reference({"id": pix_id}, "id")
    except ValueError:
        return "processing"
    return "completed" if order or receipt else "processing"


def _format_pix_response(tx: dict) -> dict:
    """Converte a resposta extensa do provedor em um contrato curto e previsível."""
    receiver = tx.get("receiver") if isinstance(tx.get("receiver"), dict) else {}
    result = tx.get("result") if isinstance(tx.get("result"), dict) else {}

    status = _get_transaction_status(result, tx.get("pix_id")) if tx.get("success") is True else "processing"
    completed = status == "completed"
    retry_safe = status == "failed"
    messages = {
        "completed": "Pix realizado com sucesso.",
        "pending_authentication": "Pix aguardando autenticação.",
        "failed": "Não foi possível concluir o Pix.",
        "processing": "Pix enviado e em processamento.",
    }

    key_value = tx.get("key_value") or receiver.get("key")
    key_type = tx.get("key_type") or receiver.get("keyType")
    currency = "BRL"

    return {
        "success": completed,
        "message": messages[status],
        "retry_safe": retry_safe,
        "uncertain": not completed and not retry_safe,
        "transaction": {
            "status": status,
            "amount": {
                "value": str(tx.get("amount", "0.00")),
                "currency": currency,
                "formatted": _format_brl(tx.get("amount", "0.00")),
            },
            "payment_method": tx.get("payment_method", "WALLET"),
            "receipt_url": _trusted_receipt(result) if completed else None,
            "created_at": tx.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            "references": {
                "pix_id": tx.get("pix_id", ""),
                "cart_id": tx.get("cart_id", ""),
                "run_id": tx.get("run_id", ""),
                "order_id": result.get("orderId") if isinstance(result.get("orderId"), (str, int)) else None,
            },
        },
        "receiver": _format_receiver(
            receiver,
            key_type=key_type,
            key_value=key_value,
        ),
    }


def _sanitized_stack() -> str:
    """Log frame locations only; exception messages may contain credentials/PII."""
    frames = traceback.extract_tb(sys.exc_info()[2])
    return " <- ".join(f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}" for frame in frames)


def _pix_failure_detail(request_id: str, *, retry_safe: bool, code: str, message: str) -> dict:
    return {
        "error": True,
        "code": code,
        "message": message,
        "retry_safe": retry_safe,
        "uncertain": not retry_safe,
        "request_id": request_id,
    }


# ==============================================================================
# ENDPOINTS
# ==============================================================================


class CashPixReviewRequest(BaseModel):
    attempt_id: uuid.UUID
    withdrawal_id: uuid.UUID
    amount: PixAmount


def _trusted_receipt(result: dict) -> str | None:
    value = _get_receipt_url(result)
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlparse(value)
        host = url.hostname or ""
        if (url.scheme == "https" and (host == "recargapay.com.br" or host.endswith(".recargapay.com.br"))
                and not url.username and not url.password and url.port in (None, 443)
                and ("voucher" in url.path.lower() or "receipt" in url.path.lower())):
            return value
    except ValueError:
        pass
    return None


def _provider_failure_reason(result: dict) -> str:
    # Report a useful reason without copying arbitrary provider/private payloads.
    text = str(result.get("title") or "").lower()
    if "saldo" in text and "insuficiente" in text:
        return "Saldo insuficiente na carteira do provedor."
    if "pin" in text:
        return "O provedor recusou a validação do PIN de pagamento."
    if "limite" in text:
        return "O provedor informou que o limite de pagamento foi atingido."
    if "chave" in text and ("inválid" in text or "invalid" in text or "encontrad" in text):
        return "A chave PIX foi recusada pelo provedor."
    if "cancel" in text:
        return "O provedor cancelou o pagamento."
    return "O provedor confirmou a falha, mas não informou um motivo identificável."


@router.post("/payment-review", response_class=PrettyJSONResponse)
def review_cashpix_purchase(req: CashPixReviewRequest, request: Request):
    """Consulta uma compra vinculada ao saque, sem iniciar outra transferência."""
    if request.state.pix_client != "cashpix":
        raise HTTPException(403, "Acesso não autorizado.")
    attempt, withdrawal = str(req.attempt_id), str(req.withdrawal_id)
    try:
        saved = journal.review_refs(attempt, withdrawal, req.amount)
    except (sqlite3.Error, OSError):
        raise HTTPException(503, "Diário de pagamentos indisponível.") from None
    if not saved:
        return {"status": "unavailable", "authoritative": False}
    cart, run, pix, legacy = saved
    if not cart or not run:
        return {"status": "unverified", "authoritative": False}
    try:
        _ensure_auth()
        result = _parse_body(poll_status(cart, run, max_attempts=1, interval=0))
    except Exception:
        raise HTTPException(502, "Consulta ao provedor indisponível.") from None
    status = _get_transaction_status(result, pix)
    if not legacy and status in ("completed", "failed"):
        try:
            if journal.finish("cashpix", attempt, status) != status:
                status = "processing"
        except (sqlite3.Error, OSError):
            raise HTTPException(503, "Diário de pagamentos indisponível.") from None
    paid, refused = status == "completed", status == "failed"
    return {
        "attempt_id": attempt, "withdrawal_id": withdrawal, "amount": req.amount,
        "status": status if paid or refused else "unverified",
        "authoritative": paid or refused,
        "reference": pix if paid else None,
        "receipt_url": _trusted_receipt(result) if paid else None,
        "reason": _provider_failure_reason(result) if refused else None,
    }


def _payment_ids(
    request: Request,
    idempotency_key: str | None = Header(None, description="UUID estável da tentativa, reutilizado nos reenvios."),
    x_request_id: str | None = Header(None, description="UUID alternativo quando não há Idempotency-Key."),
    withdrawal: str | None = Header(None, alias="X-CashPix-Withdrawal-ID", description="UUID do saque CashPix."),
):
    """Não use o UUID aleatório do middleware como chave de idempotência."""
    raw = idempotency_key if idempotency_key is not None else x_request_id
    if withdrawal is not None and request.state.pix_client != "cashpix":
        raise HTTPException(403, "Vínculo de saque não autorizado.")
    try:
        if withdrawal is not None:
            withdrawal = str(uuid.UUID(withdrawal))
        attempt = str(uuid.UUID(raw if raw is not None else withdrawal or ""))
    except ValueError:
        raise HTTPException(422, _pix_failure_detail(
            request.state.request_id, retry_safe=True, code="invalid_payment_id",
            message="Use um UUID estável em Idempotency-Key ou X-Request-ID e um UUID válido para o saque.",
        )) from None
    return attempt, withdrawal


def _pay(req: PixKeyRequest | PixContactRequest, request: Request, ids):
    client = request.state.pix_client
    request_id = request.state.request_id
    attempt, withdrawal = ids
    by_key = isinstance(req, PixKeyRequest)
    payload = req.model_dump(mode="json")
    record = TransactionRecord(
        id=attempt, type="key" if by_key else "contact",
        key_type=payload.get("key_type"), key_value=payload.get("key_value"),
        person_id=payload.get("person_id"), account_id=payload.get("account_id"),
        amount=req.amount, payment_method=req.payment_method, status="preparing",
        pix_id="", cart_id="", run_id="", timestamp=datetime.now(timezone.utc).isoformat(),
    )
    try:
        journal.reserve(client, withdrawal, record)
    except journal.DuplicatePayment:
        raise HTTPException(409, _pix_failure_detail(
            request_id, retry_safe=False, code="duplicate_payment",
            message="Tentativa ou saque já registrado. Consulte o histórico antes de qualquer reenvio.",
        )) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(503, _pix_failure_detail(
            request_id, retry_safe=False, code="journal_unavailable",
            message="Não foi possível verificar tentativas anteriores. Consulte o histórico.",
        )) from None

    def before_purchase(cart, pix):
        journal.submitting(client, attempt, cart, pix)

    def on_purchase(cart, run, pix):
        journal.save_run(client, attempt, run)

    try:
        flow = fluxo_pix_por_chave if by_key else fluxo_pix_por_contato
        tx = flow(**payload, before_purchase=before_purchase, on_purchase=on_purchase)
        response = _format_pix_response(tx)
        receiver = response["receiver"]
        bank = (receiver.get("institution") or {}).get("name")
        status = response["transaction"]["status"]
        stored = journal.finish(client, attempt, status, receiver.get("name"), bank)
        if stored != status:
            # Uma revisão simultânea já registrou outra conclusão.
            raise RuntimeError("Estado do pagamento mudou durante a consulta.")
        return response
    except PixPreparationError as e:
        try:
            journal.release_preparation(client, attempt)
        except (sqlite3.Error, OSError):
            log.error("Falha ao liberar preparação request_id=%s", request_id)
        log.warning(
            "PIX preparation failed request_id=%s stage=%s provider_http=%s provider_code=%s cause=%s",
            request_id, e.stage, e.provider_status, e.provider_code, type(e.__cause__).__name__,
        )
        message = (
            "A carteira PIX não conseguiu consultar a chave neste momento. "
            "Nenhum pagamento foi iniciado. Aguarde antes de tentar novamente."
            if by_key and e.stage == "recipient_lookup" and e.provider_status and e.provider_status >= 500
            else "A carteira PIX não conseguiu preparar o pagamento. Nenhum pagamento foi iniciado. "
                 "Verifique a conexão e a autenticação da carteira antes de tentar novamente."
        )
        raise HTTPException(e.status_code, _pix_failure_detail(
            request_id, retry_safe=True, code=e.code, message=message,
        )) from None
    except Exception:
        log.error("PIX payment failed request_id=%s stack=%s", request_id, _sanitized_stack())
        raise HTTPException(500, _pix_failure_detail(
            request_id, retry_safe=False, code="payment_outcome_unknown",
            message="Não foi possível confirmar o resultado do pagamento. Consulte o provedor antes de qualquer reenvio.",
        )) from None


@router.post(
    "/key",
    response_model=PixResponse,
    response_model_exclude_none=True,
    response_class=PrettyJSONResponse,
    summary="Pagar PIX por chave (CPF, CNPJ, PHONE, EMAIL, EVP)",
)
def pagar_por_chave(req: PixKeyRequest, request: Request, ids=Depends(_payment_ids)):
    """
    Executa o fluxo completo de pagamento PIX por chave.

    Envie o mesmo UUID em Idempotency-Key a cada reenvio da tentativa.

    **Tipos de chave:**
    | Tipo  | Formato                          | Exemplo                              |
    |-------|----------------------------------|--------------------------------------|
    | CPF   | Somente dígitos (11)             | `55537568802`                        |
    | CNPJ  | Somente dígitos (14)             | `12345678000195`                     |
    | PHONE | Com DDI (+55...)                 | `+5511999999999`                     |
    | EMAIL | Endereço de e-mail               | `email@exemplo.com`                  |
    | EVP   | UUID (chave aleatória)           | `26dd398b-b6e0-4202-b3e0-126b46e1049f` |

    O `integrityHash` é gerado automaticamente via `HMAC-SHA256`.
    O PIN é validado automaticamente via configuração.
    """
    return _pay(req, request, ids)


@router.post(
    "/contact",
    response_model=PixResponse,
    response_model_exclude_none=True,
    response_class=PrettyJSONResponse,
    summary="Pagar PIX para contato recente (personId + accountId)",
)
def pagar_por_contato(req: PixContactRequest, request: Request, ids=Depends(_payment_ids)):
    """
    Executa o fluxo completo de pagamento PIX para um contato já conhecido.

    Usa `inputMethod=RECENT` com `personId` e `accountId` do contato.
    Envie o mesmo UUID em Idempotency-Key a cada reenvio da tentativa.
    """
    return _pay(req, request, ids)


@router.get(
    "/history",
    response_model=HistoryResponse,
    summary="Histórico de transações PIX",
)
def get_history(request: Request, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    """Histórico persistente do cliente autenticado, incluindo tentativas pendentes."""
    try:
        return _history(request.state.pix_client, limit, offset)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Diário de pagamentos indisponível.") from None


@router.get(
    "/contacts",
    summary="Listar contatos recentes e favoritos",
)
def list_contacts():
    """Retorna os contatos recentes e favoritos do usuário."""
    try:
        return get_pix_contact_overview()
    except Exception:
        raise HTTPException(502, "Consulta ao provedor indisponível.") from None


@router.get(
    "/keys",
    summary="Listar chaves PIX cadastradas na conta",
)
def list_keys():
    """Retorna as chaves PIX cadastradas na conta RecargaPay do usuário."""
    try:
        return get_pix_keys()
    except Exception:
        raise HTTPException(502, "Consulta ao provedor indisponível.") from None


@router.get(
    "/participants",
    summary="Listar participantes do PIX (bancos)",
)
def list_participants():
    """Retorna a lista de participantes do sistema PIX (instituições financeiras)."""
    try:
        return get_pix_participants()
    except Exception:
        raise HTTPException(502, "Consulta ao provedor indisponível.") from None


@router.get(
    "/balance",
    response_model=BalanceResponse,
    response_model_exclude_none=True,
    response_class=PrettyJSONResponse,
    summary="Consultar saldo da carteira",
)
def get_wallet_balance():
    """Retorna o saldo disponível na carteira RecargaPay."""
    try:
        result = get_balance()
    except Exception:
        raise HTTPException(502, "Consulta de saldo indisponível.") from None
    return _format_balance_response(result)


@router.get(
    "/creditcards",
    summary="Listar cartões de crédito cadastrados",
)
def list_creditcards():
    """Retorna os cartões de crédito cadastrados na conta."""
    try:
        return get_creditcards()
    except Exception:
        raise HTTPException(502, "Consulta ao provedor indisponível.") from None


@router.get(
    "/integrity-hash",
    response_model=IntegrityHashResponse,
    summary="Gerar integrityHash para uma chave PIX",
)
def generate_integrity_hash(key_value: str):
    """
    Gera o `integrityHash` para uma chave PIX.

    Algoritmo: `HMAC-SHA256(key=PIX_HMAC_SECRET, msg=key_value)`

    Extraído do `classes10.dex` do APK RecargaPay 5.11.6 via engenharia reversa.
    """
    return IntegrityHashResponse(
        key_value      = key_value,
        integrity_hash = build_integrity_hash(key_value),
    )


@router.post(
    "/lookup",
    response_model=PixLookupResponse,
    response_model_exclude_none=True,
    response_class=PrettyJSONResponse,
    summary="Consultar dados do destinatário por chave PIX (sem pagar)",
)
def lookup_key(key_type: str, key_value: str):
    """
    Consulta os dados do destinatário de uma chave PIX sem realizar o pagamento.
    Útil para validar a chave antes de enviar o pagamento.
    """
    try:
        key_type = KeyType(key_type.strip().upper()).value
        key_value = normalize_pix_key_value(key_type, key_value)
    except ValueError:
        raise HTTPException(422, "Chave Pix inválida.") from None
    try:
        result = post_pix_payment_by_key(key_type, key_value)
    except PixError as e:
        raise HTTPException(status_code=e.status_code, detail={
            "code":    e.code,
            "title":   e.title,
            "message": e.message,
        })
    except Exception:
        raise HTTPException(502, "Consulta de chave indisponível.") from None
    return _format_lookup_response(result, key_type, key_value)
