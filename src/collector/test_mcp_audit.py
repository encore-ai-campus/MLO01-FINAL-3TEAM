"""Offline reconciliation checks. Set FORM_TEST_DSN only on a disposable cluster."""
import asyncio
import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from . import mcp_runtime as runtime
from .mcp_audit import reconcile
from .mcp_client import MCPContractError
from .mcp_connector import connector_for
from .spool import CaptureStore, Checkpoint
from .test_mcp import fixture, GmailStore
from . import test_mcp


def record(n):
    return dict(channel="website", source_id=str(n), body="private-audit-test",
                collected_at="2026-01-01T00:00:00Z")


class Website:
    def __init__(self):
        self.lookups = []
        self.pages = []
        self.truncated = False

    async def list_tools(self, **kwargs):
        schema = {"properties": {"ids_only": {}, "source_ids": {}}}
        tool = SimpleNamespace(name="collect_voc", annotations=None, input_schema=schema)
        return SimpleNamespace(next_cursor=None, tools=[tool])

    async def call_tool(self, name, args):
        if "source_ids" in args:
            self.lookups.extend(args["source_ids"])
            rows = [record(k) for k in args["source_ids"]]
            if self.truncated:
                rows.pop()
            data = dict(items=rows, has_more=False)
        else:
            assert args["ids_only"]
            start = int(args["cursor"].split(":")[1])
            end = start + args["limit"]
            self.pages.append((start, end))
            data = dict(items=[dict(channel="website", source_id=str(i)) for i in range(start+1, end+1)],
                        next_cursor=f"website:{end}", has_more=True)
        return SimpleNamespace(is_error=False, structured_content=data)


