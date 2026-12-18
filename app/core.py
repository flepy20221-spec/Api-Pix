"""
RecargaPay Core — Lógica de autenticação e chamadas à API.
Extraído e adaptado do script recargapay_api.py (v5.11.37).
"""

import hashlib
import hmac as _hmac_module
import json
import os
import time
import logging
import re
from threading import RLock
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from app.utils.money import normalize_amount
from app.utils.pix_keys import normalize_pix_key_value

import requests

log = logging.getLogger(__name__)

# ==============================================================================
# CONFIGURAÇÃO — valores de conta/dispositivo somente via ambiente do serviço.
# ==============================================================================

USER_ID        = os.getenv("USER_ID", "")
CLIENT_ID      = os.getenv("CLIENT_ID", "")
DEVICE_ID      = os.getenv("DEVICE_ID", "")
DEVICE_UUID    = os.getenv("DEVICE_UUID", "")
DEVICE_INSTID  = os.getenv("DEVICE_INSTID", "")
ADVERTISING_ID = os.getenv("ADVERTISING_ID", "")
PIN_CODE       = os.getenv("PIN_CODE", "")
PIN_MODE       = os.getenv("PIN_MODE",       "biometric")
COOKIE_AB1     = os.getenv("COOKIE_AB1",     "6")
HID            = os.getenv("HID", "")
GEO_LAT        = float(os.getenv("GEO_LAT", "0"))
GEO_LON        = float(os.getenv("GEO_LON", "0"))

GOOGLE_CLIENT_ID     = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_REFRESH_TOKEN = os.getenv("GOOGLE_REFRESH_TOKEN", "")
LOGIN_CPF            = os.getenv("LOGIN_CPF", "")

# Proxy das chamadas RecargaPay; o Google usa a conexão direta.
RECARGA_PROXY_HOST     = os.getenv("RECARGA_PROXY_HOST", "").strip()
RECARGA_PROXY_PORT     = os.getenv("RECARGA_PROXY_PORT", "823").strip()
RECARGA_PROXY_USERNAME = os.getenv("RECARGA_PROXY_USERNAME", "")
RECARGA_PROXY_PASSWORD = os.getenv("RECARGA_PROXY_PASSWORD", "")

FIREBASE_API_KEY    = os.getenv("FIREBASE_API_KEY", "")
FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "")
FIS_FID             = os.getenv("FIS_FID", "")
FIS_REFRESH_TOKEN   = os.getenv("FIS_REFRESH_TOKEN", "")

PIX_HMAC_SECRET = os.getenv("PIX_HMAC_SECRET", "")

# Mensagem/descrição padrão enviada junto ao Pix (visível no comprovante)
PIX_DEFAULT_DESCRIPTION = os.getenv("PIX_DEFAULT_DESCRIPTION", "")

# Destinatário padrão para a rota de contato, configurado no serviço.
RECEIVER_PERSON_ID  = os.getenv("RECEIVER_PERSON_ID", "")
RECEIVER_ACCOUNT_ID = os.getenv("RECEIVER_ACCOUNT_ID", "")

BASE_URL   = "https://api.recarga.com"
USER_AGENT = os.getenv("RECARGA_USER_AGENT", (
    "RecargaPay/5.11.37.2401148 Mozilla/5.0 "
    "(Linux; Android 12; moto g31 Build/S3RWBS32.125-29-2-4-3; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
    "Chrome/105.0.5195.136 Mobile Safari/537.36"
))
APP_VERSION = os.getenv("RECARGA_APP_VERSION", "1148")
BUILD_DATE = os.getenv("RECARGA_BUILD_DATE", "2026-11-27T15:50:34Z")
THREEDS2_SDK_VERSION = os.getenv("RECARGA_THREEDS2_SDK_VERSION", "2.2.27")
THREEDS2_RETURN_URL = os.getenv("RECARGA_THREEDS2_RETURN_URL", "recarga://adyen/3ds")

# ==============================================================================
# ESTADO GLOBAL DE AUTENTICAÇÃO (atualizado pelo re-login automático)
# ==============================================================================

_state = {
    "bearer_token":           "",
    "bearer_expires":         0,
    "recarga_refresh_token":  "",
    "google_access_token":    "",
    "google_token_expiry":    0,
    "fis_auth_token":         "",
    "fis_token_created":      0,
    "login_count":            0,
    "last_login":             None,
}
_auth_lock = RLock()


