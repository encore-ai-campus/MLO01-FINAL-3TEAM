"""Offline hybrid collection tests. No provider credentials required."""
import asyncio
import hashlib
import hmac
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from . import mcp_source as source
from .test_mcp import GmailStore, fixture, Checkpoint


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_connection_does_not_hold_up_another(self):
        from . import mcp_control
        first = fixture()
        second = replace(first, connection="other")
        done = asyncio.Event()

        async def run(group, store, *args, once):
            if group[0] == first:
                await asyncio.wait_for(done.wait(), 1)
            else:
                done.set()

        with patch.object(source, "read_sources", return_value=[first, second]), patch.object(
                mcp_control, "control_group", run):
            await source.run_mcp(once=True)

    async def test_recover_22_and_repair_hole_without_moving_checkpoint(self):
        stream = fixture("website", "CUSTOMER_MCP")
        store = GmailStore()
        store.state = Checkpoint("website:103")

        async def call(client, tool, args):
            if tool == "get_cursor":
                return dict(channel="website", latest_cursor="website:125")
            start = int(args["cursor"].split(":")[1])
            end = min(start + 2, 125)
            return dict(items=[dict(channel="website", source_id=str(i), body="demo",
                                    collected_at="2026-01-01T00:00:00Z")
                               for i in range(start+1, end+1)], next_cursor=f"website:{end}",
                        has_more=end < 125)

        async def discover(client, tool):
            return tool

        with patch.object(source, "call_tool", call), patch.object(source, "discover_tool", discover):
            await source.sync_source(stream, store, None)
            self.assertEqual(store.state.position, "website:125")
            self.assertEqual(len(store.events), 22)
            await source.repair_pages(stream, store, None, "website:102")
            await source.repair_pages(stream, store, None, "website:102")
            self.assertEqual(store.batches[-1], ["103"])
            self.assertEqual(len(store.events), 23)
            self.assertEqual(store.state.position, "website:125")

    async def test_discord_change_resource(self):
        from .discord_mcp_server import create_server, DiscordReader
        from mcp import Client
        from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated
        bus = InMemorySubscriptionBus()
        server = create_server(DiscordReader("1", "2", "dummy"), bus)
        uri = "voc://discord/messages"
        async with Client(server) as client:
            self.assertIn(uri, [str(r.uri) for r in (await client.list_resources()).resources])
            async with client.listen(resource_subscriptions=[uri]) as events:
                await bus.publish(ResourceUpdated(uri))
                event = await asyncio.wait_for(anext(aiter(events)), 2)
                self.assertEqual(event.uri, uri)

    async def test_webhook_rejects_forgery_replay_and_other_workspace(self):
        from .mcp_webhook import NotionHook
        wake = asyncio.Event()
        hook = NotionHook("key", "space", "sub", wake)
        def send(space, key):
            raw = json.dumps(dict(id="event", workspace_id=space, subscription_id="sub",
                                  type="page.created")).encode()
            return hook.accept(raw, "sha256=" + hmac.new(key, raw, hashlib.sha256).hexdigest())
        self.assertFalse(send("space", b"wrong"))
        self.assertFalse(send("other", b"key"))
        self.assertFalse(wake.is_set())
        self.assertTrue(send("space", b"key"))
        self.assertTrue(wake.is_set())
        wake.clear()
        send("space", b"key")
        self.assertFalse(wake.is_set())

    async def test_subscribe_before_sync_and_merge_events_during_slow_fetch(self):
        from . import mcp_runtime as runtime
        from .discord_mcp_server import create_server, DiscordReader
        from mcp import Client
        from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated
        bus = InMemorySubscriptionBus()
        s = replace(fixture("discord"), change_uri="voc://discord/messages")
        wake = asyncio.Event()
        starts = []
        complete = asyncio.Event()

        async def collect(*args):
            starts.append(len(starts))
            if len(starts) == 1:
                for _ in range(5):
                    await bus.publish(ResourceUpdated(s.change_uri))
                await asyncio.wait_for(wake.wait(), 1)
            else:
                complete.set()

        async with Client(create_server(DiscordReader("1", "2", "dummy"), bus)) as client:
            with patch.object(runtime, "sync_source", collect):
                task = asyncio.create_task(runtime.session([s], None, client, None, {s.scope: wake},
                                                           set(), asyncio.Semaphore(2)))
                try:
                    await asyncio.wait_for(complete.wait(), 3)
                    self.assertEqual(starts, [0, 1])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    def test_retry_cap_and_rate_limit(self):
        from .mcp_runtime import backoff
        for attempt, expected in enumerate([1, 2, 4, 8, 16, 32, 60, 60]):
            self.assertLessEqual(backoff(attempt), expected)
            self.assertGreaterEqual(backoff(attempt), expected * 0.8)

    async def test_slow_stream_allows_sibling_and_poll_fallback(self):
        from . import mcp_runtime as runtime
        from types import SimpleNamespace
        slow = fixture("gmail", "CUSTOMER_MCP")
        fast = fixture("website", "CUSTOMER_MCP", poll_seconds=1)
        signals = {s.scope: asyncio.Event() for s in (slow, fast)}
        calls = []
        done = asyncio.Event()

        async def collect(s, store, client):
            if s is slow:
                await asyncio.Event().wait()
            calls.append(s.stream)
            if len(calls) == 2:
                done.set()

        client = SimpleNamespace(server_capabilities=SimpleNamespace(resources=None))
        with patch.object(runtime, "sync_source", collect):
            task = asyncio.create_task(runtime.session([slow, fast], None, client, None, signals,
                                                       set(), asyncio.Semaphore(1)))
            try:
                await asyncio.wait_for(done.wait(), 2)
                self.assertEqual(calls, ["website", "website"])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_heartbeat_uses_configured_interval_and_timeout(self):
        from . import mcp_runtime as runtime
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        s = fixture("website", "CUSTOMER_MCP")
        client = SimpleNamespace(list_tools=AsyncMock(side_effect=TimeoutError))
        with patch.object(runtime.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(TimeoutError):
                await runtime.heartbeat([s], client, None, {s.scope})
            sleep.assert_awaited_once_with(10)

    def test_429_retry_after_and_permission_denied(self):
        from .mcp_runtime import failure
        from types import SimpleNamespace
        error = RuntimeError()
        error.response = SimpleNamespace(status_code=429, headers={"Retry-After": "80"})
        self.assertEqual(failure(error, 0), ("rate_limit", 80))
        error.response.status_code = 403
        self.assertEqual(failure(error, 0), ("auth", 300))

    async def test_hook_http_setup_is_explicit_and_never_overwrites_secret(self):
        import os
        import tempfile
        from pathlib import Path
        import aiohttp
        from .mcp_webhook import receiver

        stream, = source.read_sources(Path(__file__).with_name("mcp-notion.example.json"))
        wake = asyncio.Event()
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            config = Path(tmp) / "hooks"
            route = "a" * 40
            row = dict(company=stream.company, connection=stream.connection, stream=stream.stream,
                       route=route, workspace_id="ws", subscription_id="sub", secret_file=str(key))
            config.write_text(json.dumps([dict(row, enrollment=True)]))
            url = "http://127.0.0.1:18768/hooks/notion/" + route
            async with aiohttp.ClientSession() as session:
                with patch.dict(os.environ, MCP_NOTION_HOOKS=str(config), MCP_HOOK_BIND="127.0.0.1"):
                    async with receiver([stream], {stream.scope: wake}) as active:
                        self.assertFalse(active)
                        for status in (200, 403):
                            async with session.post(url, json={"verification_token":"secret_" + "x"*40}) as r:
                                self.assertEqual(r.status, status)
                        self.assertFalse(key.exists())
                        pending = Path(str(key) + ".pending")
                        self.assertTrue(pending.exists())
                    pending.rename(key)
                    config.write_text(json.dumps([row]))
                    async with receiver([stream], {stream.scope: wake}) as active:
                        self.assertIn(stream.scope, active)
                        async with session.post(url, json={"verification_token":"tamper"}) as r:
                            self.assertEqual(r.status, 403)
                        self.assertFalse(wake.is_set())
                        raw = json.dumps(dict(id="1", type="page.created", workspace_id="ws",
                                              subscription_id="sub")).encode()
                        signature = hmac.new(key.read_bytes(), raw, hashlib.sha256).hexdigest()
                        async with session.post(url, data=raw, headers={"X-Notion-Signature":"sha256="+signature}) as r:
                            self.assertEqual(r.status, 200)
                        self.assertTrue(wake.is_set())

    async def test_subscription_failure_wakes_polling_and_retries(self):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace
        from .mcp_runtime import listen
        stream = fixture("website", "CUSTOMER_MCP")
        uri = "voc://customer/website"
        failed = asyncio.Event()
        again = asyncio.Event()
        active = set()
        ready = asyncio.Event()
        wake = asyncio.Event()

        async def changes():
            await failed.wait()
            raise ConnectionError
            yield

        class Client:
            server_capabilities = SimpleNamespace(resources=SimpleNamespace(subscribe=True))
            calls = 0

            async def list_resources(self):
                return SimpleNamespace(resources=[SimpleNamespace(uri=uri)])

            @asynccontextmanager
            async def listen(self, resource_subscriptions):
                self.calls += 1
                if self.calls == 2:
                    again.set()
                class Events:
                    honored = SimpleNamespace(resource_subscriptions=resource_subscriptions)
                    def __aiter__(self):
                        return changes()
                yield Events()

        from .mcp_alerts import Alerts
        alerts = Alerts("unused")
        task = asyncio.create_task(listen([stream], Client(), {stream.scope: wake}, active, ready, alerts))
        try:
            await asyncio.wait_for(ready.wait(), 1)
            self.assertIn(stream.scope, active)
            wake.clear()
            failed.set()
            await asyncio.wait_for(wake.wait(), .5)
            self.assertNotIn(stream.scope, active)
            failed.clear()
            await asyncio.wait_for(again.wait(), 2)
            self.assertIn("구독 중단", alerts.pending.get_nowait())
            self.assertIn("구독 재등록", alerts.pending.get_nowait())
            self.assertTrue(alerts.pending.empty())
            self.assertIn(stream.scope, active)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_disconnected_gateway_requests_poll_without_killing_rest(self):
        from .discord_mcp_server import fallback_signals
        from unittest.mock import AsyncMock
        bus = AsyncMock()
        ready = asyncio.Event()
        with patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await fallback_signals(bus, ready)
        self.assertGreaterEqual(bus.publish.await_count, 1)

    async def test_missing_webhook_file_leaves_polling_running(self):
        import os
        from .mcp_webhook import receiver
        with patch.dict(os.environ, MCP_NOTION_HOOKS="/absent/notion-hook.json"):
            async with receiver([], {}) as active:
                self.assertEqual(active, set())


class DiscordAlerts(unittest.IsolatedAsyncioTestCase):
    async def test_independent_outages_and_recovery(self):
        from .mcp_alerts import Alerts
        alerts = Alerts("unused")
        a = replace(fixture("notion"), connection="notion-test")
        b = replace(fixture("discord"), connection="discord-test")
        alerts.transition(a, "connection", False)
        alerts.subscription(a, False)
        self.assertTrue(alerts.pending.empty())
        for s in (a, a, b, b):
            alerts.transition(s, "connection", True, "TimeoutError")
        alerts.transition(a, "connection", False)
        alerts.transition(a, "connection", False)
        self.assertIn("notion-test", alerts.pending.get_nowait())
        self.assertIn("discord-test", alerts.pending.get_nowait())
        self.assertIn("연결 복구", alerts.pending.get_nowait())
        self.assertTrue(alerts.pending.empty())
        self.assertEqual(len(alerts.started), 1)

    async def test_supervisor_timeout_then_successful_sync(self):
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock
        from . import mcp_runtime as rt
        from .mcp_alerts import Alerts
        s = fixture("notion")
        alerts = Alerts("unused")

        @asynccontextmanager
        async def offline(*args, **kwargs):
            raise TimeoutError("private")
            yield

        with patch.object(rt, "connect", offline), patch.object(rt, "access_token", AsyncMock(return_value=None)), \
             patch.object(rt.asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await rt.supervise([s], None, {}, set(), None, alerts)
        msg = alerts.pending.get_nowait()
        self.assertIn("TimeoutError", msg)
        self.assertNotIn("private", msg)
        self.assertIn(chr(10), msg)
        with patch.object(rt, "sync_source", AsyncMock(return_value=0)):
            task = asyncio.create_task(rt.worker(s, None, None, asyncio.Event(), set(), None, alerts))
            try:
                self.assertIn("연결 복구", await asyncio.wait_for(alerts.pending.get(), 1))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_delivery_retries_without_leaking_url(self):
        from unittest.mock import AsyncMock
        from .mcp_alerts import Alerts
        alerts = Alerts("unused")
        alerts.pending.put_nowait("notice")
        with patch.object(alerts, "post", AsyncMock(side_effect=[TimeoutError("secret"), 2, 0])) as post, \
             patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep, patch("builtins.print") as log:
            task = asyncio.create_task(alerts.deliver(None))
            try:
                await asyncio.wait_for(alerts.pending.join(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(post.await_count, 3)
            self.assertEqual([c.args[0] for c in sleep.await_args_list], [1, 2])
            self.assertNotIn("secret", str(log.call_args_list))

    async def test_discord_only_no_mentions_or_redirects(self):
        from unittest.mock import MagicMock
        from .mcp_alerts import Alerts
        alerts = Alerts("unused")
        session = MagicMock()
        with patch("pathlib.Path.read_text", return_value="https://example.org"):
            with self.assertRaises(ValueError):
                await alerts.post(session, "notice")
        session.post.assert_not_called()
        url = "https://discord.com/api/webhooks/" + "1" * 18 + "/" + "x" * 32
        response = session.post.return_value.__aenter__.return_value
        response.status = 204
        with patch("pathlib.Path.read_text", return_value=url):
            self.assertEqual(await alerts.post(session, "notice"), 0)
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])
        self.assertEqual(session.post.call_args.kwargs["json"]["allowed_mentions"]["parse"], [])
