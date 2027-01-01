"""Run only against a disposable PostgreSQL cluster with FORM_TEST_DSN and CREATEDB."""
import asyncio
import json
import os
import socket
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from typing import Any
from uuid import uuid4

import discord
import psycopg
import uvicorn
from mcp import Client
from mcp.server import MCPServer
from mcp.server.subscriptions import InMemorySubscriptionBus
from psycopg.conninfo import make_conninfo

from .discord_forms import DiscordForms
from .mcp_discord_forms import (GUILD, PARENT, ROOT_TOOL, TEAM, _collect, create_form_server,
                                readonly, roots, validate_root)
from .mcp_client import connect
from .mcp_runtime import LimitedTools, session
from .mcp_source import read_sources, sync_source
from .silver import current_kind
from .test_mcp import fixture
from .spool import CaptureStore

HERE = Path(__file__).parent


@unittest.skipUnless(os.getenv("FORM_TEST_DSN"), "requires isolated PostgreSQL")
class FormMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        name = "form_test_" + uuid4().hex
        admin = psycopg.connect(os.environ["FORM_TEST_DSN"], autocommit=True)
        self.addCleanup(admin.close)
        admin.execute("CREATE DATABASE " + name)
        self.addCleanup(admin.execute, "DROP DATABASE " + name + " WITH (FORCE)")
        self.store = CaptureStore(HERE, make_conninfo(os.environ["FORM_TEST_DSN"], dbname=name))
        with self.store.connect() as db:
            db.execute("CREATE SCHEMA voc")
            db.execute((HERE / "capture_schema.sql").read_text())
        self.source, = read_sources(HERE / "mcp-discord-forms.example.json")
        self.forms = DiscordForms(Mock(), self.store, int(PARENT), command_name="문의하기", via_mcp=True)
        self.forms.guild_id = GUILD
        self.forms.client.user.id = 9
        self.forms.parent = Mock()
        self.forms.parent.guild.id = int(GUILD)
        self.forms.parent.name = "문의"
        self.forms.bus = InMemorySubscriptionBus()
        self.rows = {}

        async def history(room, limit, after):
            return [m for m in self.rows[room] if int(m["id"]) > after][:limit]

        self.http = self.forms.client.http
        self.http.logs_from = AsyncMock(side_effect=history)

    def server(self):
        return create_form_server(self.forms, self.forms.bus)

    def message(self, room, offset):
        return dict(id=str(room*1000+offset), channel_id=str(room), guild_id=GUILD,
                    author={"id": "2002"} if offset else {"bot": True, "id": "9"},
                    content="fixture body", type=0)

    async def submit(self, room):
        self.rows[room] = []
        raw = self.message(room, 0)
        thread = Mock(id=room, send=AsyncMock(return_value=Mock(id=int(raw["id"]))), add_user=AsyncMock())
        self.forms.parent.create_thread = AsyncMock(return_value=thread)
        self.http.get_message = AsyncMock(return_value=raw)
        user = Mock(id=2002, display_name="고객")
        interaction = Mock(guild_id=int(GUILD), channel_id=int(PARENT), user=user,
                           response=AsyncMock(), followup=AsyncMock())
        await self.forms.submit(interaction, "제목", raw["content"])
        thread.add_user.assert_awaited_once_with(user)
        self.assertEqual(self.forms.parent.create_thread.await_args.kwargs["type"], discord.ChannelType.private_thread)

    def events(self):
        with self.store.connect() as db:
            return {ident: json.loads(data) for ident, data in db.execute(
                "SELECT source_message_id,envelope FROM voc.capture_outbox")}

    async def test_loopback_transport(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        app = self.server().streamable_http_app(stateless_http=True, json_response=False)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        task = asyncio.create_task(server.serve())
        try:
            await self.submit(10)
            self.rows[10].append(self.message(10, 1))
            async with asyncio.timeout(5):
                while True:
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                        break
                    except ConnectionRefusedError:
                        await asyncio.sleep(.05)
            async with connect(f"http://127.0.0.1:{port}/mcp") as client:
                with patch.object(client, "call_tool", wraps=client.call_tool) as calls:
                    self.assertEqual(await sync_source(self.source, self.store, client), 2)
                    self.assertEqual([c.args[0] for c in calls.await_args_list], [ROOT_TOOL, self.source.tool])
            self.assertEqual(set(self.events()), {"10000", "10001"})
        finally:
            server.should_exit = True
            await task

    async def test_audit_yields_after_one_page_and_preserves_live_position(self):
        from .mcp_discord_forms import audit_thread
        from .spool import Scope
        await self.submit(10)
        self.rows[10] = [self.message(10, i) for i in range(1, 102)]
        async with Client(self.server()) as client:
            await sync_source(self.source, self.store, client)
            with self.store.connect() as db:
                db.execute("DELETE FROM voc.capture_outbox WHERE source_message_id IN ('10049','10101')")
            scope = Scope(TEAM[0], "discord", GUILD, "10")
            history = await readonly(client, self.source.tool)
            binding = self.forms.threads["10"]
            self.assertEqual(await audit_thread(self.source, self.store, client, history, "10", binding), 1)
            self.assertEqual(self.store.audit_progress(scope, "history"), {"next": 10100, "end": 10101})
            self.rows[10].append(self.message(10, 102))
            self.assertEqual(await sync_source(self.source, self.store, client), 1)
            self.assertEqual(await audit_thread(self.source, self.store, client, history, "10", binding), 1)
            self.assertEqual(self.store.audit_progress(scope, "history"), {})
            self.assertEqual(self.store.checkpoint(scope).position, "10102")
            self.assertEqual(len(self.events()), 103)

    async def test_offline_restart(self):
        for room in range(10, 20):
            await self.submit(room)
        self.rows[10] = [self.message(10, i) for i in range(1, 102)]
        await self.forms.capture(self.rows[10][-1], self.rows[10][-1])
        self.assertEqual(self.events(), {})
        self.assertEqual(len(self.store.pending_forms(*TEAM, 20)), 10)
        async with Client(self.server()) as client:
            with patch.object(client, "call_tool", wraps=client.call_tool) as calls:
                self.assertEqual(await sync_source(self.source, self.store, client), 111)
                names = [c.args[0] for c in calls.await_args_list]
                self.assertEqual(names.count(ROOT_TOOL), 2)
                self.assertEqual(names.count(self.source.tool), 11)
        self.assertEqual(len(self.events()), 111)
        root = self.events()["10000"]
        self.assertEqual(root["raw"], self.message(10, 0))
        self.assertEqual(root["context"]["form_title"], "제목")
        record = {"source_message_id": "10000"}
        self.assertEqual(current_kind(dict(root, verified_message_kind="customer_inquiry"), record), "customer_inquiry")
        self.assertEqual(record["sender_ref"], "2002")
        self.assertEqual(self.events()["10101"]["context"]["form_root"], "10000")
        self.assertFalse(self.store.pending_forms(*TEAM, 10))
        self.http.logs_from.reset_mock()
        async with Client(self.server()) as client:
            self.assertEqual(await sync_source(self.source, self.store, client), 0)
        self.assertIn(((10, 100), {"after": 10101}), self.http.logs_from.await_args_list)

    async def test_rollback_and_delete(self):
        await self.submit(10)
        await self.submit(11)
        first, second = self.store.pending_forms(*TEAM, 10)
        with self.assertRaises(ValueError):
            validate_root(dict(first, raw=self.message(10, 1)), "9")
        async with Client(self.server()) as client:
            tool = await readonly(client, ROOT_TOOL)
            with patch.object(self.store, "_insert", side_effect=[True, RuntimeError()]):
                with self.assertRaises(RuntimeError):
                    await roots(self.store, client, tool)
            self.assertEqual(self.store.pending_forms(*TEAM, 10), [first, second])
            with self.assertRaises(ValueError):
                self.store.commit_forms([first, dict(second, context=dict(second["context"], form_title="변조"))])
            self.assertEqual(self.events(), {})
            await self.forms.capture_deletion(dict(guild_id=GUILD, target_id="10", user_id="2002",
                                                   action_type=discord.AuditLogAction.thread_delete.value))
            self.assertEqual(self.store.commit_forms([first]), 0)
            self.assertEqual(await sync_source(self.source, self.store, client), 1)
            self.assertEqual(set(self.events()), {"thread-delete-10", "11000"})
            self.assertEqual(len(self.store.discord_form_threads(*TEAM)), 1)

    async def test_switch_existing_and_rollback(self):
        self.forms.via_mcp = False
        await self.submit(10)
        self.assertEqual(set(self.events()), {"10000"})
        self.forms.via_mcp = True
        await self.submit(11)
        self.assertEqual(set(self.events()), {"10000"})
        self.rows[10].append(self.message(10, 1))
        async with Client(self.server()) as client:
            self.assertEqual(await sync_source(self.source, self.store, client), 2)
        self.forms.via_mcp = False
        msg = self.message(11, 1)
        await self.forms.capture(msg, msg)
        self.assertEqual(set(self.events()), {"10000", "10001", "11000", "11001"})

    async def test_late_commit_and_missing_signal(self):
        await self.submit(10)
        await self.submit(11)
        # Hide the lower key in an uncommitted transaction while the higher one is consumed.
        with self.store.connect() as db:
            pending = db.execute("DELETE FROM voc.discord_form_intake WHERE thread_id='10' RETURNING *").fetchone()
        async with Client(self.server()) as client:
            tool = await readonly(client, ROOT_TOOL)
            with self.store.connect() as db:
                db.execute("""INSERT INTO voc.discord_form_intake
                              (company_id,guild_id,parent_id,thread_id,root_message_id,requester_id,category_id,pending_root)
                              VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (*pending[:7], json.dumps(pending[7])))
                self.assertEqual(await roots(self.store, client, tool), (1, False))
                self.assertEqual(set(self.events()), {"11000"})
            self.assertEqual(await roots(self.store, client, tool), (1, False))
            self.rows[10].append(self.message(10, 1))  # no Gateway event at all
            self.assertEqual(await sync_source(self.source, self.store, client), 1)
            self.assertEqual(set(self.events()), {"10000", "11000", "10001"})

    async def test_reconciliation_recovers_unsignalled_new_room_and_reply_once(self):
        from .mcp_discord_forms import run_forms

        # No subscription bus is connected to this worker. Use a short first
        # deadline, then leave the worker idle until duplicate signals arrive.
        wake = asyncio.Event()
        scanned = asyncio.Event()
        complete = asyncio.Event()
        loop = asyncio.get_running_loop()
        threads = self.store.discord_form_threads

        def tracked_threads(*args, **kwargs):
            rows = threads(*args, **kwargs)
            if not kwargs.get("changed"):
                loop.call_soon_threadsafe(scanned.set)
            return rows

        def deadline(scope, period, *, completed=False):
            if completed:
                complete.set()
                return loop.time() + period
            return loop.time() + 3

        async with Client(self.server()) as client:
            reader = LimitedTools(client, asyncio.Semaphore(8))
            reader.audit_due = deadline
            with (patch.object(self.store, "_insert", wraps=self.store._insert) as inserts,
                  patch.object(self.store, "discord_form_threads", side_effect=tracked_threads)):
                task = asyncio.create_task(run_forms(
                    self.source, self.store, reader, wake, {self.source.scope}, 60, 1800, None))
                try:
                    async with asyncio.timeout(15):
                        await scanned.wait()
                        await self.submit(10)
                        self.rows[10].append(self.message(10, 1))
                        self.assertEqual(self.events(), {})
                        await complete.wait()
                        self.assertEqual(set(self.events()), {"10000", "10001"})
                        before = reader.calls
                        wake.set()
                        wake.set()
                        while reader.calls == before:
                            await asyncio.sleep(.05)
                        self.assertEqual(inserts.call_count, 2)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_failed_second_page_retries_without_a_reply_signal(self):
        from .mcp_discord_forms import run_forms
        from .spool import Scope

        await self.submit(10)
        self.rows[10] = [self.message(10, i) for i in range(1, 102)]
        scope = Scope(TEAM[0], "discord", GUILD, "10")
        insert = self.store._insert
        failed = False

        def fail_once(db, event):
            nonlocal failed
            if not failed and event["source_message_id"] == "10101":
                failed = True
                raise RuntimeError("rollback second page")
            return insert(db, event)

        async with Client(self.server()) as client:
            with patch.object(self.store, "_insert", side_effect=fail_once):
                task = asyncio.create_task(run_forms(
                    self.source, self.store, LimitedTools(client, asyncio.Semaphore(8)),
                    asyncio.Event(), {self.source.scope}, 60, 1800, None))
                try:
                    async with asyncio.timeout(20):
                        while self.store.discord_retry_delay(*TEAM) is None:
                            await asyncio.sleep(.1)
                        self.assertEqual(self.store.checkpoint(scope).position, "10100")
                        self.assertNotIn("10101", self.events())
                        while self.store.discord_retry_delay(*TEAM) is not None:
                            await asyncio.sleep(.2)
                    self.assertEqual(self.store.checkpoint(scope).position, "10101")
                    self.assertEqual(len(self.events()), 102)
                    self.assertEqual([c.kwargs["after"] for c in self.http.logs_from.await_args_list],
                                     [10000, 10100, 10100])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_subscription_cost(self):
        for room in range(10, 30):
            await self.submit(room)
        original = self.http.logs_from.side_effect
        blocked = asyncio.Event()

        async def history(room, limit, after):
            if room == 10:
                await blocked.wait()
            if room == 11:
                raise discord.HTTPException(Mock(status=429, reason="limited"), "limited")
            return await original(room, limit, after)

        async def until(predicate):
            async with asyncio.timeout(9):
                while not predicate():
                    await asyncio.sleep(.03)

        website = MCPServer("Local website")

        @website.tool(structured_output=True)
        def get_cursor(channel: str) -> dict[str, Any]:
            return dict(channel=channel, latest_cursor="website:1")

        @website.tool(structured_output=True)
        def collect_voc(channel: str) -> dict[str, Any]:
            return dict(items=[dict(channel=channel, source_id="1", body="demo",
                                    collected_at="2026-01-01T00:00:00Z")],
                        next_cursor="website:1", has_more=False)

        slots = asyncio.Semaphore(8)
        async with Client(self.server()) as client:
            signals = {self.source.scope: asyncio.Event()}
            task = asyncio.create_task(session([self.source], self.store, client, None, signals, {}, slots))
            try:
                await until(lambda: self.http.logs_from.await_count == 20 and len(self.events()) == 20)
                # Measure the old serial loop on the same local transport and idle threads.
                tool = await readonly(client, self.source.tool)
                start = time.monotonic()
                for room, *binding in self.store.discord_form_threads(*TEAM):
                    await _collect(self.store, client, tool, room, binding, False)
                baseline = time.monotonic()-start
                self.http.logs_from.reset_mock()
                self.http.logs_from.side_effect = history
                start = time.monotonic()
                for room in (10, 11, 29):
                    msg = self.message(room, 1)
                    self.rows[room].append(msg)
                    await self.forms.capture(msg, msg)
                for _ in range(8):
                    await self.forms.signal()
                await until(lambda: self.http.logs_from.await_count >= 1)
                async with Client(website) as other:
                    web_start = time.monotonic()
                    self.assertEqual(await sync_source(fixture("website", "CUSTOMER_MCP"),
                                                       self.store, LimitedTools(other, slots)), 1)
                    web_time = time.monotonic()-web_start
                await until(lambda: "29001" in self.events())
                elapsed = time.monotonic()-start
                self.assertFalse(blocked.is_set())
                self.assertEqual(self.http.logs_from.await_count, 3)
                print(f"serial idle 20 calls {baseline:.3f}s, 3 changed calls {elapsed:.3f}s, website {web_time:.3f}s")
                blocked.set()
                await until(lambda: "10001" in self.events())
                await self.submit(30)
                await until(lambda: "30000" in self.events())
                self.assertNotIn("11001", self.events())
                with self.store.connect() as db:
                    self.assertTrue(db.execute("""SELECT retry_after > now() AND reply_target=11001
                                                   FROM voc.discord_form_intake WHERE thread_id='11'""").fetchone()[0])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_native_mailbox_excludes_legacy_checkpoint_even_while_paused(self):
        from .spool import Checkpoint, Scope
        scope = Scope("demo", "gmail", "mail", "VOC")
        before = self.store.initialize(scope, Checkpoint("1"))
        with self.store.connect() as db:
            db.execute("""INSERT INTO voc.mcp_stream
                (source_company_id,source_connection_id,stream,provider,route_type,route_connection,route_channel)
                VALUES ('demo','shared','inbox','gmail','gmail','mail','')""")
        for enabled in (False, True):
            with self.store.connect() as db:
                db.execute("UPDATE voc.mcp_stream SET enabled=%s", (enabled,))
            self.assertFalse(self.store.save_page(scope, before, advance=Checkpoint("2")))
            self.assertEqual(self.store.checkpoint(scope), before)

    async def test_paused_native_form_does_not_create_a_thread(self):
        from .mcp_control import register
        with self.store.connect() as db:
            register(db, [self.source])
            db.execute("UPDATE voc.mcp_stream SET enabled=false")
        interaction = Mock(guild_id=int(GUILD), channel_id=int(PARENT), user=Mock(id=2002),
                           response=AsyncMock(), followup=AsyncMock())
        self.forms.parent.create_thread = AsyncMock()
        await self.forms.submit(interaction, "제목", "문의")
        self.forms.parent.create_thread.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        self.assertFalse(self.events())
