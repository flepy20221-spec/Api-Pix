import json
import os
import subprocess
import sys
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

    def test_new_process_ignores_legacy_session_environment_values(self):
        env = {**os.environ, "BEARER_TOKEN": "legacy-bearer", "RECARGA_REFRESH_TOKEN": "legacy-refresh", "BEARER_EXPIRES": "99999999999999999"}
        script = (
            "import json; from app import core; "
            "print(json.dumps([core._state['bearer_token'], core._state['bearer_expires'], "
            "core._state['recarga_refresh_token'], core.session.headers['authorization']]))"
        )
        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), ["", 0, "", "Bearer "])

    def test_generated_session_is_kept_in_memory_without_writing_environment(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(core.requests, "post", side_effect=[self.google, self.login]):
            core.renovar_bearer_token()
            self.assertNotIn("BEARER_TOKEN", os.environ)
            self.assertNotIn("RECARGA_REFRESH_TOKEN", os.environ)
            self.assertNotIn("BEARER_EXPIRES", os.environ)
        self.assertEqual(core._state["bearer_token"], "new-test-bearer")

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
                seen = []

                def send():
                    seen.append(core.session.headers["authorization"])
                    return response(status if len(seen) == 1 else 200, {})

                with patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth:
                    result = core._request_with_auth_retry(send)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(len(seen), 2)
                self.assertEqual(seen[-1], "Bearer new-test-bearer")
                self.assertEqual(auth.call_count, 2)
                self.assertEqual(auth.call_args_list[0].args[0], "https://oauth2.googleapis.com/token")
                self.assertEqual(auth.call_args_list[1].kwargs["data"]["grant_type"], "google_access_token")

    def test_recovery_stops_after_google_retry_is_also_rejected(self):
        with patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth, \
             patch.object(core.session, "get", return_value=response(403, {})) as query:
            result = core._request_with_auth_retry(lambda: core.session.get("https://example.invalid/"))
        self.assertEqual(result.status_code, 403)
        self.assertEqual(query.call_count, 2)
        self.assertEqual(auth.call_count, 2)

    def test_failed_initial_login_stops_before_provider_or_purchase_requests(self):
        core._state["bearer_token"] = ""
        core._state["bearer_expires"] = 0
        with patch.object(core.requests, "post", side_effect=[self.google, response(403, {})]) as auth, \
             patch.object(core.session, "get") as query, \
             patch.object(core.session, "post") as purchase:
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                core.get_balance()
        self.assertEqual(auth.call_count, 2)
        query.assert_not_called()
        purchase.assert_not_called()

    def test_empty_login_response_preserves_existing_session(self):
        with patch.object(core.requests, "post", side_effect=[self.google, response(200, {})]):
            with self.assertRaisesRegex(RuntimeError, "access_token"):
                core.renovar_bearer_token()
        self.assertEqual(core._state["bearer_token"], "old-test-bearer")
        self.assertEqual(core._state["recarga_refresh_token"], "old-test-refresh")

    def test_manual_renewal_uses_the_same_recovery_as_automatic_expiry(self):
        import os
        from fastapi.testclient import TestClient
        from main import app

        with patch.dict(os.environ, {"PIX_API_TOKEN": "renewal-test-service-token"}), \
             patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth:
            result = TestClient(app).post(
                "/status/renew?force=true",
                headers={"Authorization": "Bearer renewal-test-service-token"},
            )
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["success"])
        self.assertEqual(core._state["bearer_token"], "new-test-bearer")
        self.assertEqual(auth.call_count, 2)
        self.assertEqual(auth.call_args.kwargs["data"]["grant_type"], "google_access_token")

    def test_provider_entry_points_generate_a_session_when_runtime_is_empty(self):
        calls = [
            (core.get_pix_contact_overview, (), {}, "get"),
            (core.get_pix_keys, (), {}, "get"),
            (core.get_pix_participants, (), {}, "get"),
            (core.get_creditcards, (), {}, "get"),
            (core.post_pix_payment_by_contact, ("test-person", "test-account"), {"integrity_hash": "test-hash"}, "post"),
            (core.create_shopping_cart, ("test-pix", "0.01"), {}, "post"),
            (core.set_payment_method, ("test-cart",), {}, "put"),
            (core.post_sr_session, (), {}, "post"),
            (core.execute_purchase, ("test-cart",), {}, "post"),
            (core.poll_status, ("test-cart", "test-run"), {}, "get"),
            (core.get_raf_context, (), {}, "get"),
        ]
        for function, args, kwargs, method in calls:
            with self.subTest(function=function.__name__):
                core._state.update(bearer_token="", bearer_expires=0)
                core.session.headers["authorization"] = "Bearer "
                with patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth, \
                     patch.object(core.session, method, return_value=response(200, {"done": True})) as provider:
                    function(*args, **kwargs)
                self.assertEqual(auth.call_count, 2)
                provider.assert_called_once()
                self.assertEqual(provider.call_args.kwargs["headers"]["authorization"], "Bearer new-test-bearer")

    def test_expired_session_is_renewed_once_for_concurrent_requests(self):
        core._state["bearer_expires"] = int((time.time() - 60) * 1000)
        with patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth:
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda _: core._ensure_auth(), range(20)))
        self.assertEqual(auth.call_count, 2)
        self.assertEqual(core._state["login_count"], 1)

    def test_valid_session_is_reused_until_its_actual_expiration(self):
        core._state["bearer_expires"] = int((time.time() + 60) * 1000)
        with patch.object(core.requests, "post") as auth:
            core._ensure_auth()
        auth.assert_not_called()

    def test_unknown_expiry_keeps_current_session_until_provider_refuses_it(self):
        core._state["bearer_expires"] = 0
        with patch.object(core.requests, "post") as auth:
            core._ensure_auth()
        auth.assert_not_called()

    def test_google_refresh_stays_direct_while_recarga_login_uses_proxy(self):
        from urllib.parse import urlsplit, unquote

        with patch.object(core, "RECARGA_PROXY_HOST", "proxy.example.com"), \
             patch.object(core, "RECARGA_PROXY_PORT", "823"), \
             patch.object(core, "RECARGA_PROXY_USERNAME", "test@user"), \
             patch.object(core, "RECARGA_PROXY_PASSWORD", "test:secret"), \
             patch.object(core.requests, "post", side_effect=[self.google, self.login]) as auth:
            core.renovar_bearer_token()
        google, login = auth.call_args_list
        self.assertNotIn("proxies", google.kwargs)
        proxy = urlsplit(login.kwargs["proxies"]["https"])
        self.assertEqual(proxy.hostname, "proxy.example.com")
        self.assertEqual(proxy.port, 823)
        self.assertEqual(unquote(proxy.username), "test@user")
        self.assertEqual(unquote(proxy.password), "test:secret")
        self.assertFalse(core.session.trust_env)

    def test_recarga_session_uses_configured_proxy_for_wallet_and_purchase(self):
        with patch.object(core, "RECARGA_PROXY_HOST", "proxy.example.com"), \
             patch.object(core, "RECARGA_PROXY_PORT", "823"), \
             patch.object(core, "RECARGA_PROXY_USERNAME", "test-user"), \
             patch.object(core, "RECARGA_PROXY_PASSWORD", "test-secret"):
            configured = core._make_session()
            expected = core._recarga_proxies()
        with patch.object(core, "session", configured), \
             patch.object(configured, "send", side_effect=[response(200, {"walletOk": True}), response(200, {"runId": "test-run"})]) as send, \
             patch.object(core.requests, "post") as auth:
            core.get_balance()
            core.execute_purchase("test-cart", pin="test-pin")
        auth.assert_not_called()
        self.assertEqual(send.call_count, 2)
        for item in send.call_args_list:
            self.assertEqual(dict(item.kwargs["proxies"]), expected)
            self.assertTrue(item.kwargs["verify"])
        self.assertTrue(send.call_args_list[1].args[0].url.endswith("/purchases"))

    def test_html_edge_block_does_not_regenerate_a_valid_bearer(self):
        blocked = response(403, {})
        blocked.headers.update({"Content-Type": "text/html", "Server": "CloudFront"})
        blocked._content = b'<html>Request blocked. Generated by cloudfront.</html>'
        with patch.object(core.session, "get", return_value=blocked) as query, \
             patch.object(core.requests, "post") as auth:
            with self.assertRaises(requests.HTTPError):
                core.get_balance()
        query.assert_called_once()
        auth.assert_not_called()
        self.assertEqual(core._state["bearer_token"], "old-test-bearer")

    def test_wallet_read_ignores_global_proxy_environment(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://legacy-proxy.example.com:823", "ALL_PROXY": "http://legacy-proxy.example.com:823"}), \
             patch.object(core.session, "send", return_value=response(200, {"walletOk": True})) as send:
            core.get_balance()
        self.assertEqual(dict(send.call_args.kwargs["proxies"]), {})
        self.assertTrue(send.call_args.kwargs["verify"])

    def test_proxy_connection_error_never_exposes_credentials(self):
        with patch.object(core.requests, "post", side_effect=[self.google, requests.exceptions.ProxyError("http://test-user:PRIVATE-PROXY-SECRET@proxy.example.com:823")]):
            with self.assertRaisesRegex(RuntimeError, "proxy no login RecargaPay") as error:
                core.renovar_bearer_token()
        self.assertNotIn("PRIVATE-PROXY-SECRET", str(error.exception))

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

    def test_explicit_cloudfront_country_denial_is_identified_without_html(self):
        error = response(403, {})
        error.headers.update({"Content-Type": "text/html", "Server": "CloudFront", "x-amz-cf-pop": "IAD89-P1"})
        error._content = b'<html>The Amazon CloudFront distribution is configured to block access from your country. PRIVATE-PAGE-CONTENT</html>'
        detail = str(core._auth_failure("RecargaPay", error))
        self.assertIn("edge=cloudfront", detail)
        self.assertIn("reason=country_blocked", detail)
        self.assertIn("pop=IAD89-P1", detail)
        self.assertNotIn("PRIVATE-PAGE-CONTENT", detail)

    def test_generic_cloudfront_denial_does_not_claim_a_country_rule(self):
        error = response(403, {})
        error.headers.update({"Content-Type": "text/html", "Server": "CloudFront"})
        error._content = b'<html>The request could not be satisfied. Request blocked. Generated by cloudfront.</html>'
        detail = str(core._auth_failure("RecargaPay", error))
        self.assertIn("edge=cloudfront", detail)
        self.assertIn("reason=request_blocked", detail)
        self.assertNotIn("country_blocked", detail)

    def test_cloudflare_challenge_is_reported_without_challenge_contents(self):
        error = response(403, {})
        error.headers.update({"Content-Type": "text/html", "Server": "cloudflare", "cf-mitigated": "challenge"})
        error._content = b'<html>PRIVATE-CHALLENGE-CONTENT</html>'
        detail = str(core._auth_failure("RecargaPay", error))
        self.assertIn("edge=cloudflare", detail)
        self.assertIn("reason=browser_challenge", detail)
        self.assertNotIn("PRIVATE-CHALLENGE-CONTENT", detail)


if __name__ == "__main__":
    unittest.main()
