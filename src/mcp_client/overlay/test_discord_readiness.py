"""Exercise the actual Discord worker and health hooks after collector.patch."""
import asyncio
import os
import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

from . import mcp_health as health
from . import mcp_runtime as runtime
from .test_discord_schedule import ScheduleFixture


class DiscordReadiness(ScheduleFixture):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, MCP_CHANNEL="discord",
                                     MCP_HEARTBEAT_SECONDS="10", MCP_HEARTBEAT_TIMEOUT="8"))
        self.enterContext(patch.object(health, "READY", Mock()))
        self.enterContext(patch.dict(health.forms, clear=True))
        await super().asyncSetUp()
        self.transport = Mock(list_tools=AsyncMock())
        self.beats = asyncio.create_task(runtime.heartbeat([self.source], self.transport, None, self.active))
        self.addAsyncCleanup(runtime.cancel, self.beats)
        await self.advance(0)

    def ready(self):
        return health.form_ready(self.source, 60)

    async def test_empty_intake_idle_reconciliation_and_notifications(self):
        self.assertTrue(self.ready())
        for _ in range(179):
            await self.advance(10)
            self.assertTrue(self.ready())
        self.assertEqual(self.transport.list_tools.await_count, 179)
        self.assertEqual(self.counts(), (1, 1))
        await self.advance(9)
        self.assertTrue(self.ready())
        await self.advance(1)
        self.assertEqual(self.counts(), (2, 2))
        self.assertEqual(self.audit.await_count, 1)
        self.assertTrue(self.ready())
        self.store.finish_thread.side_effect = lambda key, *_: self.targets.discard(key[-1])
        self.targets.add("10")
        self.roots.return_value = (1, False)
        self.wake.set()
        self.wake.set()
        await self.advance(0)
        self.assertEqual(self.counts(), (3, 3))
        self.assertTrue(self.ready())

    async def test_fallback_and_recovery(self):
        self.active.clear()
        self.wake.set()
        await self.advance(0)
        for _ in range(3):
            await self.advance(60)
            self.assertTrue(self.ready())
        self.active.add(self.source.scope)
        self.wake.set()
        await self.advance(1)
        self.assertEqual(self.counts(), (6, 6))
        for _ in range(7):
            await self.advance(10)
        self.assertEqual(self.counts(), (6, 6))
        self.assertTrue(self.ready())

    async def test_failed_save_not_masked_by_ping_or_another_intake(self):
        self.targets.add("10")
        self.collect.side_effect = RuntimeError("save failed")
        self.wake.set()
        await self.advance(0)
        self.assertFalse(self.ready())
        self.targets.clear()
        self.wake.set()
        await self.advance(10)
        self.assertFalse(self.ready())
        self.collect.side_effect = None
        self.targets.add("10")
        self.store.finish_thread.side_effect = lambda key, *_: self.targets.discard(key[-1])
        self.wake.set()
        await self.advance(0)
        self.assertTrue(self.ready())

    async def test_worker_exit_and_new_session_require_fresh_sync(self):
        from .mcp_discord_forms import run_forms

        self.assertTrue(self.ready())
        self.roots.side_effect = ConnectionError("offline")
        self.wake.set()
        with self.assertRaises(ExceptionGroup) as caught:
            await self.task
        self.assertIsInstance(caught.exception.exceptions[0], ConnectionError)
        self.assertFalse(self.ready())
        health.READY.unlink.assert_called()
        resumed = asyncio.Event()

        async def slow_sync(*args):
            await resumed.wait()
            return 0, False

        self.roots.side_effect = slow_sync
        self.task = asyncio.create_task(run_forms(
            self.source, self.store, self.client, self.wake, self.active, 60, 1800, None))
        await self.advance(0)
        await self.advance(10)
        self.assertFalse(self.ready())
        resumed.set()
        await self.advance(0)
        self.assertFalse(self.ready())
        await self.advance(1)
        self.assertTrue(self.ready())
        health.record(self.source, False)
        await self.advance(10)
        self.assertFalse(self.ready())

    async def test_heartbeat_timeout_and_expiry(self):
        async def stuck():
            await asyncio.Event().wait()

        self.transport.list_tools.side_effect = stuck
        await self.advance(10)
        await self.advance(9)
        with self.assertRaises(TimeoutError):
            await self.beats
        await self.advance(5)
        self.assertFalse(self.ready())


class DiscordDatabaseReadiness(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_database_rejected(self):
        db = Mock()
        db.transaction.return_value = nullcontext()
        db.execute.return_value.fetchone.return_value = ("on",)
        with (patch.dict(os.environ, MCP_CHANNEL="discord"),
              patch.object(health, "connect_db", return_value=nullcontext(db)),
              patch.object(health, "preflight")):
            with self.assertRaises(PermissionError):
                health.check({}, [])

    @unittest.skipUnless(os.getenv("FORM_TEST_DSN"), "requires disposable PostgreSQL")
    async def test_idle_then_root_and_reply_with_rollback(self):
        from mcp import Client
        from .test_mcp_forms import FormMCP
        from .mcp_discord_forms import run_forms, TEAM
        from .spool import Scope

        fixture = FormMCP()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = fixture.source
        store = fixture.store
        scope = Scope(TEAM[0], "discord", TEAM[1], "10")
        wake = runtime.DiscordFormSignal()
        loop = asyncio.get_running_loop()
        original = loop.time
        offset = 0
        self.enterContext(patch.object(loop, "time", lambda: original() + offset))
        self.enterContext(patch.object(loop, "slow_callback_duration", float("inf")))
        self.enterContext(patch.dict(os.environ, MCP_CHANNEL="discord"))
        self.enterContext(patch.object(health, "READY", Mock()))

        async def until(predicate):
            async with asyncio.timeout(15):
                while not predicate():
                    if task.done():
                        await task
                    await asyncio.sleep(.05)

        async with Client(fixture.server()) as client:
            reader = runtime.LimitedTools(client, runtime.ToolSlots(8))
            task = asyncio.create_task(run_forms(
                source, store, reader, wake, {source.scope}, 60, 1800, None))
            try:
                await until(lambda: health.form_ready(source, 60))
                calls = reader.calls
                for _ in range(18):
                    offset += 10
                    health.form_heartbeat(source)
                    await asyncio.sleep(0)
                    self.assertTrue(health.form_ready(source, 60))
                self.assertEqual(reader.calls, calls)
                await fixture.submit(10)
                wake.set()
                await until(lambda: "10000" in fixture.events())
                self.assertTrue(health.form_ready(source, 60))
                reply = fixture.message(10, 1)
                fixture.rows[10].append(reply)
                await fixture.forms.capture(reply, reply)
                with patch.object(store, "_insert", side_effect=RuntimeError("rollback")):
                    wake.set()
                    await until(lambda: store.discord_retry_delay(*TEAM) is not None)
                health.form_heartbeat(source)
                self.assertFalse(health.form_ready(source, 60))
                self.assertEqual(store.checkpoint(scope).position, "10000")
                self.assertEqual(set(fixture.events()), {"10000"})
                await until(lambda: health.form_ready(source, 60))
                self.assertEqual(store.checkpoint(scope).position, "10001")
                self.assertEqual(set(fixture.events()), {"10000", "10001"})
            finally:
                await runtime.cancel(task)
