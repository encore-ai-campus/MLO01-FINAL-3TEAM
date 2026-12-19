import contextlib
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from server import create_app


TEST_API_KEY = "fixture-test-key"
RECORD_FIELDS = {"source_id", "channel", "collected_at", "body"}


class MockCustomerIntegrationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        listener = socket.socket()
        cls.addClassCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        cls.base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with patch.dict(os.environ, {"MOCK_VOC_API_KEY": TEST_API_KEY}):
            app = create_app()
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
    async def connect(self, channel):
        async with streamable_http_client(f"{self.base_url}/{channel}/mcp") as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session

    async def call(self, session, tool, arguments=None):
        result = await session.call_tool(tool, arguments)
        self.assertFalse(result.isError, result.content)
        self.assertIsNotNone(result.structuredContent)
        return result.structuredContent

    async def check_channel(self, channel):
        async with self.connect(channel) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools.tools}, {"collect_voc", "get_cursor"})
            self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools.tools))

            cursors = await self.call(client, "get_cursor")
            self.assertEqual(cursors["channel"], channel)
            self.assertEqual(cursors["total_count"], 3)
            first = await self.call(client, "collect_voc")
            self.assertEqual(first, await self.call(
                client, "collect_voc", {"cursor": cursors["initial_cursor"]}
            ))
            self.assertTrue(first["has_more"])

        # A stored cursor must also work after reconnecting.
        async with self.connect(channel) as client:
            arguments = {"cursor": first["next_cursor"]}
            second = await self.call(client, "collect_voc", arguments)
            self.assertEqual(second, await self.call(client, "collect_voc", arguments))
            self.assertFalse(second["has_more"])
            self.assertEqual(second["next_cursor"], cursors["latest_cursor"])
            tail = await self.call(client, "collect_voc", {"cursor": second["next_cursor"]})
            self.assertEqual(tail, {
                "items": [], "next_cursor": cursors["latest_cursor"], "has_more": False,
            })

        records = first["items"] + second["items"]
        self.assertEqual([row["source_id"] for row in records], [
            f"{channel}-001", f"{channel}-002", f"{channel}-003",
        ])
        for row in records:
            self.assertEqual(set(row), RECORD_FIELDS)
            self.assertEqual(row["channel"], channel)
            self.assertTrue(row["collected_at"])
            self.assertTrue(row["body"])

    async def test_discord_cursors_and_data(self):
        await self.check_channel("discord")

    async def test_gmail_cursors_and_data(self):
        await self.check_channel("gmail")

    async def test_notion_cursors_and_data(self):
        await self.check_channel("notion")

    async def test_mcp_rejects_invalid_cursor_and_page_size(self):
        async with self.connect("discord") as client:
            for arguments in (
                {"cursor": "gmail:2"},
                {"cursor": "discord:99"},
                {"limit": 0},
                {"limit": 101},
            ):
                with self.subTest(arguments=arguments):
                    response = await client.call_tool("collect_voc", arguments)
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
