import contextlib
import ast
import sqlite3
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from collector import WEBSITE_INQUIRIES, customer_clients
from server import create_app
from voc_store import Inbox


TEST_API_KEY = "fixture-test-key"
RECORD_FIELDS = {"source_id", "channel", "collected_at", "body"}
CHANNELS = ("discord", "gmail", "notion")


@contextlib.contextmanager
def running_server(env):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with patch.dict(os.environ, env):
            with patch("server.FastMCP", wraps=FastMCP) as factory:
                app = create_app()
                factory.assert_called_once()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Fixture server did not start.")
                time.sleep(0.02)
            yield url, [route.path for route in app.routes]
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("Fixture server did not shut down.")


class MockCustomerIntegrationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        tmp = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.env = {"MOCK_VOC_API_KEY": TEST_API_KEY, "MOCK_CUSTOMER_DB": str(Path(tmp) / "db")}
        with patch.dict(os.environ, cls.env):
            cls.inbox = Inbox()
        cls.clients = customer_clients()
        cls.inserted = cls.inbox.load(cls.clients)
        cls.website_added = cls.inbox.load([], website=WEBSITE_INQUIRIES)
        cls.base_url, cls.routes = cls.enterClassContext(running_server(dict(cls.env, MOCK_VOC_MODE="legacy")))

    @contextlib.asynccontextmanager
    async def connect(self, url=None):
        async with streamable_http_client((url or self.base_url) + "/mcp") as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                yield session

    async def call(self, session, tool, **arguments):
        result = await session.call_tool(tool, arguments)
        self.assertFalse(result.isError, result.content)
        self.assertIsNotNone(result.structuredContent)
        return result.structuredContent

    def test_seed_and_service_labels(self):
        self.assertCountEqual([client.channel for client in self.clients], CHANNELS)
        self.assertEqual(self.inserted, dict.fromkeys(CHANNELS, 50))
        self.assertEqual(self.inbox.load(self.clients), dict.fromkeys(CHANNELS, 0))
        module = Path(__file__).resolve().parents[2] / "src/backend/apps/preferences/model_domains.py"
        labels = next(ast.literal_eval(node.value) for node in ast.parse(module.read_text(encoding="utf8")).body
                      if isinstance(node, ast.Assign) and node.targets[0].id == "STANDARD_LABELS")
        expected = {(domain, category) for domain, codes in labels.items() for category in codes}
        with contextlib.closing(sqlite3.connect(self.inbox.path)) as db:
            self.assertEqual(self.website_added, {"website": 3})
            self.assertEqual(self.inbox.load(self.clients, website=WEBSITE_INQUIRIES),
                             dict.fromkeys((*CHANNELS, "website"), 0))
            self.assertEqual(db.execute("SELECT count(*), count(DISTINCT body) FROM voc").fetchone(), (153, 153))
            reviews = db.execute(
                "SELECT domain, category, is_urgent, reason FROM sample_review "
                "WHERE channel='website' ORDER BY source_id"
            ).fetchall()
            self.assertEqual(reviews, [item[3] for item in WEBSITE_INQUIRIES])
            for domain, category, urgent, reason in reviews:
                self.assertIn((domain, category), expected)
                self.assertIn(urgent, (0, 1))
                self.assertTrue(reason.strip())
            for channel in CHANNELS:
                rows = db.execute(
                    "SELECT domain, category, is_urgent, reason FROM sample_review WHERE channel=?",
                    (channel,),
                ).fetchall()
                self.assertEqual(len(rows), 50)
                self.assertEqual({row[:2] for row in rows}, expected)
                self.assertEqual({row[2] for row in rows}, {0, 1})
                self.assertTrue(all(row[3].strip() for row in rows))

    def test_integrated_routes_and_server_count(self):
        self.assertCountEqual(self.routes, ["/mcp", "/rest/voc"])

    async def test_legacy_channel_urls_removed(self):
        async with httpx.AsyncClient(base_url=self.base_url) as client:
            for channel in CHANNELS:
                response = await client.post(f"/{channel}/mcp", json={})
                self.assertEqual(response.status_code, 404)

    async def test_one_ticketz_session_reads_three_channels(self):
        with patch(f"{__name__}.ClientSession", wraps=ClientSession) as sessions:
            async with self.connect() as client:
                await self.check_all_channels(client)
            sessions.assert_called_once()

    async def check_all_channels(self, client):
        tools = await client.list_tools()
        self.assertEqual({tool.name for tool in tools.tools}, {"collect_voc", "get_cursor"})
        for tool in tools.tools:
            self.assertTrue(tool.annotations.readOnlyHint)
            self.assertIn("channel", tool.inputSchema["required"])

        for channel in CHANNELS:
            status = await self.call(client, "get_cursor", channel=channel)
            self.assertEqual(status, {
                "channel": channel, "initial_cursor": f"{channel}:0",
                "latest_cursor": f"{channel}:50", "total_count": 50,
            })
            page = await self.call(client, "collect_voc", channel=channel, ids_only=True, limit=50)
            self.assertEqual(len(page["items"]), 50)
            self.assertEqual(set(page["items"][0]), {"channel", "source_id"})
            requested = [page["items"][i]["source_id"] for i in (0, 48)]
            subset = await self.call(client, "collect_voc", channel=channel, source_ids=requested)
            self.assertCountEqual([r["source_id"] for r in subset["items"]], requested)
            self.assertTrue(all(r["body"] for r in subset["items"]))
            records = []
            cursor = status["initial_cursor"]
            for index in range(5):
                args = {"channel": channel, "cursor": cursor, "limit": 10}
                page = await self.call(client, "collect_voc", **args)
                self.assertEqual(page, await self.call(client, "collect_voc", **args))
                self.assertEqual(page["has_more"], index < 4)
                cursor = page["next_cursor"]
                records.extend(page["items"])
            self.assertEqual(records, self.inbox.records(channel))
            self.assertEqual(len(records), 50)
            self.assertEqual(cursor, status["latest_cursor"])
            tail = await self.call(client, "collect_voc", channel=channel, cursor=cursor)
            self.assertEqual(tail, {"items": [], "next_cursor": cursor, "has_more": False})

    async def test_resume_after_reconnect(self):
        async with self.connect() as client:
            first = await self.call(client, "collect_voc", channel="gmail", limit=1)
        async with self.connect() as client:
            page = await self.call(
                client, "collect_voc", channel="gmail", cursor=first["next_cursor"]
            )
            self.assertEqual([row["source_id"] for row in page["items"]], ["gmail-002", "gmail-003"])

    async def test_unknown_or_missing_channel_rejected(self):
        async with self.connect() as client:
            for tool in ("get_cursor", "collect_voc"):
                for args in ({}, {"channel": "rest"}, {"channel": "website"}, {"channel": "unregistered"}):
                    with self.subTest(tool=tool, args=args):
                        result = await client.call_tool(tool, args)
                        self.assertTrue(result.isError)

    async def test_mcp_rejects_invalid_cursor_and_page_size(self):
        async with self.connect() as client:
            for arguments in (
                {"cursor": "gmail:2"},
                {"cursor": "discord:99"},
                {"limit": 0},
                {"limit": 101},
            ):
                with self.subTest(arguments=arguments):
                    response = await client.call_tool("collect_voc", {"channel": "discord", **arguments})
                    self.assertTrue(response.isError)

    def test_invalid_mode_fails_closed(self):
        with patch.dict(os.environ, dict(self.env, MOCK_VOC_MODE="typo")):
            with self.assertRaises(ValueError):
                create_app()

    async def test_website_isolation_and_rest(self):
        with running_server(dict(self.env, MOCK_VOC_MODE="website")) as (url, routes):
            self.assertCountEqual(routes, ["/mcp", "/rest/voc"])
            async with self.connect(url) as client:
                for tool in ("get_cursor", "collect_voc"):
                    for channel in (*CHANNELS, "unknown", "rest"):
                        with self.subTest(tool=tool, channel=channel):
                            response = await client.call_tool(tool, {"channel": channel})
                            self.assertTrue(response.isError)
                for cursor in ("gmail:1", "notion:0", "discord:2", "website:-1", "website:4", ""):
                    response = await client.call_tool("collect_voc", {"channel": "website", "cursor": cursor})
                    self.assertTrue(response.isError)
                status = await self.call(client, "get_cursor", channel="website")
                self.assertEqual(status, {"initial_cursor": "website:0", "latest_cursor": "website:3",
                                          "channel": "website", "total_count": 3})
                first = await self.call(client, "collect_voc", channel="website")
                self.assertTrue(first["has_more"])
                self.assertEqual(first["next_cursor"], "website:2")
                second = await self.call(client, "collect_voc", channel="website", cursor="website:2")
                self.assertFalse(second["has_more"])
                self.assertEqual(second["next_cursor"], "website:3")
                rows = first["items"] + second["items"]
                self.assertEqual(rows, self.inbox.records("website"))
                self.assertEqual([r["source_id"] for r in rows], [r[0] for r in WEBSITE_INQUIRIES])
                for row in rows:
                    self.assertEqual(set(row), RECORD_FIELDS)
                tail = await self.call(client, "collect_voc", channel="website", cursor="website:3")
                self.assertEqual(tail, {"items": [], "next_cursor": "website:3", "has_more": False})
            async with httpx.AsyncClient(base_url=url) as http:
                self.assertEqual((await http.get("/rest/voc")).status_code, 401)
                response = await http.get("/rest/voc", headers={"X-API-Key": TEST_API_KEY})
                self.assertEqual(response.json()["next_cursor"], "rest:2")
                self.assertTrue(all(row["channel"] == "rest" for row in response.json()["items"]))

    async def test_website_increment_across_server_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(self.env, MOCK_VOC_MODE="website", MOCK_CUSTOMER_DB=str(Path(tmp) / "db"))
            with patch.dict(os.environ, env):
                inbox = Inbox()
            inbox.load([], website=WEBSITE_INQUIRIES)
            with running_server(env) as (url, _):
                async with self.connect(url) as client:
                    first = await self.call(client, "collect_voc", channel="website", limit=10)
                    cursor = first["next_cursor"]
                    self.assertEqual(cursor, "website:3")
            with running_server(env) as (url, _):
                async with self.connect(url) as client:
                    added = ("website-004", "2026-01-02T10:00:00Z", "예약 배송이 늦어졌어요.",
                             ("commerce", "delivery_delay", 0, "배송 일정 확인"))
                    self.assertEqual(inbox.load([], website=[added]), {"website": 1})
                    page = await self.call(client, "collect_voc", channel="website", cursor=cursor)
                    self.assertEqual([r["source_id"] for r in page["items"]], ["website-004"])
                    self.assertEqual(page["next_cursor"], "website:4")
                    self.assertFalse(page["has_more"])
                    tail = await self.call(client, "collect_voc", channel="website", cursor="website:4")
                    self.assertEqual(tail["items"], [])

    async def test_rest_accepts_valid_key_and_paginates(self):
        async with httpx.AsyncClient(base_url=self.base_url) as client:
            headers = {"X-API-Key": TEST_API_KEY}
            response = await client.get("/rest/voc", headers=headers)
            self.assertEqual(response.status_code, 200)
            first = response.json()
            self.assertTrue(first["has_more"])
            response = await client.get(
                "/rest/voc", headers=headers, params={"cursor": first["next_cursor"]}
            )
            self.assertEqual(response.status_code, 200)
            second = response.json()
            self.assertFalse(second["has_more"])
            records = first["items"] + second["items"]
            self.assertEqual([row["source_id"] for row in records], [
                "rest-001", "rest-002", "rest-003",
            ])
            for row in records:
                self.assertEqual(set(row), RECORD_FIELDS)
                self.assertEqual(row["channel"], "rest")
                self.assertTrue(row["collected_at"])
                self.assertTrue(row["body"])

    async def test_rest_rejects_missing_and_wrong_keys(self):
        async with httpx.AsyncClient(base_url=self.base_url) as client:
            for headers in ({}, {"X-API-Key": "incorrect"}):
                with self.subTest(headers=headers):
                    response = await client.get("/rest/voc", headers=headers)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.json(), {"error": "Missing or invalid API key."})

    async def test_rest_rejects_invalid_query(self):
        async with httpx.AsyncClient(base_url=self.base_url) as client:
            for params in ({"cursor": "notion:2"}, {"limit": "bad"}, {"limit": 101}):
                with self.subTest(params=params):
                    response = await client.get(
                        "/rest/voc", params=params, headers={"X-API-Key": TEST_API_KEY}
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn("items", response.json())
