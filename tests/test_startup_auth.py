import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app, _initialize_session


class StartupAuthTest(unittest.TestCase):
    def test_startup_generates_session_without_blocking_health(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def pending_login():
            started.set()
            release.wait(timeout=3)

        def validate_balance():
            finished.set()
            return {"walletOk": True}

        with patch("main._ensure_auth", side_effect=pending_login) as initialize, \
             patch("main.get_balance", side_effect=validate_balance) as balance:
            with TestClient(app) as client:
                try:
                    self.assertEqual(client.get("/health").status_code, 200)
                    self.assertTrue(started.wait(timeout=1))
                    initialize.assert_called_once()
                finally:
                    release.set()
                self.assertTrue(finished.wait(timeout=1))
                balance.assert_called_once()

    def test_startup_refusal_does_not_log_private_exception_text(self):
        with patch("main._ensure_auth", side_effect=RuntimeError("PRIVATE-EXCEPTION-CONTENT")), \
             patch("main.get_balance") as balance:
            with self.assertLogs("recargapay", level="WARNING") as logs:
                _initialize_session()
        balance.assert_not_called()
        self.assertIn("RuntimeError", " ".join(logs.output))
        self.assertNotIn("PRIVATE-EXCEPTION-CONTENT", " ".join(logs.output))

    def test_balance_refusal_does_not_log_private_response_contents(self):
        with patch("main._ensure_auth"), \
             patch("main.get_balance", side_effect=RuntimeError("PRIVATE-BALANCE-CONTENT")):
            with self.assertLogs("recargapay", level="WARNING") as logs:
                _initialize_session()
        self.assertIn("[Wallet]", " ".join(logs.output))
        self.assertNotIn("PRIVATE-BALANCE-CONTENT", " ".join(logs.output))
