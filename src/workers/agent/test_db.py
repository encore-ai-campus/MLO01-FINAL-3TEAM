import os
import unittest
from unittest.mock import patch

from .db import connection_options


class ConnectionTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_required_and_local(self):
        self.assertEqual(connection_options(required=False), {})
        with self.assertRaises(SystemExit):
            connection_options(required=True)

    def test_secret(self):
        dsn = "postgresql://worker@postgres:5432/voc?sslmode=verify-full"
        with patch.dict(os.environ, DATABASE_URL=dsn):
            self.assertEqual(connection_options(required=True), {"conninfo": dsn})

    def test_redaction(self):
        for dsn in ("password=example", "invalid-example"):
            with patch.dict(os.environ, DATABASE_URL=dsn), self.assertRaises(SystemExit) as exc:
                connection_options(required=True)
            self.assertNotIn("example", str(exc.exception))
