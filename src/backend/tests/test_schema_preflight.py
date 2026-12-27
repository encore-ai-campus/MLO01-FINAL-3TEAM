from contextlib import closing
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from django.core.management.base import CommandError
from django.test import override_settings
import psycopg2
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from apps.tickets.management.commands import run_platform_worker as worker
from config import asgi, schema_preflight as gate
from tests.database import use_database


class StartupTests(unittest.IsolatedAsyncioTestCase):
    @override_settings(VOC_SPLIT_WEB_WORKERS=True)
    async def test_web_never_sends_ready_on_failure(self):
        for error in (gate.SchemaError("missing document_kind"), RuntimeError("private")):
            send = AsyncMock()
            with patch.object(asgi, "check_schema", side_effect=error):
                await asgi.application({"type": "lifespan"}, AsyncMock(), send)
            send.assert_awaited_once()
            event = send.await_args.args[0]
            self.assertEqual(event["type"], "lifespan.startup.failed")
            self.assertNotIn("private", event["message"])

    def test_worker_does_not_claim_jobs(self):
        with (TemporaryDirectory() as root, patch.dict(os.environ, VOC_POLICY_PDF_RUNTIME=root),
              patch.object(worker, "READY") as ready, patch.object(worker.pdf_imports, "consume") as consume,
              patch.object(worker, "check_schema", side_effect=gate.SchemaError("missing document_kind"))):
            path = Path(root)
            (path / "models").mkdir()
            (path / "models/test").touch()
            (path / "env/bin").mkdir(parents=True)
            (path / "env/bin/python").symlink_to(sys.executable)
            with self.assertRaisesRegex(CommandError, "document_kind"):
                worker.consume_pdf(Event())
            ready.touch.assert_not_called()
            consume.assert_not_called()

    def test_driver_error_is_redacted(self):
        with (patch.object(gate.connection, "get_connection_params", return_value={"password": "private"}),
              patch.object(psycopg2, "connect", side_effect=psycopg2.OperationalError("private")) as connect,
              self.assertRaises(gate.SchemaError) as raised):
            gate.check_schema()
        self.assertEqual(connect.call_args.kwargs["password"], "private")
        self.assertNotIn("private", str(raised.exception))


@unittest.skipUnless(os.getenv("VOC_TICKET_TEST_ADMIN_DSN"), "Requires disposable PostgreSQL")
class SchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ["VOC_TICKET_TEST_ADMIN_DSN"]
        name = "schema_test_" + uuid4().hex
        admin = cls.enterClassContext(closing(psycopg2.connect(dsn)))
        admin.autocommit = True
        cursor = cls.enterClassContext(admin.cursor())
        cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        cls.addClassCleanup(cursor.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        url = make_dsn(dsn, dbname=name)
        cls.enterClassContext(use_database(url))
        cls.db = cls.enterClassContext(closing(psycopg2.connect(url)))
        with cls.db, cls.db.cursor() as c:
            c.execute("""
                CREATE TABLE company(company_id uuid PRIMARY KEY);
                CREATE TABLE staff_user(company_id uuid, staff_user_id uuid, PRIMARY KEY(company_id,staff_user_id));
            """)
            c.execute((Path(__file__).resolve().parents[2] / "collector/knowledge_schema.sql").read_text())

    def test_real_connection_is_read_only_and_approval_optional(self):
        def inspect(cursor):
            cursor.execute("SHOW transaction_read_only")
            self.assertEqual(cursor.fetchone(), ("on",))

        with patch.object(gate, "verify", side_effect=inspect):
            gate.check_schema()
        gate.check_schema()

    def test_renamed_original_requires_a_compatible_reader(self):
        with self.db.cursor() as cursor:
            try:
                cursor.execute("""
                    SELECT 1 FROM information_schema.columns WHERE table_schema='knowledge'
                    AND table_name='document_version' AND column_name='original_docx'
                """)
                if cursor.fetchone():
                    cursor.execute("ALTER TABLE knowledge.document_version RENAME original_docx TO original_file")
                with patch.object(gate, "find_spec", return_value=None), self.assertRaisesRegex(
                    gate.SchemaError, "compatible reader"
                ):
                    gate.verify(cursor)
                with patch.object(gate, "find_spec", return_value=object()):
                    gate.verify(cursor)
            finally:
                self.db.rollback()

    def test_migration_drift(self):
        for statement, expected in (
            ("ALTER TABLE knowledge.document DROP COLUMN document_kind", "document.document_kind"),
            ("ALTER TABLE knowledge.pdf_import_job DROP COLUMN document_kind", "pdf_import_job.document_kind"),
            ("ALTER TABLE knowledge.document ALTER document_kind SET DEFAULT 'customer'", "default"),
            ("ALTER TABLE knowledge.document ALTER document_kind DROP NOT NULL", "nullability"),
            ("ALTER TABLE knowledge.document DROP CONSTRAINT document_document_kind_check", "CHECK"),
            ("ALTER TABLE knowledge.document DROP CONSTRAINT document_company_kind_category_title_key", "scoped UNIQUE"),
            ("ALTER TABLE knowledge.document ADD UNIQUE(company_id,category,title)", "legacy"),
            ("ALTER TABLE knowledge.document_version DROP COLUMN source_format", "source_format"),
        ):
            with self.subTest(statement=statement), self.db.cursor() as cursor:
                try:
                    cursor.execute(statement)
                    with self.assertRaisesRegex(gate.SchemaError, expected):
                        gate.verify(cursor)
                finally:
                    self.db.rollback()
