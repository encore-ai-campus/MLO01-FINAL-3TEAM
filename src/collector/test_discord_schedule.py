"""Discord-only scheduling with simulated loop time and no provider access."""
import asyncio
from contextlib import asynccontextmanager
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from . import mcp_discord_forms as forms
from . import mcp_runtime as runtime
from .mcp_source import read_sources


class ScheduleFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.source, = read_sources(Path(__file__).with_name("mcp-discord-forms.example.json"))
        self.active = {self.source.scope}
        self.wake = runtime.DiscordFormSignal()
        self.store = Mock()
        self.store.discord_retry_delay.return_value = None
        self.store.finish_thread.return_value = False
        self.rows = [("10", "10000", "2002", None)]
        self.targets = set()

        def threads(*team, changed=False, **kwargs):
            return [row for row in self.rows if not changed or row[0] in self.targets]

        self.store.discord_form_threads.side_effect = threads
        self.client = runtime.LimitedTools(Mock(), runtime.ToolSlots(8))
        self.enterContext(patch.object(runtime, "log"))
        self.enterContext(patch.object(forms, "readonly", AsyncMock()))
        self.roots = self.enterContext(patch.object(forms, "roots", return_value=(0, False)))
        self.collect = self.enterContext(patch.object(forms, "_collect", return_value=(0, 10000)))
        self.audit = self.enterContext(patch.object(forms, "audit_thread", return_value=0))
        loop = asyncio.get_running_loop()
        self.enterContext(patch.object(loop, "slow_callback_duration", float("inf")))
        self.now = loop.time()
        self.enterContext(patch.object(loop, "time", lambda: self.now))

        async def inline(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        self.enterContext(patch.object(asyncio, "to_thread", inline))
        self.task = asyncio.create_task(forms.run_forms(
            self.source, self.store, self.client, self.wake, self.active, 60, 1800, None))
        self.addAsyncCleanup(self.stop)
        await self.advance(0)
        await self.advance(1)
        self.assertEqual(self.counts(), (1, 1))

    async def stop(self):
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.task

    async def advance(self, seconds):
        self.now += seconds
        for _ in range(20):
            await asyncio.sleep(0)
        if self.task.done():
            await self.task

    def counts(self):
        return self.roots.await_count, self.collect.await_count


class DiscordScheduling(ScheduleFixture):
    async def test_idle_then_notification_and_missing_events(self):
        for _ in range(5):
            await self.advance(60)
        self.assertEqual(self.counts(), (1, 1))
        self.store.finish_thread.side_effect = lambda key, *_: self.targets.discard(key[-1])
        self.targets.add("10")
        self.wake.set()
        self.wake.set()
        await self.advance(0)
        self.assertEqual(self.counts(), (2, 2))
        self.rows.append(("11", "11000", "2002", None))
        await self.advance(1499)
        for _ in range(5):
            await self.advance(1)
        self.assertEqual(self.counts(), (3, 4))
        self.assertEqual([c.args[3] for c in self.collect.await_args_list[-2:]], ["10", "11"])
        self.assertEqual(self.audit.await_count, 2)

    async def test_subscription_loss_poll_and_resubscribe(self):
        self.active.clear()
        self.wake.set()
        await self.advance(0)
        self.assertEqual(self.counts(), (2, 2))
        self.wake.set()  # another failed listen attempt
        await self.advance(10)
        self.assertEqual(self.counts(), (2, 2))
        await self.advance(50)
        self.assertEqual(self.counts(), (3, 3))
        self.active.add(self.source.scope)
        self.wake.set()
        await self.advance(1)
        self.assertEqual(self.counts(), (4, 4))
        await self.advance(180)
        self.assertEqual(self.counts(), (4, 4))

    async def test_coalesced_resubscribe_and_notice_during_pagination(self):
        self.roots.side_effect = [(8, True), (1, False), (0, False)]
        self.wake.recover = True
        self.wake.set()
        await self.advance(0)
        self.wake.set()
        await self.advance(1)
        self.assertEqual(self.counts(), (4, 2))

    async def test_busy_room_catches_up_after_resubscribe(self):
        release = asyncio.Event()

        async def blocked(*args):
            await release.wait()
            self.targets.clear()
            return 1, 10001

        self.collect.side_effect = blocked
        self.targets.add("10")
        self.wake.set()
        await self.advance(0)
        self.wake.recover = True
        self.wake.set()
        await self.advance(1)
        self.assertEqual(self.counts(), (3, 2))
        release.set()
        await self.advance(0)
        self.assertEqual(self.counts(), (3, 3))


class DiscordSession(unittest.IsolatedAsyncioTestCase):
    async def test_transport_loss_backoff_then_subscribe_before_recovery(self):
        source, = read_sources(Path(__file__).with_name("mcp-discord-forms.example.json"))
        signals = {source.scope: runtime.DiscordFormSignal()}
        stores = runtime.Membership()
        stores[source.scope] = Mock()
        events = []
        complete = asyncio.Event()
        alerts = Mock()

        @asynccontextmanager
        async def connect(*args, **kwargs):
            events.append("connect")
            if events.count("connect") == 1:
                raise ConnectionError("offline")
            yield Mock()

        async def listen(group, client, signals, active, ready, alerts):
            await asyncio.sleep(.01)
            active.add(source.scope)
            events.append("subscribed")
            ready.set()
            await asyncio.Event().wait()

        async def recover(s, store, client, wake, active, *args):
            self.assertIn(s.scope, active)
            events.append("recover")
            complete.set()

        self.enterContext(patch.object(runtime, "connect", connect))
        self.enterContext(patch.object(runtime, "listen", listen))
        self.enterContext(patch.object(runtime, "log"))
        backoff = self.enterContext(patch.object(runtime, "backoff", return_value=.01))
        self.enterContext(patch.object(forms, "run_forms", recover))
        task = asyncio.create_task(runtime.supervise(
            [source], stores, signals, set(), runtime.ToolSlots(8), alerts))
        try:
            await asyncio.wait_for(complete.wait(), 3)
            self.assertEqual(events, ["connect", "connect", "subscribed", "recover"])
            backoff.assert_called_once_with(0)
            alerts.transition.assert_called_once_with(source, "connection", True, "ConnectionError")
        finally:
            await runtime.cancel(task)
