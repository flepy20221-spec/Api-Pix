import json
import os
import time
import unittest
from unittest.mock import patch

import requests
from fastapi.testclient import TestClient

from app import core
from main import app
from tests.journal_case import JournalCase


class ClientHeadersTest(JournalCase):
    def test_startup_sends_headers_from_the_working_capture(self):
        response = requests.Response()
        response.status_code = 200
        response._content = b'{}'
        with patch.object(core, "_ensure_auth"), \
             patch.object(core.session, "send", return_value=response) as send:
            core.get_startup()
        request = send.call_args.args[0]
        expected = {
            "x-app-version": "1148",
            "x-build-date": "2026-11-27T15:50:34Z",
            "x-threeds2-sdk-version": "2.2.27",
            "x-threeds2-return-url": "recarga://adyen/3ds",
            "Accept-Encoding": "gzip, deflate",
            "referer": "https://recargapay.com.br/",
            "x-screen": "/",
        }
        for key, value in expected.items():
            self.assertEqual(request.headers[key], value)
        self.assertIn("RecargaPay/5.11.37.2401148", request.headers["user-agent"])
        self.assertIn("Android 12; moto g31", request.headers["user-agent"])
        self.assertNotIn("x-pin", request.headers)

    def test_renewal_uses_current_bearer_in_python_login_headers(self):
        google = requests.Response()
        google.status_code = 200
        google._content = b'{"access_token":"google-test-token"}'
        login = requests.Response()
        login.status_code = 200
        login._content = json.dumps({
            "access_token": "renewed-test-token",
            "refresh_token": "refresh-test-token",
            "expires": int((time.time() + 86400) * 1000),
        }).encode()
        with patch.dict(core._state), patch.dict(core.session.headers), \
             patch.object(core.requests, "post", side_effect=[google, login]) as post:
            core._state["bearer_token"] = "current-test-token"
            core.renovar_bearer_token()
            headers = post.call_args.kwargs["headers"]
            self.assertEqual(headers["x-app-version"], core.APP_VERSION)
            self.assertEqual(headers["x-build-date"], core.BUILD_DATE)
            self.assertEqual(headers["user-agent"], core.USER_AGENT)
            self.assertEqual(headers["x-threeds2-sdk-version"], core.THREEDS2_SDK_VERSION)
            self.assertEqual(headers["content-type"], "application/x-www-form-urlencoded;charset=UTF-8")
            self.assertEqual(headers["authorization"], "Bearer current-test-token")
            self.assertEqual(headers["x-user"], core.USER_ID)
            self.assertEqual(core.session.headers["authorization"], "Bearer renewed-test-token")

    def test_payment_fingerprint_uses_the_browser_user_agent(self):
        self.assertTrue(core.DEVICE_FINGERPRINT["userAgent"].startswith("Mozilla/5.0"))
        self.assertEqual(core.DEVICE_FINGERPRINT["userAgent"], core.USER_AGENT.split(" ", 1)[1])

    def test_wallet_403_does_not_blame_key_or_reach_payment(self):
        response = requests.Response()
        response.status_code = 403
        response._content = b'PRIVATE-PROVIDER-CONTENT'
        error = requests.HTTPError("PRIVATE-PROVIDER-CONTENT", response=response)
        with patch.dict(os.environ, {"PIX_API_TOKEN": "test-service-token"}), \
             patch.object(core, "_ensure_auth"), \
             patch.object(core, "get_pins", side_effect=error), \
             patch.object(core, "post_pix_payment_by_key") as lookup, \
             patch.object(core, "execute_purchase") as purchase:
            result = TestClient(app).post(
                "/pix/key",
                headers={"Authorization": "Bearer test-service-token", "X-Request-ID": self.attempt},
                json={"key_type": "EMAIL", "key_value": "person@example.com", "amount": "0.01"},
            )
        self.assertEqual(result.status_code, 503)
        detail = result.json()["detail"]
        self.assertTrue(detail["retry_safe"])
        self.assertFalse(detail["uncertain"])
        self.assertNotIn("chave", detail["message"].lower())
        self.assertNotIn("PRIVATE-PROVIDER-CONTENT", result.text)
        lookup.assert_not_called()
        purchase.assert_not_called()

    def test_payment_uses_pix_authentication_without_mobile_bootstrap(self):
        from unittest.mock import call

        with patch.object(core, "_ensure_auth"), \
             patch.object(core, "get_startup", side_effect=AssertionError("Unused app bootstrap")) as startup, \
             patch.object(core, "get_pins", return_value={"statusCode": 0}) as pins, \
             patch.object(core, "get_pix_participants", return_value=[]), \
             patch.object(core, "post_pix_payment_by_key", return_value={"id": "test-pix"}), \
             patch.object(core, "create_shopping_cart", return_value={"id": "test-cart"}), \
             patch.object(core, "set_payment_method", return_value={}), \
             patch.object(core, "post_sr_session", return_value={}), \
             patch.object(core, "execute_purchase", return_value={"runId": "test-run"}) as purchase, \
             patch.object(core, "poll_status", return_value={"done": True, "body": {"status": 101}}):
            result = core.fluxo_pix_por_chave("EMAIL", "person@example.com", "0.01")
        startup.assert_not_called()
        self.assertEqual(pins.call_args_list, [call(), call(pin=core.PIN_CODE)])
        purchase.assert_called_once_with("test-cart", pin=core.PIN_CODE)
        self.assertEqual(result["result"]["status"], 101)

    def test_invalid_pin_still_stops_before_any_purchase(self):
        with patch.object(core, "_ensure_auth"), \
             patch.object(core, "get_pins", side_effect=[{"statusCode": 0}, {"statusCode": 1}]), \
             patch.object(core, "get_pix_participants", return_value=[]), \
             patch.object(core, "post_pix_payment_by_key", return_value={"id": "test-pix"}), \
             patch.object(core, "create_shopping_cart", return_value={"id": "test-cart"}), \
             patch.object(core, "set_payment_method", return_value={}), \
             patch.object(core, "execute_purchase") as purchase:
            with self.assertRaises(core.PixPreparationError) as raised:
                core.fluxo_pix_por_chave("EMAIL", "person@example.com", "0.01")
        self.assertEqual(raised.exception.stage, "pin_verification")
        purchase.assert_not_called()


if __name__ == "__main__":
    unittest.main()
