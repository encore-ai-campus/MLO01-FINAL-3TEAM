import contextlib
import json
import os
import socket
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

from server import CustomerChannelClient, create_app


TEST_API_KEY = "fixture-test-key"
RECORD_FIELDS = {"source_id", "channel", "collected_at", "body"}
FIXTURES = json.loads(Path(__file__).with_name("customer-clients.json").read_text(encoding="utf-8"))
CHANNELS = ("discord", "gmail", "notion")


class MockCustomerIntegrationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        listener = socket.socket()
        cls.addClassCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        cls.base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with patch.dict(os.environ, {"MOCK_VOC_API_KEY": TEST_API_KEY}):
            with patch("server.FastMCP", wraps=FastMCP) as factory:
                with patch("server.CustomerChannelClient", wraps=CustomerChannelClient) as collectors:
                    app = create_app()
        cls.server_count = factory.call_count
        cls.routes = [route.path for route in app.routes]
        cls.customer_channels = [call.args[0] for call in collectors.call_args_list]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("Fixture server did not shut down.")

        cls.addClassCleanup(stop)
        deadline = time.monotonic() + 5
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("Fixture server did not start.")
            time.sleep(0.02)

    @contextlib.asynccontextmanager
    async def connect(self):
        async with streamable_http_client(self.base_url + "/mcp") as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                yield session

    async def call(self, session, tool, **arguments):
        result = await session.call_tool(tool, arguments)
        self.assertFalse(result.isError, result.content)
        self.assertIsNotNone(result.structuredContent)
        return result.structuredContent

    def test_customer_collectors_and_server_counts(self):
        self.assertEqual(self.server_count, 1)
        self.assertCountEqual(self.routes, ["/mcp", "/rest/voc"])
        self.assertCountEqual(self.customer_channels, CHANNELS)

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

        # Read all first pages before resuming, so shared cursor state breaks the test.
        first_pages = {}
        for channel in CHANNELS:
            status = await self.call(client, "get_cursor", channel=channel)
            self.assertEqual(status, {
                "channel": channel,
                "initial_cursor": f"{channel}:0",
                "latest_cursor": f"{channel}:3",
                "total_count": 3,
            })
            first = await self.call(client, "collect_voc", channel=channel)
            self.assertTrue(first["has_more"])
            self.assertEqual(first["next_cursor"], f"{channel}:2")
            first_pages[channel] = first

        for channel, first in first_pages.items():
            args = {"channel": channel, "cursor": first["next_cursor"]}
            second = await self.call(client, "collect_voc", **args)
            self.assertEqual(second, await self.call(client, "collect_voc", **args))
            self.assertFalse(second["has_more"])
            self.assertEqual(second["next_cursor"], f"{channel}:3")
            tail = await self.call(
                client, "collect_voc", channel=channel, cursor=second["next_cursor"]
            )
            self.assertEqual(tail, {
                "items": [], "next_cursor": second["next_cursor"], "has_more": False,
            })
            records = first["items"] + second["items"]
            self.assertEqual([row["body"] for row in records], FIXTURES[channel]["messages"])
            self.assertEqual(len(records), 3)
            for index, row in enumerate(records, start=1):
                self.assertEqual(set(row), RECORD_FIELDS)
                self.assertEqual(row["source_id"], f"{channel}-{index:03}")
                self.assertEqual(row["channel"], channel)
                self.assertTrue(row["collected_at"])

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
                for args in ({}, {"channel": "rest"}, {"channel": "unregistered"}):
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