def _client_headers() -> dict:
    """Shared app/device headers from the working Python capture."""
    return {
        "accept":              "application/json",
        "cache-control":       "no-store",
        "content-type":        "application/json;charset=UTF-8",
        "x-client-id":         CLIENT_ID,
        "x-app-version":       APP_VERSION,
        "x-build-date":        BUILD_DATE,
        "cookie":              f"ab1={COOKIE_AB1}",
        "authorization":       f"Bearer {_state['bearer_token']}",
        "x-user":              USER_ID,
        "x-threeds2-sdk-version": THREEDS2_SDK_VERSION,
        "x-threeds2-return-url": THREEDS2_RETURN_URL,
        "x-limit-ad-tracking": "false",
        "x-advertisingid":     ADVERTISING_ID,
        "user-agent":          USER_AGENT,
        "Accept-Encoding":     "gzip, deflate",
        "Connection":          "Keep-Alive",
    }


def _recarga_proxies():
    if not RECARGA_PROXY_HOST:
        return None
    if not RECARGA_PROXY_USERNAME or not RECARGA_PROXY_PASSWORD:
        raise RuntimeError("Configuração do proxy RecargaPay incompleta")
    try:
        port = int(RECARGA_PROXY_PORT)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise RuntimeError("Porta do proxy RecargaPay inválida") from None
    username = quote(RECARGA_PROXY_USERNAME, safe="")
    password = quote(RECARGA_PROXY_PASSWORD, safe="")
    url = f"http://{username}:{password}@{RECARGA_PROXY_HOST}:{port}"
    return {"http": url, "https": url}


def _make_session() -> requests.Session:
    s = requests.Session()
    # O proxy é exclusivo da sessão RecargaPay, sem configuração global.
    s.trust_env = False
    s.proxies.update(_recarga_proxies() or {})
    s.headers.update(_client_headers())
    s.headers.update({
        "authorization":       f"Bearer {_state['bearer_token']}",
        "x-user":              USER_ID,
    })
    return s


session = _make_session()


# ==============================================================================
# RENOVAÇÃO AUTOMÁTICA DO BEARER TOKEN
# ==============================================================================

def bearer_expirado() -> bool:
    return not _state["bearer_token"] or (
        bool(_state["bearer_expires"])
        and time.time() * 1000 >= _state["bearer_expires"]
    )


def renovar_bearer_token() -> str:
    """Renova a sessão pelo refresh Google, serializando trocas de credenciais."""
    with _auth_lock:
        return _renovar_bearer_token()


def _login_form(**extra) -> dict:
    """Formulário base compartilhado pelo login e refresh, como no Python."""
    form = {
        "device_ids": json.dumps(_device_ids()),
        "device_id": DEVICE_ID,
        "client_id": CLIENT_ID,
        "user_data": "true",
        "extra_info": json.dumps({"geo": _extra_info()["geo"]}),
        "dc": "",
        "kid": "",
        "login_only": "true",
        "flow": "LOGIN",
        "terms_and_conditions": "general-terms,privacy-policy,cc-and-specific-terms",
    }
    form.update(extra)
    return form


def _auth_headers(referer: str, screen: str) -> dict:
    return {
        **_client_headers(),
        "authorization": f"Bearer {_state['bearer_token']}",
        "x-user": USER_ID,
        "referer": referer,
        "x-screen": screen,
        "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
    }


def _store_session(data: dict) -> str:
    """Valida a resposta antes de substituir a sessão usada pelas requisições."""
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("Resposta de autenticação sem access_token válido")
    expires = int(data.get("expires", 0))
    _state.update({
        "bearer_token": token,
        "bearer_expires": expires,
        "recarga_refresh_token": data.get("refresh_token") or _state["recarga_refresh_token"],
        "login_count": _state["login_count"] + 1,
        "last_login": datetime.utcnow().isoformat(),
    })
    session.headers["authorization"] = f"Bearer {token}"
    return token


