"""Run only on a disposable PostgreSQL instance with capture_schema.sql installed."""

import asyncio
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from psycopg.conninfo import make_conninfo

from .mcp_alerts import Alerts

from .mcp_source import Source, configured_source, sync_source
from .mcp_connector import source_message_id
from .mcp_control import StreamStore, cancel, control_group, once_stores
from .mcp_runtime import run_hybrid
from .spool import CaptureStore, Checkpoint, connect_db


class LocalMCP(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        if message["method"] == getattr(self.server, "limit_method", None):
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "900")
            self.end_headers()
            self.wfile.write(json.dumps({"error": self.server.throttle}).encode())
            return
        method = message["method"]
        if "id" not in message:
            self.send_response(202)
            self.end_headers()
            return
        # Exercise the SDK fallback for servers using the initialize handshake.
        if method == "server/discover":
            self.send_response(404)
            self.end_headers()
            return
        if method == "initialize":
            self.server.sessions += 1
            result = dict(protocolVersion=message["params"]["protocolVersion"],
                          capabilities={"tools": {}}, serverInfo=dict(name="fixture", version="1"))
        elif method == "tools/list":
            result = dict(tools=[dict(name="read", inputSchema={"type": "object"})])
        else:
            args = message["params"]["arguments"]
            self.server.calls.append(args)
            position = str(int(args.get("cursor", "0")) + 1)
            page = dict(items=[dict(id=args["channel"] + position, body="message", sender="tester")],
                        next_cursor=position, has_more=False)
            result = dict(content=[], structuredContent=page)
        data = json.dumps(dict(jsonrpc="2.0", id=message["id"], result=result)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_http_limit_during_handshake_and_collection(self):
        from .mcp_runtime import connect, failure
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalMCP)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.sessions = 0
        for method in ("initialize", "tools/list", "tools/call"):
            for payload, reason in [({"status": "RESOURCE_EXHAUSTED"}, "quota"), ({}, "rate_limit")]:
                with self.subTest(method=method, reason=reason):
                    server.limit_method = method
                    server.throttle = payload
                    with self.assertRaises(Exception) as caught:
                        async with connect(f"http://127.0.0.1:{server.server_port}/mcp") as client:
                            await client.list_tools()
                            await client.call_tool("read", {"channel": "gmail"})
                    self.assertEqual(failure(caught.exception, 0), (reason, 900))


