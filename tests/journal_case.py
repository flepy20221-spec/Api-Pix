"""Banco isolado por teste, inclusive se o ambiente já indicar outro diário."""
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


class JournalCase(unittest.TestCase):
    def setUp(self):
        self.attempt = str(uuid.uuid4())
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {
            "CASHPIX_REVIEW_JOURNAL_PATH": str(Path(folder.name) / "test.sqlite3"),
            "RAILWAY_ENVIRONMENT_ID": "",
            "PIX_API_TOKEN": "",
            "COINPIX_PIX_API_TOKEN": "",
            "PUPUIA_PIX_API_TOKEN": "",
        })
        env.start()
        self.addCleanup(env.stop)
