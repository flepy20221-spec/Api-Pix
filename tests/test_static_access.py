import os
import unittest
from unittest.mock import patch

import requests
from fastapi import HTTPException

from app import core
from app.routers import status


class StaticAccessTest(unittest.TestCase):
    def test_expired_metadata_or_401_does_not_refresh_or_repeat_in_manual_mode(self):
        response = requests.Response()
        response.status_code = 401
        with patch.dict(os.environ, {"RECARGA_AUTO_RENEW": "false"}), \
             patch.object(core, "renovar_bearer_token") as renew, \
             patch.object(core, "bearer_expirado", return_value=True), \
             patch.object(core.session, "get", return_value=response) as get:
            core._ensure_auth()
            core._check_401(response)
            result = core._request_with_auth_retry(lambda: core.session.get("https://example.invalid"))
        renew.assert_not_called()
        get.assert_called_once()
        self.assertIs(result, response)

    def test_manual_renewal_is_disabled_without_provider_calls(self):
        with patch.dict(os.environ, {"RECARGA_AUTO_RENEW": "false"}), \
             patch.object(core.requests, "post") as post:
            with self.assertRaises(RuntimeError):
                core.renovar_bearer_token()
            with self.assertRaises(HTTPException) as raised:
                status.renew_token(force=True)
        self.assertEqual(raised.exception.status_code, 409)
        post.assert_not_called()

    def test_status_reports_only_the_manual_access_token(self):
        with patch.dict(os.environ, {"RECARGA_AUTO_RENEW": "false"}):
            response = status.get_status()
        self.assertEqual(len(response.tokens), 1)
        self.assertFalse(response.tokens[0].auto_renew)

    def test_other_services_keep_the_existing_default_behavior(self):
        with patch.dict(os.environ, {"RECARGA_AUTO_RENEW": "true"}):
            self.assertTrue(core._auto_renew_enabled())
