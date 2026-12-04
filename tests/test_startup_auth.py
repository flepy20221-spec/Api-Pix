import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app, _initialize_session


class StartupAuthTest(unittest.TestCase):
    def test_startup_generates_session_without_blocking_health(self):
        started = threading.Event()
        release = threading.Event()

        def pending_login():
            started.set()
            release.wait(timeout=3)

        with patch("main._ensure_auth", side_effect=pending_login) as initialize:
            with TestClient(app) as client:
                try:
                    self.assertEqual(client.get("/health").status_code, 200)
                    self.assertTrue(started.wait(timeout=1))
                    initialize.assert_called_once()
                finally:
                    release.set()

    def test_startup_refusal_does_not_log_private_exception_text(self):
        with patch("main._ensure_auth", side_effect=RuntimeError("PRIVATE-EXCEPTION-CONTENT")):
            with self.assertLogs("recargapay", level="WARNING") as logs:
                _initialize_session()
        self.assertIn("RuntimeError", " ".join(logs.output))
        self.assertNotIn("PRIVATE-EXCEPTION-CONTENT", " ".join(logs.output))