def _auth_failure(stage: str, response: requests.Response) -> RuntimeError:
    """Inclui somente metadados da recusa, sem copiar tokens ou dados da conta."""
    content_type = response.headers.get("content-type", "").split(";", 1)[0]
    code = ""
    try:
        data = response.json()
        if isinstance(data, dict):
            candidate = data.get("code") or data.get("error_code") or data.get("error")
            if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", candidate):
                code = candidate
    except ValueError:
        pass
    detail = f" code={code}" if code else ""
    if content_type in ("application/json", "text/html", "text/plain"):
        detail += f" response={content_type}"
    # Identifica páginas de bloqueio sem copiar HTML ou dados da requisição.
    if content_type == "text/html":
        body = " ".join(response.text[:131072].lower().split())
        server = response.headers.get("server", "")
        via = response.headers.get("via", "").lower()
        edge = ""
        reason = ""
        if "cloudfront" in server.lower() or "cloudfront" in via or "generated by cloudfront" in body:
            edge = "cloudfront"
            if "configured to block access from your country" in body:
                reason = "country_blocked"
            elif "request blocked" in body:
                reason = "request_blocked"
        elif "cloudflare" in server.lower() or response.headers.get("cf-ray"):
            edge = "cloudflare"
            if response.headers.get("cf-mitigated", "").lower() == "challenge":
                reason = "browser_challenge"
            elif "1020" in body and "access denied" in body:
                reason = "firewall_rule"
        if edge:
            detail += f" edge={edge}"
        if reason:
            detail += f" reason={reason}"
        if re.fullmatch(r"[A-Za-z0-9./_-]{1,64}", server):
            detail += f" server={server}"
        pop = response.headers.get("x-amz-cf-pop", "")
        if re.fullmatch(r"[A-Z0-9-]{1,32}", pop):
            detail += f" pop={pop}"
        detail += f" redirects={len(response.history)}"
    error = RuntimeError(f"{stage}: HTTP {response.status_code}{detail}")
    log.warning("[Auth] %s", error)
    return error


def _renovar_bearer_token() -> str:
    """
    Renova o Bearer Token em 2 etapas:
    1. Google OAuth2 refresh_token → novo access_token
    2. RecargaPay /users/login com google_access_token → novo Bearer Token
    Formulário de login do recargapay_api.py (captura de 2026-12-04).
    """
    log.info("[Auth] Renovando Bearer Token...")

    # Etapa 1: Google
    g_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id":     GOOGLE_CLIENT_ID,
            "refresh_token": GOOGLE_REFRESH_TOKEN,
            "grant_type":    "refresh_token",
        },
        timeout=30,
    )
    if g_resp.status_code != 200:
        raise _auth_failure("Falha Google token", g_resp)

    google_access_token = g_resp.json()["access_token"]
    _state["google_access_token"] = google_access_token
    _state["google_token_expiry"] = int(time.time()) + int(g_resp.json().get("expires_in", 3599))
    log.info("[Auth] Google access_token renovado.")

    # Etapa 2: RecargaPay login
    proxies = _recarga_proxies()
    log.info("[Auth] Conexão do login RecargaPay: %s", "proxy" if proxies else "direta")
    try:
        login_resp = requests.post(
            f"{BASE_URL}/api/0.1/users/login",
            data=_login_form(
                cpf=LOGIN_CPF,
                grant_type="google_access_token",
                google_access_token=google_access_token,
                hiddenAttributes="status-message,features",
                source="conflict",
            ),
            headers=_auth_headers("https://recargapay.com.br/login/conflict", "/login/conflict"),
            proxies=proxies,
            timeout=30,
        )
    except requests.exceptions.ProxyError:
        raise RuntimeError("Falha de conexão com o proxy no login RecargaPay") from None
    if login_resp.status_code != 200:
        raise _auth_failure("Falha re-login RecargaPay", login_resp)

    new_bearer = _store_session(login_resp.json())
    log.info("[Auth] Bearer Token renovado (expira em ~%.1fh)", (_state["bearer_expires"]/1000 - time.time())/3600)
    return new_bearer


def _ensure_auth():
    """Garante que o Bearer Token está válido antes de qualquer chamada."""
    with _auth_lock:
        if bearer_expirado():
            log.warning("[Auth] Token ausente ou expirado — gerando nova sessão...")
            renovar_bearer_token()


def _request_with_auth_retry(send):
    """Autentica via Google e repete uma consulta recusada uma única vez."""
    _ensure_auth()
    generation = _state["login_count"]
    response = send()
    if _log_access_block(response):
        return response
    if response.status_code in (401, 403):
        with _auth_lock:
            if _state["login_count"] == generation:
                renovar_bearer_token()
        response = send()
        _log_access_block(response)
    return response


