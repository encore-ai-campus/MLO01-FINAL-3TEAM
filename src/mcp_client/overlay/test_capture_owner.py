"""Offline tests. The DB case uses only a fresh database in FORM_TEST_DSN."""
import asyncio
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from .capture_owner import CaptureStopped, Lease, bindings, legacy_key, preflight
from .events import event_id
from .k3s_lab.history import check_preserved, snapshot
from .mcp_notion import sync_notion
from .mcp_source import configured_source
from .spool import CaptureStore, Checkpoint, Scope

HERE = Path(__file__).parent


class HistoryTests(unittest.TestCase):
    def test_replay_and_new_event_preserve_existing_history(self):
        db = Mock()
        rows = []
        for channel in ("discord", "gmail", "mcp"):
            key = ("encore", channel, "fixture", "100")
            rows.append([event_id(*key), *key, True, {"body": "test"}, "sender", "thread",
                         uuid4(), uuid4(), uuid4()])
        db.execute.return_value.fetchall.return_value = rows
        before = snapshot(db)
        check_preserved(before, snapshot(db))
        check_preserved(before, {**before, "new": "another event"})
        with self.assertRaisesRegex(AssertionError, "missing=1"):
            check_preserved(before, dict(list(before.items())[1:]))
        for index in (6, 7, 8, 9, 10, 11):
            with self.subTest(field=index), self.assertRaisesRegex(AssertionError, "changed=1"):
                db.execute.return_value.fetchall.return_value = [
                    rows[0][:index] + ["changed"] + rows[0][index+1:], *rows[1:]]
                check_preserved(before, snapshot(db))
        for invalid in ([], rows + rows[:1], [rows[0][:-1] + [None]]):
            db.execute.return_value.fetchall.return_value = invalid
            with self.assertRaises(AssertionError):
                snapshot(db)


class ApprovalTests(unittest.TestCase):
    @patch.dict(os.environ, MCP_CHANNEL="notion")
    def test_policy(self):
        row, = json.loads((HERE/"mcp-notion.example.json").read_text())
        row["arguments"]["data"]["view_url"] = "https://www.notion.so/"+"a"*32+"?v="+"b"*32
        s = configured_source(row)
        entry = dict(version="v1", enabled=True, history="baseline", generation=1)
        policy = {f"{s.company}/{s.connection}/{s.stream}": entry}
        first = bindings([s], policy)[s.scope]
        with self.assertRaisesRegex(ValueError, "credential"):
            bindings([configured_source(dict(row, oauth_file="/oauth/gmail/token.json"))], policy)
        entry["version"] = "v2"
        self.assertNotEqual(first.approved, bindings([s], policy)[s.scope].approved)
        entry["history"] = "pending"
        with self.assertRaises(ValueError):
            bindings([s], policy)
        entry.update(enabled=False, history="include")
        with self.assertRaises(ValueError):
            bindings([s], policy)


@unittest.skipUnless(os.getenv("FORM_TEST_DSN"), "requires disposable PostgreSQL")
class HandoffTests(unittest.TestCase):
    def setUp(self):
        name = "handoff_"+uuid4().hex
        admin = psycopg.connect(os.environ["FORM_TEST_DSN"], autocommit=True)
        self.addCleanup(admin.close)
        admin.execute("CREATE DATABASE "+name)
        self.addCleanup(admin.execute, "DROP DATABASE "+name+" WITH (FORCE)")
        self.dsn = make_conninfo(os.environ["FORM_TEST_DSN"], dbname=name)
        self.db = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE SCHEMA voc")
        for _ in range(2):
            for script in ("capture_schema.sql", "../infra/registry/capture_transfer.sql"):
                self.db.execute((HERE/script).read_text())
        self.key = legacy_key("gmail", "test@example.invalid")
        self.db.execute("INSERT INTO voc.capture_owner VALUES (%s,1,'legacy',NULL)", (self.key,))

    def test_transition(self):
        old = CaptureStore(HERE, self.dsn, lease=Lease(self.key, "legacy", 1))
        new = CaptureStore(HERE, self.dsn, lease=Lease(self.key, "mcp", 3, "a"*64))
        history = Scope("test", "gmail", "mail", "history")
        live = Scope("test", "mcp", "mail", "seconds")
        original = old.initialize(history, Checkpoint("500"))
        with self.assertRaises(psycopg.errors.RaiseException):
            self.db.execute("UPDATE voc.capture_owner SET writer='mcp',generation=2")
        stop = "UPDATE voc.capture_owner SET writer='stopped',generation=generation+1"
        with old.connect():
            self.db.execute("SET lock_timeout='100ms'")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                self.db.execute(stop)
        self.db.execute(stop)
        with self.assertRaises(CaptureStopped):
            old.initialize(history, original)
        self.db.execute("UPDATE voc.capture_owner SET writer='mcp',generation=3,approved_config=repeat('a',64)")
        with self.assertRaises(PermissionError):
            old.save_page(history, original, advance=Checkpoint("501"))
        state = new.initialize(live, Checkpoint("2000"))
        with self.assertRaises(PermissionError):
            CaptureStore(HERE, self.dsn, lease=Lease(self.key, "mcp", 3, "b"*64)).checkpoint(live)
        self.db.execute(stop)
        self.db.execute("UPDATE voc.capture_owner SET writer='legacy',generation=5")
        with self.assertRaises(PermissionError):
            new.save_page(live, state, advance=Checkpoint("2001"))
        with self.assertRaises(PermissionError):
            old.checkpoint(history)
        rollback = CaptureStore(HERE, self.dsn, lease=Lease(self.key, "legacy", 5))
        self.assertEqual(rollback.checkpoint(history), original)
        self.assertEqual(rollback.checkpoint(live), state)

    def test_missing_schema(self):
        self.db.execute("ALTER TABLE voc.capture_owner DISABLE TRIGGER capture_transfer")
        with self.assertRaisesRegex(PermissionError, "trigger"):
            preflight(self.db, "notion")
        self.db.execute("ALTER TABLE voc.capture_owner ENABLE TRIGGER capture_transfer")
        self.db.execute("DROP TABLE voc.collection_audit")
        with self.assertRaises(psycopg.errors.UndefinedTable):
            preflight(self.db, "notion")
        self.db.execute("ALTER TABLE voc.discord_form_intake DROP COLUMN pending_root")
        with self.assertRaisesRegex(ValueError, "#407"):
            preflight(self.db, "notion")

    def test_baseline(self):
        row, = json.loads((HERE/"mcp-notion.example.json").read_text())
        source = configured_source(row)
        store = CaptureStore(HERE, self.dsn, lease=Lease(self.key, "legacy", 1, baseline=True))
        rows = [{"url": "https://www.notion.so/"+"1"*32, "문의 제목": "title", "문의 내용": "before",
                 "문의자": "fixture", "생성 시각": "2026-01-01T00:00:00Z", "수정 시각": "2026-01-01T00:00:00Z"}]

        async def pages(*args):
            yield rows

        with patch("collector.mcp_notion.view_pages", pages):
            self.assertEqual(asyncio.run(sync_notion(source, store, None)).new, 0)
            rows[0]["문의 내용"] = "edit"
            self.assertEqual(asyncio.run(sync_notion(source, store, None)).content_changed, 1)
            rows.append(dict(rows[0], url="https://www.notion.so/"+"2"*32))
            self.assertEqual(asyncio.run(sync_notion(source, store, None)).new, 1)
            self.assertEqual(asyncio.run(sync_notion(source, store, None, reconcile=True)).new, 0)
            self.assertEqual(self.db.execute("SELECT count(*) FROM voc.capture_outbox").fetchone(), (1,))
