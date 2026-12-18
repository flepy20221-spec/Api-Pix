"""Testes locais de regressão. Compras, autenticação e consultas são simuladas."""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import core
from app.routers import pix
from main import app
from tests.journal_case import JournalCase


class LogicaPix(JournalCase):
    def setUp(self):
        super().setUp()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        self.db_path = os.environ["CASHPIX_REVIEW_JOURNAL_PATH"]
        enter(patch.dict(os.environ, {"PIX_API_TOKEN": "teste-local"}))
        # Nenhuma chamada externa é permitida no teste.
        enter(patch("requests.sessions.Session.send",
                    side_effect=AssertionError("Acesso externo inesperado")))
        enter(patch("main._initialize_session"))
        enter(patch.object(pix, "_ensure_auth"))
        for name in (
            "_ensure_auth", "get_pix_participants", "get_creditcards",
            "get_pix_keys", "get_pix_contact_overview", "post_sr_session",
            "set_payment_method", "get_raf_context",
        ):
            enter(patch.object(core, name, return_value={}))
        enter(patch.object(core, "get_pins", return_value={"statusCode": 0}))
        for name in ("post_pix_payment_by_key", "post_pix_payment_by_contact"):
            enter(patch.object(core, name, return_value={"id": "pix-local"}))
        self.valores = []

        def carrinho(*args, **kwargs):
            payload = json.loads(kwargs["data"]["pix_payment_data"])
            self.valores.append(payload["amount"])
            resposta = Mock(status_code=200)
            resposta.json.return_value = {"id": f"cart-{len(self.valores)}"}
            return resposta

        enter(patch.object(core.session, "post", side_effect=carrinho))
        self.compra = enter(patch.object(
            core, "execute_purchase", side_effect=lambda cart, **k: {"runId": "run-" + cart}
        ))
        self.consulta = enter(patch.object(core, "poll_status"))
        enter(patch.object(pix, "poll_status", self.consulta))
        self.consulta.return_value = {"done": True, "body": {
            "status": "completed", "orderId": "pedido-1",
        }}
        self.tentativa, self.saque = str(uuid.uuid4()), str(uuid.uuid4())
        self.headers = {
            "Authorization": "Bearer teste-local",
            "X-Request-ID": self.tentativa,
            "X-CashPix-Withdrawal-ID": self.saque,
        }
        self.client = enter(TestClient(app, raise_server_exceptions=False))
        self.chave = {"key_type": "EMAIL", "key_value": "teste@example.org"}
        self.contato = {"person_id": str(uuid.uuid4()), "account_id": str(uuid.uuid4())}

    def pagar(self, **extras):
        return self.client.post("/pix/key", headers=self.headers,
                                json={**self.chave, "amount": "10.00", **extras})

    def revisar(self):
        r = self.client.post("/pix/payment-review", headers=self.headers, json={
            "attempt_id": self.tentativa, "withdrawal_id": self.saque, "amount": "10.00"
        })
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_controle_pagamento_confirmado(self):
        r = self.pagar()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["success"])
        self.assertEqual(self.revisar()["status"], "completed")
        self.assertEqual(self.compra.call_count, 1)

    def test_controle_timeout_de_compra_nao_autoriza_reenvio(self):
        self.compra.side_effect = TimeoutError()
        r = self.pagar()
        self.assertFalse(r.json()["detail"]["retry_safe"])
        self.assertTrue(r.json()["detail"]["uncertain"])
        self.assertEqual(self.compra.call_count, 1)

    def test_mesma_tentativa_nao_deve_gerar_nova_compra(self):
        self.assertEqual(self.pagar().status_code, 200)
        repeticao = self.pagar()
        self.assertEqual(self.compra.call_count, 1,
                         f"Mesmo saque e tentativa. Carrinhos criados: {len(self.valores)}")
        self.assertIn(repeticao.status_code, (200, 202, 409))

    def test_cancelamento_nao_pode_ser_aprovado(self):
        self.consulta.return_value = {"done": True, "status": "cancelled"}
        pago = self.pagar().json()
        revisao = self.revisar()
        self.assertEqual(revisao["status"], "failed")
        self.assertFalse(pago["success"], f"Pagamento {pago['transaction']['status']}, revisão failed")

    def test_pedido_de_pin_nao_e_pagamento_concluido(self):
        self.consulta.return_value = {"done": True, "action": "require-pin"}
        r = self.pagar().json()
        self.assertFalse(r["success"])
        self.assertFalse(r["retry_safe"])

    def test_consulta_nao_finalizada_nao_autoriza_reenvio(self):
        self.consulta.return_value = {"done": False, "body": {"status": "error"}}
        r = self.pagar().json()
        self.assertEqual(self.revisar()["status"], "unverified")
        self.assertFalse(r["retry_safe"])
        self.assertTrue(r["uncertain"])

    def test_valor_obrigatorio_por_chave_e_contato(self):
        aceitos = {}
        for rota, dados in (("key", self.chave), ("contact", self.contato)):
            antes = len(self.valores)
            r = self.client.post("/pix/" + rota, headers=self.headers, json=dados)
            if len(self.valores) != antes or r.status_code not in (400, 422):
                aceitos[rota] = (r.status_code, self.valores[antes:])
        self.assertEqual(aceitos, {}, "Faltou o valor, mas a API continuou o pagamento.")

    def test_valores_invalidos_devem_parar_antes_do_carrinho(self):
        aceitos = {}
        for valor in ("-1.00", "0.00", "1.999", "NaN"):
            self.headers["X-Request-ID"] = str(uuid.uuid4())
            self.headers["X-CashPix-Withdrawal-ID"] = str(uuid.uuid4())
            antes = len(self.valores)
            r = self.pagar(amount=valor)
            if len(self.valores) != antes or r.status_code not in (400, 422):
                aceitos[valor] = (r.status_code, self.valores[antes:])
        self.assertEqual(aceitos, {}, "Valores inválidos precisam ser barrados na entrada.")

    def test_valor_enviado_e_registrado_devem_coincidir(self):
        r = self.pagar(amount="1.999")
        if r.status_code in (400, 422):
            self.compra.assert_not_called()
            return
        self.assertEqual(r.status_code, 200, r.text)
        with closing(sqlite3.connect(self.db_path)) as db:
            salvo = db.execute(
                "SELECT amount FROM pix_payments WHERE id = ?",
                (self.tentativa,)
            ).fetchone()
        self.assertIsNotNone(salvo)
        self.assertEqual(self.valores, [salvo[0]], "O carrinho e o diário divergem.")

    def test_falha_acessoria_nao_apaga_confirmacao_por_contato(self):
        core.get_raf_context.side_effect = TimeoutError()
        r = self.client.post("/pix/contact", headers=self.headers,
                             json={**self.contato, "amount": "10.00"})
        self.assertEqual(self.compra.call_count, 1)
        self.consulta.assert_called_once()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["success"])

    def test_consulta_vazia_nao_indica_destinatario_encontrado(self):
        with patch.object(pix, "post_pix_payment_by_key", return_value={}):
            r = self.client.post("/pix/lookup", params=self.chave, headers=self.headers)
        self.assertFalse(r.is_success and r.json().get("found"))

    def test_saldo_malformado_nao_indica_zero_confirmado(self):
        with patch.object(pix, "get_balance", return_value={"amount": "indisponível"}):
            r = self.client.get("/pix/balance", headers=self.headers)
        self.assertFalse(r.is_success and r.json().get("success")
                         and r.json().get("balance", {}).get("available") == 0)


    def historico(self):
        r = self.client.get("/pix/history", headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["transactions"]

    def test_reserva_concorrente_por_saque(self):
        inicio = threading.Barrier(6)

        def enviar(_):
            headers = {**self.headers, "X-Request-ID": str(uuid.uuid4())}
            inicio.wait(timeout=5)
            r = self.client.post("/pix/key", headers=headers, json={**self.chave, "amount": "10.00"})
            if r.status_code == 409:
                self.assertFalse(r.json()["detail"]["retry_safe"])
            return r.status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(enviar, range(6)))
        self.assertEqual(sorted(codes), [200] + [409] * 5)
        self.assertEqual(len(self.historico()), 1)
        self.assertEqual(self.compra.call_count, 1)

    def test_contato_repetido_com_chave_estavel(self):
        h = {"Authorization": self.headers["Authorization"], "Idempotency-Key": self.tentativa}
        for status in (200, 409):
            h["X-Request-ID"] = str(uuid.uuid4())
            r = self.client.post("/pix/contact", headers=h, json={**self.contato, "amount": "2.5"})
            self.assertEqual(r.status_code, status, r.text)
        self.assertEqual(self.valores, ["2.50"])
        self.assertEqual(self.historico()[0]["id"], self.tentativa)

    def test_sem_identificador_ou_com_identificador_invalido(self):
        self.headers = {"Authorization": self.headers["Authorization"]}
        self.assertEqual(self.pagar().status_code, 422)
        self.headers["X-Request-ID"] = "invalido"
        self.assertEqual(self.pagar().status_code, 422)
        self.compra.assert_not_called()

    def test_reenvio_apos_timeout_nao_repete_compra(self):
        self.compra.side_effect = TimeoutError()
        self.assertEqual(self.pagar().status_code, 500)
        self.assertEqual(self.revisar()["status"], "unverified")
        self.headers["X-Request-ID"] = str(uuid.uuid4())
        self.assertEqual(self.pagar().status_code, 409)
        self.assertEqual(self.compra.call_count, 1)
        self.assertEqual(self.historico()[0]["cart_id"], "cart-1")

    def test_falha_na_preparacao_libera_tentativa(self):
        with patch.object(core, "get_pins", side_effect=TimeoutError()):
            r = self.pagar()
        self.assertTrue(r.json()["detail"]["retry_safe"])
        self.assertEqual(self.historico(), [])
        self.assertTrue(self.pagar().json()["success"])
        self.assertEqual(self.compra.call_count, 1)

    def test_revisao_concilia_sem_reenviar(self):
        self.consulta.side_effect = TimeoutError()
        self.assertEqual(self.pagar().status_code, 500)
        self.assertEqual(self.historico()[0]["status"], "processing")
        self.consulta.side_effect = None
        self.assertEqual(self.revisar()["status"], "completed")
        self.assertEqual(self.historico()[0]["status"], "aprovado")
        self.assertEqual(self.compra.call_count, 1)

    def test_recusa_definitiva_so_admite_nova_tentativa(self):
        self.consulta.return_value = {"done": True, "body": {"status": "rejected"}}
        self.assertTrue(self.pagar().json()["retry_safe"])
        self.assertEqual(self.pagar().status_code, 409)
        self.headers["X-Request-ID"] = str(uuid.uuid4())
        self.consulta.return_value = {"done": True, "status": 101, "orderId": 5}
        self.assertTrue(self.pagar().json()["success"])
        self.assertEqual(self.compra.call_count, 2)

    def test_diario_persiste_entre_processos(self):
        self.assertTrue(self.pagar(amount="10").json()["success"])
        script = (
            "from app import journal; import json; "
            "r=journal.history('cashpix', 1, 0).transactions[0]; "
            "print(json.dumps([r.id, r.amount, r.run_id, r.status]))"
        )
        output = subprocess.check_output([sys.executable, "-c", script], text=True)
        self.assertEqual(json.loads(output), [self.tentativa, "10.00", "run-cart-1", "aprovado"])

    def test_diario_anterior_continua_consultavel_e_bloqueia_reenvio(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("CREATE TABLE cashpix_purchases "
                       "(attempt_id TEXT PRIMARY KEY,withdrawal_id TEXT,amount TEXT,"
                       "cart_id TEXT,run_id TEXT,pix_id TEXT)")
            db.execute("INSERT INTO cashpix_purchases VALUES(?,?,?,?,?,?)",
                       (self.tentativa, self.saque, "10.00", "cart-old", "run-old", "pix-old"))
        self.assertEqual(self.revisar()["reference"], "pix-old")
        self.assertEqual(self.pagar().status_code, 409)
        self.headers["X-Request-ID"] = str(uuid.uuid4())
        self.assertEqual(self.pagar().status_code, 409)
        self.compra.assert_not_called()

    def test_diario_inacessivel_impede_compra(self):
        with patch.dict(os.environ, {"CASHPIX_REVIEW_JOURNAL_PATH": os.path.dirname(self.db_path)}):
            self.assertEqual(self.pagar().status_code, 503)
        self.compra.assert_not_called()

    def test_falha_ao_gravar_carrinho_impede_compra(self):
        with patch("app.journal.submitting", side_effect=sqlite3.OperationalError()):
            self.assertEqual(self.pagar().status_code, 503)
        self.compra.assert_not_called()

    def test_falha_ao_gravar_run_mantem_bloqueio(self):
        with patch("app.journal.save_run", side_effect=sqlite3.OperationalError()):
            r = self.pagar()
        self.assertFalse(r.json()["detail"]["retry_safe"])
        self.assertEqual(self.pagar().status_code, 409)
        self.assertEqual(self.compra.call_count, 1)

    def test_historico_e_revisao_separados_por_cliente(self):
        self.assertEqual(self.pagar().status_code, 200)
        with patch.dict(os.environ, {"COINPIX_PIX_API_TOKEN": "teste-outro"}):
            self.headers["Authorization"] = "Bearer teste-outro"
            self.assertEqual(self.historico(), [])
            self.assertEqual(self.pagar().status_code, 403)
            r = self.client.post("/pix/payment-review", headers=self.headers, json={
                "attempt_id": self.tentativa, "withdrawal_id": self.saque, "amount": "10.00",
            })
            self.assertEqual(r.status_code, 403)

    def test_respostas_ambiguas_nao_aprovam_nem_liberam_reenvio(self):
        for raw in (
            {"done": True},
            {"done": True, "body": "inválido"},
            {"done": True, "status": "completed"},
            {"done": True, "status": "processing", "orderId": 1},
            {"done": False, "body": {"status": "completed", "done": True, "orderId": 1}},
            {"done": True, "status": "failed", "orderId": 1},
            {"done": True, "status": "error"},
            {"done": True, "body": {"status": "completed", "orderId": 1, "title": "Pix cancelado"}},
            {"done": True, "action": "require-pin", "body": {"status": "completed", "orderId": 1}},
            {"done": True, "status": "cancelled", "body": {"status": 101, "orderId": 1}},
        ):
            with self.subTest(raw=raw):
                self.headers["X-Request-ID"] = self.tentativa = str(uuid.uuid4())
                self.headers["X-CashPix-Withdrawal-ID"] = self.saque = str(uuid.uuid4())
                self.consulta.return_value = raw
                r = self.pagar().json()
                self.assertFalse(r["success"])
                self.assertFalse(r["retry_safe"])
                self.assertTrue(r["uncertain"])
                self.assertEqual(self.revisar()["status"], "unverified")

    def test_body_serializado_e_comprovante_confiavel(self):
        url = "https://recargapay.com.br/user/history/42/voucher"
        self.consulta.return_value = {"done": True, "body": json.dumps({
            "status": 101, "callToActions": [{"right": {"url": url}}],
        })}
        self.assertEqual(self.pagar().json()["transaction"]["receipt_url"], url)
        self.assertEqual(self.revisar()["receipt_url"], url)

    def test_saldo_zero_legitimo_e_respostas_invalidas(self):
        with patch.object(pix, "get_balance") as balance:
            for raw in ({}, None, {"amount": "NaN"}, {"amount": "Infinity"}, {"amount": None}):
                balance.return_value = raw
                self.assertEqual(self.client.get("/pix/balance", headers=self.headers).status_code, 502)
            balance.return_value = {"amount": 0, "walletOk": True}
            r = self.client.get("/pix/balance", headers=self.headers)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["balance"]["available"], 0)


    def test_railway_so_paga_com_diario_no_volume(self):
        volume = str(Path(self.db_path).parent)
        with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT_ID": "teste", "RAILWAY_VOLUME_MOUNT_PATH": ""}):
            self.assertEqual(self.pagar().status_code, 503)
            os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = volume
            os.environ["CASHPIX_REVIEW_JOURNAL_PATH"] = str(Path(volume).parent / "fora.sqlite3")
            self.assertEqual(self.pagar().status_code, 503)
            self.compra.assert_not_called()
            os.environ["CASHPIX_REVIEW_JOURNAL_PATH"] = ""
            self.assertEqual(self.pagar().status_code, 200)
            self.assertTrue((Path(volume) / "cashpix-review.sqlite3").is_file())

    def test_duplicata_nao_deve_alterar_valor_original(self):
        del self.headers["X-CashPix-Withdrawal-ID"]
        self.assertEqual(self.pagar(amount="10.0").status_code, 200)
        self.assertEqual(self.pagar(amount="12").status_code, 409)
        self.assertEqual(self.valores, ["10.00"])
        self.assertEqual(self.historico()[0]["amount"], "10.00")

    def test_chave_vazia_ou_destinatario_ausente(self):
        with patch.object(pix, "post_pix_payment_by_key") as buscar:
            params = {**self.chave, "key_value": " "}
            self.assertEqual(self.client.post("/pix/lookup", params=params, headers=self.headers).status_code, 422)
            buscar.assert_not_called()
            for raw in ({"id": "1"}, {"id": "1", "receiver": {}}, {"receiver": {"name": "A"}}):
                buscar.return_value = raw
                r = self.client.post("/pix/lookup", params=self.chave, headers=self.headers)
                self.assertEqual(r.status_code, 502)

    def test_valor_invalido_por_contato(self):
        for valor in ("-0.01", "0", "1e2", "0.001", "NaN", "1,00", " 10", "123456789.00", None):
            r = self.client.post("/pix/contact", headers=self.headers, json={**self.contato, "amount": valor})
            self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(self.valores, [])
        self.compra.assert_not_called()

    def test_erro_em_resposta_nao_libera_saque(self):
        self.consulta.return_value = {"done": True, "success": False,
                                      "body": {"status": 101, "orderId": "a"}}
        self.assertTrue(self.pagar().json()["uncertain"])
        self.assertFalse(self.revisar()["authoritative"])
        self.assertEqual(self.pagar().status_code, 409)

    def test_revisao_rejeita_saque_ou_valor_diferente(self):
        self.assertEqual(self.pagar().status_code, 200)
        self.consulta.reset_mock()
        for saque, valor in ((str(uuid.uuid4()), "10.00"), (self.saque, "9.99")):
            r = self.client.post("/pix/payment-review", headers=self.headers, json={
                "attempt_id": self.tentativa, "withdrawal_id": saque, "amount": valor,
            })
            self.assertEqual(r.json()["status"], "unavailable")
        self.consulta.assert_not_called()

    def test_idempotency_key_sem_x_request_id(self):
        self.headers = {"Authorization": self.headers["Authorization"], "Idempotency-Key": self.tentativa}
        r = self.pagar()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["x-request-id"], self.tentativa)
        self.assertEqual(self.pagar().status_code, 409)
        self.assertEqual(self.compra.call_count, 1)

    def test_comprovante_externo_nao_confirma_pagamento(self):
        self.consulta.return_value = {"done": True, "status": 101, "callToActions": [
            {"url": "https://example.org/voucher"},
        ]}
        r = self.pagar().json()
        self.assertTrue(r["uncertain"])
        self.assertNotIn("receipt_url", r["transaction"])
        self.assertEqual(self.revisar()["status"], "unverified")


class CompraSemRedirecionamento(unittest.TestCase):
    def test_nao_reenvia_post_em_redirecionamento(self):
        with patch.object(core, "_ensure_auth"), patch.object(core.session, "post") as post:
            post.return_value.status_code = 307
            with self.assertRaises(core.requests.HTTPError):
                core.execute_purchase("cart-local")
            post.assert_called_once()
            self.assertFalse(post.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