@unittest.skipUnless(os.getenv("FORM_TEST_DSN"), "requires isolated PostgreSQL")
class ControlTest(unittest.IsolatedAsyncioTestCase):
    def database(self):
        dsn = os.environ["FORM_TEST_DSN"]
        name = "control_" + uuid4().hex
        admin = self.enterContext(connect_db(dsn))
        admin.execute("CREATE DATABASE " + name)
        self.addCleanup(admin.execute, "DROP DATABASE " + name + " WITH (FORCE)")
        store = CaptureStore(Path("."), make_conninfo(dsn, dbname=name))
        db = self.enterContext(connect_db(store.dsn))
        db.execute("CREATE SCHEMA voc")
        db.execute(Path(__file__).with_name("capture_schema.sql").read_text())

        return store, db

    async def test_gmail_quota_and_registered_notion_replies(self):
        store, db = self.database()
        db.execute("""CREATE TABLE voc.notion_gmail_thread
                      (source_company_id text, delivery_mailbox text, provider_thread_id text);
                      INSERT INTO voc.notion_gmail_thread VALUES
                      ('encore','test@example.invalid','registered'),
                      ('other','test@example.invalid','foreign'),
                      ('encore','other@example.invalid','unrelated');
                      CREATE TABLE voc.bronze_message (event_id uuid, source_company_id text,
                          source_channel_type text, source_connection_id text)""")
        row, = json.loads(Path(__file__).with_name("mcp-gmail.example.json").read_text())
        s = configured_source(dict(row, company="encore", gmail_label="VOC",
                                   gmail_legacy_mailbox="test@example.invalid"))
        wake = asyncio.Event()
        replies = ["first"]
        searches = []
        quota = True

        @asynccontextmanager
        async def session(*args, **kwargs):
            yield SimpleNamespace(server_capabilities=SimpleNamespace(resources=None))

        async def resolve(*args):
            if quota:
                raise type("MCPError", (Exception,), {})("RESOURCE_EXHAUSTED quota")
            return "VOC", None, None

        async def pages(client, search, query):
            searches.append(query)
            yield [{"id": name} for name in ("registered", "foreign", "unrelated")], True

        async def messages(client, detail, thread):
            return [dict(id=thread + key, threadId=thread, labelIds=[], internalDate=str(int(time.time()*1000)),
                         sender="a@example.invalid", subject="test", plaintextBody="reply") for key in replies]

        def toggle(enabled):
            db.execute("UPDATE voc.mcp_stream SET enabled=%s, revision=revision+1, state=%s",
                       (enabled, "pending" if enabled else "stopping"))

        async def wait(state):
            async with asyncio.timeout(10):
                while db.execute("SELECT state FROM voc.mcp_stream").fetchone() != (state,):
                    if task.done():
                        await task
                    await asyncio.sleep(.1)

        with (patch(__package__ + ".mcp_runtime.connection_token", AsyncMock(return_value="fake")),
              patch(__package__ + ".mcp_runtime.connect", session),
              patch(__package__ + ".mcp_gmail.GmailCache.resolve", resolve),
              patch(__package__ + ".mcp_gmail.thread_pages", pages),
              patch(__package__ + ".mcp_gmail.thread_messages", messages)):
            task = asyncio.create_task(control_group([s], store, {s.scope: wake}, set(), asyncio.Semaphore(2), None))
            try:
                await wait("off")
                toggle(True)
                await wait("quota")
                self.assertFalse(searches)
                toggle(False)
                await wait("off")
                quota = False
                toggle(True)
                await wait("collecting")
                toggle(False)
                await wait("off")
                before = store.checkpoint(s.scope)
                replies.append("second")
                wake.set()
                await asyncio.sleep(1.2)
                self.assertEqual(len(searches), 2)
                self.assertTrue(searches[0].startswith("label:VOC"))
                self.assertEqual(searches[0], f"label:VOC {searches[1] or ''}".strip())
                self.assertEqual(store.checkpoint(s.scope), before)
                toggle(True)
                await wait("collecting")
                self.assertEqual(db.execute("SELECT source_message_id FROM voc.capture_outbox ORDER BY 1").fetchall(),
                                 [("registeredfirst",), ("registeredsecond",)])
            finally:
                await cancel(task)

    async def test_stop_resume_and_shared_session(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalMCP)
        server.sessions, server.calls = 0, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        names = ("gmail", "discord", "notion")
        sources = [Source("demo", "shared", name, f"http://127.0.0.1:{server.server_port}/mcp",
                          "read", dict(id="id", body="body", sender="sender"), provider=name,
                          arguments=dict(channel=name), cursor_argument="cursor", poll_seconds=1)
                   for name in names]
        store, db = self.database()

        def toggle(stream, enabled):
            db.execute("""UPDATE voc.mcp_stream SET enabled=%s, revision=revision+1, state=%s
                          WHERE stream=%s""", (enabled, "pending" if enabled else "stopping", stream))

        async def wait(check):
            async with asyncio.timeout(12):
                while not check():
                    if task.done():
                        await task
                    await asyncio.sleep(.1)

        def state(stream):
            row = db.execute("SELECT state FROM voc.mcp_stream WHERE stream=%s", (stream,)).fetchone()
            return row and row[0]

        bases = {s.scope: store for s in sources}
        self.assertEqual(once_stores(db, sources, bases), bases)
        task = asyncio.create_task(run_hybrid([sources], store))
        self.addAsyncCleanup(cancel, task)
        await wait(lambda: all(state(s) == "off" for s in names))
        self.assertEqual(server.sessions, 0)
        self.assertFalse(once_stores(db, sources, bases))
        for stream in names:
            toggle(stream, True)
        await wait(lambda: all(state(s) == "collecting" for s in names))
        with self.assertRaises(RuntimeError):
            await control_group(sources, store, {}, set(), None, None, once=True)
        for source in sources:
            stream = source.stream
            old = StreamStore(store, *db.execute("SELECT id,revision FROM voc.mcp_stream WHERE stream=%s",
                                                 (stream,)).fetchone())
            toggle(stream, False)
            await wait(lambda: state(stream) == "off")
            before = store.checkpoint(source.scope)
            count = len(server.calls)
            await asyncio.sleep(1.3)
            self.assertGreater(len(server.calls), count)
            self.assertEqual(store.checkpoint(source.scope), before)
            toggle(stream, True)
            with self.assertRaises(asyncio.CancelledError):
                old.save_page(source.scope, before, advance=Checkpoint("999"))
            await wait(lambda: state(stream) == "collecting" and store.checkpoint(source.scope) != before)
        async def limited(source, *args):
            if source.stream == "gmail":
                raise type("MCPError", (Exception,), {})("quota exceeded")
            return await sync_source(source, *args)

        with patch(__package__ + ".mcp_runtime.sync_source", limited):
            await wait(lambda: state("gmail") == "quota")
            before = store.checkpoint(sources[1].scope)
            await wait(lambda: store.checkpoint(sources[1].scope) != before)
            self.assertEqual(state("notion"), "collecting")
        self.assertEqual(server.sessions, 1)
        for stream in names:
            toggle(stream, False)
        await wait(lambda: all(state(s) == "off" for s in names))
        await cancel(task)
        task = asyncio.create_task(run_hybrid([sources], store))
        self.addAsyncCleanup(cancel, task)
        await asyncio.sleep(1.5)
        self.assertEqual(server.sessions, 1)
        await cancel(task)
        for source in sources:
            last = int(store.checkpoint(source.scope).position)
            ids = db.execute("SELECT source_message_id FROM voc.capture_outbox WHERE connection_id='shared'").fetchall()
            self.assertEqual(len(ids), sum(int(store.checkpoint(s.scope).position) for s in sources))
            for n in range(1, last + 1):
                stream_id = source.stream + str(n)
                self.assertIn((source_message_id(source, stream_id),), ids)

        # Stop a connection during a long retry. Do not send a recovery on manual resume.
        alerts = Alerts("unused")
        signals = {s.scope: asyncio.Event() for s in sources}
        token = AsyncMock(side_effect=TimeoutError)
        with patch(__package__ + ".mcp_runtime.connection_token", token), \
                patch(__package__ + ".mcp_runtime.backoff", return_value=60):
            toggle("gmail", True)
            task = asyncio.create_task(control_group(sources, store, signals, set(), asyncio.Semaphore(2), alerts))
            self.addAsyncCleanup(cancel, task)
            await wait(lambda: state("gmail") == "reconnecting")
            self.assertEqual(alerts.pending.qsize(), 1)
            toggle("gmail", False)
            await wait(lambda: state("gmail") == "off")
            signals[sources[2].scope].set()
            await asyncio.sleep(1.1)
            self.assertEqual(token.await_count, 1)
            self.assertFalse(alerts.started)
            self.assertEqual(alerts.pending.qsize(), 1)
        toggle("gmail", True)
        await wait(lambda: state("gmail") == "collecting")
        self.assertEqual(alerts.pending.qsize(), 1)