class Scheduling(unittest.IsolatedAsyncioTestCase):
    async def test_gmail_poll_and_audit(self):
        case = test_mcp.TestGmailDirect()
        case.setUp()
        with patch.dict(os.environ, {}, clear=True), patch.object(runtime, "collect_live") as live, \
                patch.object(runtime, "audit_loop", side_effect=asyncio.CancelledError) as audit:
            await runtime.worker(case.source, None, None, asyncio.Event(), set(), runtime.ToolSlots(2))
            self.assertEqual(live.await_args.args[5:7], (600, 1800))
            self.assertEqual(audit.call_args.args[-1], 1800)
        with patch.dict(os.environ, {}, clear=True), patch.object(
                runtime.asyncio, "sleep", side_effect=asyncio.CancelledError) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await runtime.heartbeat([case.source], case.client, None, set())
            sleep.assert_awaited_once_with(600)

    def test_gmail_poll_precedence_and_redacted_error(self):
        case = test_mcp.TestGmailDirect()
        case.setUp()
        with patch.dict(os.environ, {"MCP_GMAIL_SECONDS": "720"}):
            self.assertEqual(runtime.poll_interval(case.source), 720)
            with patch.object(runtime, "seconds", side_effect=AssertionError):
                self.assertEqual(runtime.poll_interval(SimpleNamespace(poll_seconds=12)), 12)
        error = type("MCPError", (Exception,), {})("quota exceeded for private source")
        self.assertEqual(runtime.failure(error, 0), ("quota", 60))

    async def test_reconnect_does_not_reset_audit_and_live_wakes_during_repair(self):
        s = fixture("website", "CUSTOMER_MCP")
        slots = runtime.ToolSlots(2)
        due = runtime.LimitedTools(None, slots).audit_due(s.scope, 1800)
        self.assertEqual(runtime.LimitedTools(None, slots).audit_due(s.scope, 1800), due)
        slots.deadlines[s.scope] = 0
        blocked = asyncio.Event()
        wake = asyncio.Event()
        received = asyncio.Event()
        calls = []

        async def audit(*args):
            blocked.set()
            await asyncio.Event().wait()

        async def collect(*args):
            calls.append(True)
            if len(calls) > 1:
                received.set()
            return 0

        with patch.object(runtime, "reconcile", audit), patch.object(runtime, "sync_source", collect):
            task = asyncio.create_task(runtime.worker(s, None, None, wake, {s.scope}, slots))
            try:
                await asyncio.wait_for(blocked.wait(), 1)
                wake.set()
                await asyncio.wait_for(received.wait(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_gmail_window_and_rollback(self):
        case = test_mcp.TestGmailDirect()
        case.setUp()
        store = GmailStore()
        store.state = Checkpoint("1767225700")
        store.save_repair = lambda scope, events: len(events)
        state = {}
        store.audit_progress = lambda scope, lane: state.copy()
        store.save_audit = lambda scope, lane, progress, *args: state.update(progress)
        case.messages["thread"] = [case.mail("inside"), case.mail("outside", internalDate="1767225800000")]
        with patch("collector.mcp_audit.time.time", return_value=1767225800):
            self.assertEqual(await reconcile(case.source, store, case.client, "history"), 1)
        self.assertEqual(store.state, Checkpoint("1767225700"))
        self.assertEqual(state["before"], 1767225800-86400)
        query = next(args[1]["query"] for args, _ in case.client.call_tool.call_args_list
                     if args[0] == "search_threads")
        self.assertEqual(query, "before:1767225800 after:1767139399")
        saved = state.copy()
        case.client.call_tool.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await reconcile(case.source, store, case.client, "history")
        self.assertEqual(state, saved)
        self.assertEqual(store.state, Checkpoint("1767225700"))


    async def test_foreground_has_reserved_capacity(self):
        gate = asyncio.Event()
        started = asyncio.Event()

        async def call(name, args):
            if name == "audit":
                started.set()
                await gate.wait()
            return name

        live = runtime.LimitedTools(SimpleNamespace(call_tool=call), runtime.ToolSlots(2))
        tasks = [asyncio.create_task(live.auditor().call_tool("audit", {})) for _ in range(8)]
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.assertEqual(await asyncio.wait_for(live.call_tool("new", {}), 1), "new")
            self.assertEqual(live.calls, 1)
        finally:
            gate.set()
            await asyncio.gather(*tasks)


@unittest.skipUnless(os.getenv("FORM_TEST_DSN"), "requires disposable PostgreSQL")
class HistoricalCoverage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        name = "audit_test_" + uuid4().hex
        admin = psycopg.connect(os.environ["FORM_TEST_DSN"], autocommit=True)
        self.addCleanup(admin.close)
        admin.execute("CREATE DATABASE " + name)
        self.addCleanup(admin.execute, "DROP DATABASE " + name + " WITH (FORCE)")
        self.store = CaptureStore(Path("/tmp"), make_conninfo(os.environ["FORM_TEST_DSN"], dbname=name))
        with self.store.connect() as db:
            db.execute("CREATE SCHEMA voc")
            db.execute(Path(__file__).with_name("capture_schema.sql").read_text(encoding="utf-8"))
        self.s = fixture("website", "CUSTOMER_MCP")
        self.client = Website()
        self.scope = self.s.scope

    async def test_notion_contact_preserves_original_and_delivery(self):
        from .mcp_notion import sync_notion
        source = test_mcp.direct_example("notion")
        row = {"url": "https://www.notion.so/" + "a"*32, "문의자": "기존 고객", "문의 내용": "문의",
               "생성 시각": "2026-01-01T00:00:00Z", "수정 시각": "2026-01-01T00:00:00Z"}

        async def pages(*args):
            yield [row]

        with patch("collector.mcp_notion.view_pages", pages):
            initial = await sync_notion(source, self.store, None)
            event, = initial.events
            ident = event["event_id"]
            ticket = uuid4()
            # Simulate a published pre-upgrade event with a two-part checkpoint.
            old = json.loads(self.store.checkpoint(source.scope).position)
            old["a"*32] = old["a"*32][:2]
            with self.store.connect() as db:
                db.execute("UPDATE voc.collector_checkpoint SET position=%s", (json.dumps(old),))
                db.execute("DELETE FROM voc.notion_form_contact")
                db.execute("UPDATE voc.capture_outbox SET envelope=NULL,published_at=now()")
                db.execute("CREATE TABLE ticket(ticket_id uuid PRIMARY KEY, source_event_id uuid UNIQUE)")
                db.execute("INSERT INTO ticket VALUES (%s,%s)", (ticket, ident))
                db.execute("CREATE TABLE ticket_message(ticket_id uuid,delivery_recipient text,provider_thread_id text)")

            async def check(email, expected):
                row["이메일"] = email
                result = await sync_notion(source, self.store, None)
                self.assertEqual(result.new, 0)
                with self.store.connect() as db:
                    self.assertEqual(db.execute("""
                        SELECT t.ticket_id,c.submitted_email,o.envelope FROM voc.capture_outbox o
                        JOIN ticket t ON t.source_event_id=o.event_id::uuid
                        JOIN voc.notion_form_contact c ON c.event_id=t.source_event_id
                    """).fetchall(), [(ticket, expected, None)])
                    self.assertEqual(db.execute("SELECT count(*) FROM voc.capture_outbox").fetchone(), (1,))

            await check("first@example.com", "first@example.com")
            with self.store.connect() as db:
                db.execute("INSERT INTO ticket_message VALUES (%s,'first@example.com','thread-1')", (ticket,))
            state = self.store.checkpoint(source.scope)
            await check("second@example.com", "second@example.com")
            self.assertFalse(self.store.save_page(source.scope, state, notion_contacts=[
                (ident, row["수정 시각"], "stale@example.com")]))
            row["수정 시각"] = "2026-01-02T00:00:00Z"
            await check(None, None)
            await check("not-an-email", None)
            row["수정 시각"] = "2026-01-01T00:00:00Z"
            await check("first@example.com", None)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT * FROM ticket_message").fetchall(),
                                 [(ticket, "first@example.com", "thread-1")])

    async def test_notion_repair_races_live_and_retries_atomically(self):
        from .mcp_notion import sync_notion
        from .mcp_client import MCPContractError
        source = test_mcp.direct_example("notion")
        row = {"url": "https://www.notion.so/" + "b"*32, "문의자": "QA", "문의 내용": "offline",
               "생성 시각": "2026-01-01T00:00:00Z", "수정 시각": "2026-01-01T00:00:00Z",
               "이메일": "old@example.test"}
        started, resume = asyncio.Event(), asyncio.Event()

        async def pages(source, client):
            if client == "slow":
                started.set()
                await resume.wait()
            yield [dict(row, 이메일=client) if client != "slow" else row]

        def stored():
            with self.store.connect() as db:
                return db.execute("SELECT submitted_email FROM voc.notion_form_contact").fetchall()

        async def collect(value, repair=False):
            return await sync_notion(source, self.store, value, reconcile=repair)

        with patch("collector.mcp_notion.view_pages", pages):
            await collect(row["이메일"])
            slow = asyncio.create_task(collect("slow", True))
            await asyncio.wait_for(started.wait(), 5)
            await collect("new@example.test")
            resume.set()
            with self.assertRaisesRegex(MCPContractError, "Concurrent"):
                await slow
            self.assertEqual(stored(), [("new@example.test",)])
            with self.store.connect() as db:
                db.execute("DELETE FROM voc.notion_form_contact")
            self.assertEqual((await collect("new@example.test", True)).new, 0)
            self.assertEqual(stored(), [("new@example.test",)])
            before = self.store.checkpoint(source.scope)
            save = self.store._save_notion_contacts

            def fail_after_write(*args):
                save(*args)
                raise RuntimeError("injected failure")

            with patch.object(self.store, "_save_notion_contacts", fail_after_write):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    await collect(None)
            self.assertEqual(self.store.checkpoint(source.scope), before)
            self.assertEqual(stored(), [("new@example.test",)])
            await collect(None)
            self.assertEqual(stored(), [(None,)])
            with self.store.connect() as db:
                db.execute("UPDATE voc.notion_form_contact SET edited_at='2030-01-01',submitted_email='future@example.test'")
            await collect(None, True)
            self.assertEqual(stored(), [("future@example.test",)])

    def seed(self, end, holes):
        state = self.store.initialize(self.scope, Checkpoint(f"website:{end}"))
        c = connector_for(self.s)
        self.store.save_page(self.scope, state, [c.event(record(i)) for i in range(1, end+1) if i not in holes])

    async def test_old_hole_and_restart_frozen_boundary(self):
        self.seed(1150, {1, 49, 51, 1100})
        self.assertEqual(await reconcile(self.s, self.store, self.client), 1)
        self.assertEqual(await reconcile(self.s, self.store, self.client, "history"), 3)
        self.assertEqual(self.store.audit_progress(self.scope, "history"), {"next": 1000, "end": 1150})
        other = CaptureStore(self.store.root, self.store.dsn)
        other.save_page(self.scope, Checkpoint("website:1150"), advance=Checkpoint("website:1200"))
        self.assertEqual(await reconcile(self.s, other, self.client, "history"), 0)
        self.assertEqual(self.client.pages[-1], (1100, 1150))
        self.assertEqual(other.audit_progress(self.scope, "history"), {})
        self.assertEqual(await reconcile(self.s, other, self.client, "history"), 0)
        self.assertEqual(self.client.pages[-10], (0, 100))
        self.assertEqual(other.checkpoint(self.scope), Checkpoint("website:1200"))
        self.assertCountEqual(self.client.lookups, ["1", "49", "51", "1100"])
        with other.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM voc.capture_outbox").fetchone()[0], 1150)

    async def test_live_commit_during_history_and_rollback(self):
        self.seed(150, {49})
        live = Checkpoint("website:150")
        newer = Checkpoint("website:151")
        started, resume = asyncio.Event(), asyncio.Event()
        call = self.client.call_tool

        async def slow(name, args):
            if "source_ids" in args:
                started.set()
                await resume.wait()
            return await call(name, args)

        self.client.call_tool = slow
        task = asyncio.create_task(reconcile(self.s, self.store, self.client, "history"))
        await asyncio.wait_for(started.wait(), 3)
        event = connector_for(self.s).event(record(151))
        self.assertTrue(self.store.save_page(self.scope, live, [event], advance=newer))
        resume.set()
        self.assertEqual(await asyncio.wait_for(task, 3), 1)
        self.assertEqual(self.store.checkpoint(self.scope), newer)
        event = connector_for(self.s).event(record(152))
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.store.save_repair(self.scope, [event, dict(event, event_id="collision")])
        self.assertFalse(self.store.contains(event["event_id"]))
        self.assertEqual(self.store.checkpoint(self.scope), newer)

    async def test_missing_range_retry_and_unknown(self):
        self.seed(150, {49, 51})
        self.client.truncated = True
        with self.assertRaises(MCPContractError):
            await reconcile(self.s, self.store, self.client)
        self.assertEqual(self.store.audit_progress(self.scope, "recent")["next"], 50)
        self.client.truncated = False
        self.assertEqual(await reconcile(self.s, self.store, self.client), 1)
        self.assertEqual(await reconcile(self.s, self.store, self.client, "history"), 1)
        self.assertEqual(await reconcile(self.s, self.store, self.client, "history"), 0)
        opaque = fixture("gmail", "DIRECT")
        self.store.initialize(opaque.scope, Checkpoint("opaque-secret"))
        logs = StringIO()
        with redirect_stdout(logs):
            self.assertIsNone(await reconcile(opaque, self.store, self.client))
        self.assertNotIn("opaque-secret", logs.getvalue())
        with self.store.connect() as db:
            issues = dict(db.execute("SELECT reason,reference FROM voc.capture_issue").fetchall())
            self.assertEqual(issues["historical_range_unavailable"], "unknown..unknown")
            self.assertEqual(issues["audit_history_unavailable"], "recent:offset:50..150")
            self.assertEqual(db.execute("SELECT count(*) FROM voc.capture_outbox").fetchone()[0], 150)
