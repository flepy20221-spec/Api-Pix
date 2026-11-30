import json
import os
import time
import unittest
from unittest.mock import patch

import requests
from fastapi.testclient import TestClient

from app import core
from main import app


class ClientHeadersTest(unittest.TestCase):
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

    def test_renewal_uses_same_mobile_headers_without_stale_authentication(self):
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
            core.renovar_bearer_token()
            headers = post.call_args.kwargs["headers"]
            self.assertEqual(headers["x-app-version"], core.APP_VERSION)
            self.assertEqual(headers["x-build-date"], core.BUILD_DATE)
            self.assertEqual(headers["user-agent"], core.USER_AGENT)
            self.assertEqual(headers["x-threeds2-sdk-version"], core.THREEDS2_SDK_VERSION)
            self.assertEqual(headers["content-type"], "application/x-www-form-urlencoded;charset=UTF-8")
            self.assertNotIn("authorization", headers)
            self.assertNotIn("x-user", headers)
            self.assertEqual(core.session.headers["authorization"], "Bearer renewed-test-token")

    def test_payment_fingerprint_uses_the_browser_user_agent(self):
        self.assertTrue(core.DEVICE_FINGERPRINT["userAgent"].startswith("Mozilla/5.0"))
        self.assertEqual(core.DEVICE_FINGERPRINT["userAgent"], core.USER_AGENT.split(" ", 1)[1])

    def test_startup_403_does_not_blame_key_or_reach_payment(self):
        response = requests.Response()
        response.status_code = 403
        response._content = b'PRIVATE-PROVIDER-CONTENT'
        error = requests.HTTPError("PRIVATE-PROVIDER-CONTENT", response=response)
        with patch.dict(os.environ, {"PIX_API_TOKEN": "test-service-token"}), \
             patch.object(core, "_ensure_auth"), \
             patch.object(core, "get_startup", side_effect=error), \
             patch.object(core, "post_pix_payment_by_key") as lookup, \
             patch.object(core, "execute_purchase") as purchase:
            result = TestClient(app).post(
                "/pix/key",
                headers={"Authorization": "Bearer test-service-token"},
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


if __name__ == "__main__":
    unittest.main()