def _log_access_block(response: requests.Response) -> bool:
    """Um bloqueio HTML da borda não invalida o bearer guardado em memória."""
    if response.status_code != 403 or "text/html" not in response.headers.get("content-type", ""):
        return False
    edge = (response.headers.get("server", "") + " " + response.headers.get("via", "")).lower()
    if "cloudfront" not in edge and "cloudflare" not in edge and not response.headers.get("cf-ray"):
        return False
    _auth_failure("Requisição RecargaPay bloqueada", response)
    return True


# ==============================================================================
# HELPERS
# ==============================================================================

def _h(referer: str, screen: str, ctype: str = None, pin: str = None) -> dict:
    h = dict(session.headers)
    h["referer"]  = referer
    h["x-screen"] = screen
    if ctype:
        h["content-type"] = ctype
    if pin:
        h["x-pin"]      = pin
        h["x-pin-mode"] = PIN_MODE
    return h


def _device_ids() -> list:
    return [
        {"type": "androidId",  "id": DEVICE_ID},
        {"type": "uuid",       "id": DEVICE_UUID},
        {"type": "instanceid", "id": DEVICE_INSTID},
    ]


def _extra_info() -> dict:
    return {
        "rt": False,
        "geo": {
            "acc": 100, "age": 0, "ertn": 0,
            "lat": GEO_LAT, "lon": GEO_LON,
            "pro": "", "ts": int(time.time() * 1000),
        },
    }


def _parse_body(data: dict) -> dict:
    """Preserva a conclusão da consulta, inclusive quando body é JSON serializado."""
    if not isinstance(data, dict):
        return {}
    body = data.get("body", data)
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return {}
    if not isinstance(body, dict):
        return {}
    result = dict(body)
    result["done"] = data.get("done") is True and body.get("done", True) is True
    if "body" in data:
        for field in ("action", "status", "title", "orderId", "callToActions", "currency"):
            if field in data:
                result.setdefault(field, data[field])
        for field in ("title", "orderId", "currency"):
            if data.get(field) and body.get(field) and str(data[field]) != str(body[field]):
                result["done"] = False
        if data.get("success") is False:
            result["success"] = False
        # Um envelope de erro ou autenticação não deve virar uma aprovação.
        if str(data.get("action", "")).strip().lower() == "require-pin":
            result["action"] = "require-pin"
        if "status" in data and "status" in body:
            outer = str(data["status"]).strip().lower()
            if outer != str(body["status"]).strip().lower() and outer not in ("", "200"):
                result["done"] = False
    return result


def build_integrity_hash(key_value: str) -> str:
    """HMAC-SHA256(key=PIX_HMAC_SECRET, msg=key_value)."""
    if not PIX_HMAC_SECRET:
        raise PixError(
            code="pix_hmac_not_configured",
            title="Configuração incompleta",
            message="A chave de integridade PIX não está configurada no servidor.",
            status_code=503,
        )
    return _hmac_module.new(
        PIX_HMAC_SECRET.encode(),
        key_value.encode(),
        hashlib.sha256,
    ).hexdigest()


DEVICE_FINGERPRINT = {
    "colorDepth":     24,
    "deviceType3ds":  "BROWSER",
    "javaEnabled":    False,
    "language":       "pt-BR",
    "screenHeight":   750,
    "screenWidth":    412,
    "timeZoneOffset": 3,
    "userAgent":      USER_AGENT.split(" ", 1)[1] if USER_AGENT.startswith("RecargaPay/") else USER_AGENT,
}

# Erros de negócio do DICT
PIX_ERROS = {
    "dict_key_not_found":         "Chave PIX não encontrada no DICT (Banco Central).",
    "dict_key_owner_is_payer":    "A chave PIX pertence à sua própria conta.",
    "dict_key_type_mismatch":     "Tipo de chave não corresponde ao valor informado.",
    "pix_payment_not_allowed":    "Pagamento PIX não permitido para esta chave.",
    "pix_amount_exceeds_limit":   "Valor excede o limite PIX disponível.",
    "invalid_key_format":         "Formato de chave inválido.",
    "receiver_account_not_found": "Conta do destinatário não encontrada.",
    "pix_out_not_allowed":        "Transferência PIX não autorizada para esta conta.",
}


