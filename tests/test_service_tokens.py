import unittest
from unittest.mock import patch

from main import _valid_service_token
from tests.journal_case import JournalCase


class ServiceTokenTest(JournalCase):
    def test_cashpix_coinpix_and_pupuia_tokens_are_independently_accepted(self):
        with patch.dict("os.environ", {
            "PIX_API_TOKEN": "cashpix-secret",
            "COINPIX_PIX_API_TOKEN": "coinpix-secret",
            "PUPUIA_PIX_API_TOKEN": "pupuia-secret",
        }):
            self.assertTrue(_valid_service_token("cashpix-secret"))
            self.assertTrue(_valid_service_token("coinpix-secret"))
            self.assertTrue(_valid_service_token("pupuia-secret"))
            self.assertFalse(_valid_service_token("wrong"))
            self.assertFalse(_valid_service_token(""))

    def test_missing_tokens_fail_closed(self):
        with patch.dict("os.environ", {
            "PIX_API_TOKEN": "",
            "COINPIX_PIX_API_TOKEN": "",
            "PUPUIA_PIX_API_TOKEN": "",
        }):
            self.assertFalse(_valid_service_token("cashpix-secret"))

    def test_pupuia_can_authenticate_without_another_clients_secret(self):
        from fastapi.testclient import TestClient
        from main import app

        with patch.dict("os.environ", {
            "PIX_API_TOKEN": "",
            "COINPIX_PIX_API_TOKEN": "",
            "PUPUIA_PIX_API_TOKEN": "pupuia-secret",
        }):
            client = TestClient(app)
            self.assertEqual(client.get("/pix/history", headers={
                "Authorization": "Bearer pupuia-secret",
            }).status_code, 200)
            self.assertEqual(client.get("/pix/history", headers={
                "Authorization": "Bearer wrong-secret",
            }).status_code, 401)


if __name__ == "__main__":
    unittest.main()

