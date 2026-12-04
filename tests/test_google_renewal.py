import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import requests

from app import core


def response(status, data):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data).encode()
    return result


class GoogleRenewalTest(unittest.TestCase):
    def setUp(self):
        self.state = patch.dict(core._state, {
            "bearer_token": "old-test-bearer",
            "bearer_expires": int((time.time() + 86400) * 1000),
            "recarga_refresh_token": "old-test-refresh",
            "login_count": 0,
        })
        self.headers = patch.dict(core.session.headers)
        self.state.start()
        self.headers.start()
        core.session.headers["authorization"] = "Bearer old-test-bearer"
        self.addCleanup(self.state.stop)
        self.addCleanup(self.headers.stop)
        self.google = response(200, {"access_token": "google-test-access", "expires_in": 900})
        self.login = response(200, {
            "access_token": "new-test-bearer",
            "refresh_token": "new-test-refresh",
            "expires": int((time.time() + 86400) * 1000),
        })

    def test_first_request_without_bearer_logs_in_and_reuses_session(self):
        core._state["bearer_token"] = ""
        # An obsolete configured expiry must not make an empty bearer valid.
        core._state["bearer_expires"] = 99999999999999999
        seen = []

        def balance(*args, **kwargs):
            seen.append(kwargs["headers"]["authorization"])
            return response(200, {"walletOk": True})

        with patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth, \
             patch.object(core.session, "get", side_effect=balance):
            core.get_balance()
            core.get_balance()
        self.assertEqual(auth.call_count, 2)
        self.assertEqual(seen, ["Bearer new-test-bearer"] * 2)
        self.assertEqual(core._state["recarga_refresh_token"], "new-test-refresh")

    def test_login_uses_python_form_and_google_response_expiry(self):
        with patch.object(core, "LOGIN_CPF", "123.456.789-09"), \
             patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth:
            core.renovar_bearer_token()
        google_call, login_call = auth.call_args_list
        self.assertEqual(google_call.args[0], "https://oauth2.googleapis.com/token")
        self.assertEqual(google_call.kwargs["data"]["grant_type"], "refresh_token")
        self.assertNotIn("client_secret", google_call.kwargs["data"])
        form = login_call.kwargs["data"]
        self.assertEqual(form["cpf"], "123.456.789-09")
        self.assertEqual(form["google_access_token"], "google-test-access")
        self.assertEqual(form["flow"], "LOGIN")
        self.assertEqual(form["source"], "conflict")
        self.assertEqual(form["hiddenAttributes"], "status-message,features")
        self.assertEqual(form["user_data"], "true")
        self.assertEqual(form["login_only"], "true")
        self.assertEqual(form["terms_and_conditions"], "general-terms,privacy-policy,cc-and-specific-terms")
        self.assertEqual(json.loads(form["device_ids"]), core._device_ids())
        self.assertEqual(json.loads(form["extra_info"])["geo"]["lat"], core.GEO_LAT)
        self.assertNotIn("client_secret", form)
        self.assertEqual(login_call.kwargs["headers"]["x-screen"], "/login/conflict")
        self.assertEqual(login_call.kwargs["headers"]["authorization"], "Bearer old-test-bearer")
        self.assertEqual(login_call.kwargs["headers"]["x-user"], core.USER_ID)
        self.assertAlmostEqual(core._state["google_token_expiry"] - time.time(), 900, delta=3)

    def test_unauthorized_query_retries_with_new_bearer(self):
        for status in (401, 403):
            with self.subTest(status=status):
                core._state["recarga_refresh_token"] = ""
                seen = []

                def send():
                    seen.append(core.session.headers["authorization"])
                    return response(status if len(seen) == 1 else 200, {})

                with patch.object(core.requests, "post", side_effect=[self.google, self.login]):
                    result = core._request_with_auth_retry(send)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(len(seen), 2)
                self.assertEqual(seen[-1], "Bearer new-test-bearer")

    def test_recarga_refresh_is_attempted_before_google(self):
        seen = []

        def send():
            seen.append(core.session.headers["authorization"])
            return response(403 if len(seen) == 1 else 200, {})

        with patch.object(core.requests, "post", return_value=self.login) as auth:
            result = core._request_with_auth_retry(send)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(seen, ["Bearer old-test-bearer", "Bearer new-test-bearer"])
        auth.assert_called_once()
        self.assertEqual(auth.call_args.kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(auth.call_args.kwargs["data"]["refresh_token"], "old-test-refresh")
        self.assertEqual(auth.call_args.kwargs["headers"]["authorization"], "Bearer old-test-bearer")
        self.assertEqual(auth.call_args.kwargs["headers"]["x-screen"], "/")

    def test_rejected_recarga_refresh_falls_back_to_google(self):
        with patch.object(core.requests, "post", side_effect=[response(403, {}), self.google, self.login]) as auth, \
             patch.object(core.session, "get", side_effect=[response(401, {}), response(200, {})]) as query:
            result = core._request_with_auth_retry(lambda: core.session.get("https://example.invalid/"))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(query.call_count, 2)
        self.assertEqual([c.kwargs["data"]["grant_type"] for c in auth.call_args_list],
                         ["refresh_token", "refresh_token", "google_access_token"])
        self.assertEqual(auth.call_args_list[1].args[0], "https://oauth2.googleapis.com/token")

    def test_invalid_refreshed_session_falls_back_once_to_google(self):
        refreshed = response(200, {"access_token": "refreshed-but-rejected", "expires": self.login.json()["expires"]})
        seen = []

        def send():
            seen.append(core.session.headers["authorization"])
            return response(401 if len(seen) < 3 else 200, {})

        with patch.object(core.requests, "post", side_effect=[refreshed, self.google, self.login]) as auth:
            result = core._request_with_auth_retry(send)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(seen, ["Bearer old-test-bearer", "Bearer refreshed-but-rejected", "Bearer new-test-bearer"])
        self.assertEqual(auth.call_args.kwargs["headers"]["authorization"], "Bearer refreshed-but-rejected")

    def test_recovery_stops_after_google_retry_is_also_rejected(self):
        with patch.object(core.requests, "post", side_effect=[self.login, self.google, self.login]) as auth, \
             patch.object(core.session, "get", return_value=response(403, {})) as query:
            result = core._request_with_auth_retry(lambda: core.session.get("https://example.invalid/"))
        self.assertEqual(result.status_code, 403)
        self.assertEqual(query.call_count, 3)
        self.assertEqual(auth.call_count, 3)

    def test_expired_session_can_recover_if_google_login_fails(self):
        core._state["bearer_expires"] = 0
        with patch.object(core.requests, "post", side_effect=[self.google, response(403, {}), self.login]) as auth:
            core._ensure_auth()
        self.assertEqual(core._state["bearer_token"], "new-test-bearer")
        self.assertEqual([c.kwargs["data"]["grant_type"] for c in auth.call_args_list],
                         ["refresh_token", "google_access_token", "refresh_token"])

    def test_empty_refresh_response_preserves_existing_session(self):
        with patch.object(core.requests, "post", return_value=response(200, {})):
            with self.assertRaisesRegex(RuntimeError, "access_token"):
                core.refresh_session()
        self.assertEqual(core._state["bearer_token"], "old-test-bearer")
        self.assertEqual(core._state["recarga_refresh_token"], "old-test-refresh")

    def test_manual_renewal_uses_the_same_recovery_as_automatic_expiry(self):
        import os
        from fastapi.testclient import TestClient
        from main import app

        with patch.dict(os.environ, {"PIX_API_TOKEN": "renewal-test-service-token"}), \
             patch.object(core.requests, "post", side_effect=[self.google, response(403, {}), self.login]) as auth:
            result = TestClient(app).post(
                "/status/renew?force=true",
                headers={"Authorization": "Bearer renewal-test-service-token"},
            )
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["success"])
        self.assertEqual(core._state["bearer_token"], "new-test-bearer")
        self.assertEqual(auth.call_args.kwargs["data"]["grant_type"], "refresh_token")

    def test_expiring_session_is_renewed_once_for_concurrent_requests(self):
        core._state["bearer_expires"] = int((time.time() + 60) * 1000)
        with patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth:
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda _: core._ensure_auth(), range(20)))
        self.assertEqual(auth.call_count, 2)
        self.assertEqual(core._state["login_count"], 1)

    def test_failed_login_preserves_previous_recarga_session(self):
        with patch.object(core.requests, "post", side_effect=[self.google, response(403, {})]):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                core.renovar_bearer_token()
        self.assertEqual(core._state["bearer_token"], "old-test-bearer")
        self.assertEqual(core._state["recarga_refresh_token"], "old-test-refresh")

    def test_purchase_is_never_retried_after_authentication_failure(self):
        with patch.object(core.session, "post", return_value=response(401, {})) as purchase, \
             patch.object(core.requests, "post") as auth:
            with self.assertRaises(requests.HTTPError):
                core.execute_purchase("test-cart", pin="test-pin")
        purchase.assert_called_once()
        auth.assert_not_called()

    def test_auth_error_exposes_only_code_and_response_type(self):
        error = response(403, {"code": "access_denied", "message": "PRIVATE-ACCOUNT-DATA"})
        error.headers["Content-Type"] = "application/json;charset=UTF-8"
        detail = str(core._auth_failure("RecargaPay", error))
        self.assertIn("code=access_denied", detail)
        self.assertIn("response=application/json", detail)
        self.assertNotIn("PRIVATE-ACCOUNT-DATA", detail)


if __name__ == "__main__":
    unittest.main()