def _handle_pix_error(r: requests.Response):
    """Levanta PixError para respostas 400/422 com código de negócio."""
    if r.status_code in (400, 422):
        try:
            err = r.json()
        except Exception:
            err = {}
        code    = err.get("code", err.get("error", ""))
        title   = err.get("title", f"Erro HTTP {r.status_code}")
        message = PIX_ERROS.get(code, err.get("message", r.text[:300]))
        raise PixError(code=code, title=title, message=message, status_code=r.status_code)


class PixError(Exception):
    def __init__(self, code: str, title: str, message: str, status_code: int = 422):
        self.code        = code
        self.title       = title
        self.message     = message
        self.status_code = status_code
        super().__init__(message)


class PixPreparationError(Exception):
    """A failure before the first purchase request: no money was sent."""

    def __init__(self, stage: str, cause: Exception):
        self.stage = stage
        self.provider_status = (
            cause.response.status_code
            if isinstance(cause, requests.HTTPError) and cause.response is not None
            else None
        )
        self.provider_code = None
        response = cause.response if isinstance(cause, requests.HTTPError) else None
        if response is not None:
            try:
                payload = response.json()
                code = (payload.get("code") or payload.get("error_code") or payload.get("error")) if isinstance(payload, dict) else None
                if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code):
                    self.provider_code = code
            except (ValueError, TypeError):
                pass
        self.code = cause.code if isinstance(cause, PixError) else "pix_preparation_failed"
        self.status_code = (
            cause.status_code
            if isinstance(cause, PixError) and 400 <= cause.status_code < 500
            else 503
        )
        super().__init__(f"PIX preparation failed at {stage}")


# ==============================================================================
# ENDPOINTS DA API RECARGAPAY
# ==============================================================================

def get_startup() -> dict:
    _ensure_auth()
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/v2/app/startup",
        headers=_h("https://recargapay.com.br/", "/"), timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def get_pins(pin: str = None) -> dict:
    _ensure_auth()
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/0.1/users/me/pins",
        params={"device_id": DEVICE_ID},
        headers=_h("https://recargapay.com.br/", "/",
                   ctype="application/x-www-form-urlencoded;charset=UTF-8",
                   pin=pin),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def get_pix_contact_overview() -> dict:
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/v2/persons/me/dict/pix/contact/overview",
        headers=_h("https://recargapay.com.br/", "/pix/transactions/contacts"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def get_pix_keys() -> list:
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/v2/persons/me/dict/keys",
        headers=_h("https://recargapay.com.br/", "/pix/transactions/contacts"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def get_pix_participants() -> list:
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/v2/persons/me/dict/pix/participants",
        headers=_h("https://recargapay.com.br/pix/transactions/contacts",
                   "/pix/transactions/prices"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def get_creditcards() -> dict:
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/0.1/users/me/creditcards",
        headers=_h("https://recargapay.com.br/pix/transactions/prices",
                   "/pix/transactions/prices"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def get_balance() -> dict:
    _ensure_auth()
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/0.1/users/me/balance",
        headers=_h("https://recargapay.com.br/", "/"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def post_pix_payment_by_contact(
    person_id: str = RECEIVER_PERSON_ID,
    account_id: str = RECEIVER_ACCOUNT_ID,
    integrity_hash: str = None,
) -> dict:
    if integrity_hash is None:
        integrity_hash = build_integrity_hash(person_id)
    r = _request_with_auth_retry(lambda: session.post(
        f"{BASE_URL}/api/v2/persons/me/dict/pix/payments",
        json={
            "receiver": {
                "contact": {"personId": person_id, "accountId": account_id},
                "inputMethod": "RECENT",
            },
            "integrityHash": integrity_hash,
        },
        headers=_h("https://recargapay.com.br/pix/transactions/contacts",
                   "/pix/transactions/contacts",
                   ctype="application/json;charset=UTF-8"),
        timeout=30,
    ))
    _handle_pix_error(r)
    r.raise_for_status()
    return r.json()


def post_pix_payment_by_key(
    key_type: str,
    key_value: str,
    integrity_hash: str = None,
) -> dict:
    _ensure_auth()
    key_value = normalize_pix_key_value(key_type, key_value)
    if integrity_hash is None:
        integrity_hash = build_integrity_hash(key_value)

    def lookup():
        return session.post(
            f"{BASE_URL}/api/v2/persons/me/dict/pix/payments",
            json={
                "receiver": {
                    "keyType": key_type.upper(),
                    "key": key_value,
                    "inputMethod": "TYPED_KEY",
                },
                "integrityHash": integrity_hash,
            },
            headers=_h("https://recargapay.com.br/pix/transactions/contacts",
                       "/pix/transactions/contacts",
                       ctype="application/json;charset=UTF-8"),
            timeout=30,
        )

    r = _request_with_auth_retry(lookup)
    if r.status_code in (502, 503, 504):
        # This only prepares a recipient. The money-moving purchase call is
        # deliberately outside this retry and must never be repeated blindly.
        log.warning("[PIX] Recipient lookup returned HTTP %s; retrying once", r.status_code)
        time.sleep(1)
        r = _request_with_auth_retry(lookup)
    _handle_pix_error(r)
    r.raise_for_status()
    return r.json()


def create_shopping_cart(pix_id: str, amount: str, currency: str = "BRL", description: str = None) -> dict:
    amount = normalize_amount(amount)
    pix_payment_data = {
        "id":         pix_id,
        "amount":     amount,
        "currency":   currency,
        "pixOutType": "",
    }
    # Inclui a mensagem/descrição apenas se fornecida (visível no comprovante)
    msg = description if description is not None else PIX_DEFAULT_DESCRIPTION
    if msg:
        pix_payment_data["description"] = msg

    r = _request_with_auth_retry(lambda: session.post(
        f"{BASE_URL}/api/0.1/users/me/shopping-carts",
        data={
            "device_ids":       json.dumps(_device_ids()),
            "device_id":        DEVICE_ID,
            "pix_payment_data": json.dumps(pix_payment_data),
            "hid": HID,
        },
        headers=_h("https://recargapay.com.br/pix/transactions/prices",
                   "/pix/transactions/prices",
                   ctype="application/x-www-form-urlencoded;charset=UTF-8"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def set_payment_method(cart_id: str, method: str = "WALLET") -> dict:
    r = _request_with_auth_retry(lambda: session.put(
        f"{BASE_URL}/api/0.1/users/me/shopping-carts/{cart_id}",
        data={"payment_method_id": method},
        headers=_h("https://recargapay.com.br/shopping/cart/payments-methods",
                   "/shopping/cart/payments-methods",
                   ctype="application/x-www-form-urlencoded;charset=UTF-8"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def post_sr_session(flow: str = "startup") -> dict:
    """Cria uma sessão SR (anti-fraude/Sardine) antes de executar a compra."""
    r = _request_with_auth_retry(lambda: session.post(
        f"{BASE_URL}/api/v2/persons/me/sr-sessions",
        json={"flow": flow},
        headers=_h("https://recargapay.com.br/shopping/cart/confirmed",
                   "/shopping/cart/confirmed",
                   ctype="application/json;charset=UTF-8"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


def execute_purchase(cart_id: str, pin: str = None) -> dict:
    _ensure_auth()
    r = session.post(
        f"{BASE_URL}/api/v2/users/me/shopping-carts/{cart_id}/purchases",
        data={
            "device_ids":         json.dumps(_device_ids()),
            "device_id":          DEVICE_ID,
            "shopping_cart_id":   cart_id,
            "hid":                HID,
            "extra_info":         json.dumps(_extra_info()),
            "device_fingerprint": json.dumps(DEVICE_FINGERPRINT),
            "kid":                "",
        },
        headers=_h("https://recargapay.com.br/shopping/cart/confirmed",
                   "/shopping/cart/confirmed",
                   ctype="application/x-www-form-urlencoded;charset=UTF-8",
                   pin=pin or PIN_CODE),
        timeout=30,
        allow_redirects=False,  # Um 307/308 não pode reenviar a compra.
    )
    if 300 <= r.status_code < 400:
        raise requests.HTTPError("Redirecionamento da compra recusado.", response=r)
    r.raise_for_status()
    return r.json()


def poll_status(cart_id: str, run_id: str, max_attempts: int = 20, interval: float = 3.0) -> dict:
    url = f"{BASE_URL}/api/v2/users/me/shopping-carts/{cart_id}/purchases/{run_id}"
    data = {}
    for attempt in range(max_attempts):
        r = _request_with_auth_retry(lambda: session.get(
            url,
            headers=_h("https://recargapay.com.br/user/retry-redirection",
                        "/user/retry-redirection"),
            timeout=30,
        ))
        r.raise_for_status()
        data = r.json()
        if data.get("done") is True:
            return data
        if attempt + 1 < max_attempts:
            time.sleep(interval)
    return data


def get_raf_context() -> dict:
    r = _request_with_auth_retry(lambda: session.get(
        f"{BASE_URL}/api/0.1/users/me/raf-context/header",
        params={"is_receipt": "true"},
        headers=_h("https://recargapay.com.br/user/retry-redirection",
                   "/shopping/*/receipt"),
        timeout=30,
    ))
    r.raise_for_status()
    return r.json()


# ==============================================================================
# FLUXOS COMPLETOS
# ==============================================================================

def _reference(data: dict, key: str) -> str:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("Referência do provedor ausente.")
    ref = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", ref) or ref.lower() in {"unknown", "null", "0", "none"}:
        raise ValueError("Referência do provedor inválida.")
    return ref


def _pay(*, amount, payment_method, description, integrity_hash,
         before_purchase, on_purchase, key_type=None, key_value=None,
         person_id=None, account_id=None):
    """Só os erros de preparação garantem que nenhuma compra foi enviada."""
    by_key = key_type is not None
    stage = "amount"
    try:
        amount = normalize_amount(amount)
        if by_key:
            stage = "normalize_key"
            key_value = normalize_pix_key_value(key_type, key_value)
        stage = "authentication"
        _ensure_auth()
        stage = "pin_read"
        pins = get_pins()
        if pins.get("statusCode", -1) not in (-1, 0, None):
            log.warning("[PIX] Unexpected PIN read status")
        if not by_key:
            stage = "contacts"
            get_pix_contact_overview()
            get_pix_keys()
        stage = "participants"
        get_pix_participants()
        stage = "recipient_lookup"
        if by_key:
            pix = post_pix_payment_by_key(key_type, key_value, integrity_hash)
        else:
            pix = post_pix_payment_by_contact(person_id, account_id, integrity_hash)
        pix_id = _reference(pix, "id")
        stage = "shopping_cart"
        cart = create_shopping_cart(pix_id, amount, description=description)
        cart_id = _reference(cart, "id")
        stage = "payment_method"
        if not by_key:
            get_creditcards()
        set_payment_method(cart_id, payment_method)
        stage = "pin_verification"
        if get_pins(pin=PIN_CODE).get("statusCode", -1) != 0:
            raise PixError(code="invalid_pin", title="PIN inválido",
                           message="Validação do PIN falhou.", status_code=400)
        stage = "risk_session"
        post_sr_session()
        stage = "journal"
        if before_purchase:
            before_purchase(cart_id, pix_id)
    except Exception as exc:
        raise PixPreparationError(stage, exc) from exc

    # A partir daqui, inclusive em caso de timeout, só se pode consultar a compra.
    purchase = execute_purchase(cart_id, pin=PIN_CODE)
    run_id = _reference(purchase, "runId")
    if on_purchase:
        on_purchase(cart_id, run_id, pix_id)
    body = _parse_body(poll_status(cart_id, run_id))
    return {
        "success": True,
        "pix_id": pix_id,
        "cart_id": cart_id,
        "run_id": run_id,
        "key_type": key_type,
        "key_value": key_value,
        "person_id": person_id,
        "account_id": account_id,
        "amount": amount,
        "payment_method": payment_method,
        "description": description,
        "receiver": pix.get("receiver", {}),
        "result": body,
        "timestamp": datetime.utcnow().isoformat(),
    }


def fluxo_pix_por_chave(
    key_type: str, key_value: str, amount: str, payment_method: str = "WALLET",
    integrity_hash: str = None, description: str = None, on_purchase=None, before_purchase=None,
) -> dict:
    return _pay(key_type=key_type, key_value=key_value, amount=amount,
                payment_method=payment_method, integrity_hash=integrity_hash,
                description=description, before_purchase=before_purchase, on_purchase=on_purchase)


def fluxo_pix_por_contato(
    person_id: str, account_id: str, amount: str, payment_method: str = "WALLET",
    integrity_hash: str = None, description: str = None, on_purchase=None, before_purchase=None,
) -> dict:
    return _pay(person_id=person_id, account_id=account_id, amount=amount,
                payment_method=payment_method, integrity_hash=integrity_hash,
                description=description, before_purchase=before_purchase, on_purchase=on_purchase)
