"""Offline checks for MCP connection selection and capture boundaries."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from .mcp_auth import access_token
from .mcp_client import MCPContractError
from .mcp_profiles import PROVIDERS, provider_endpoint
from .mcp_source import configured_source, groups_for, sync_group
from .mcp_connector import connector_for, mapped_event
from .spool import Checkpoint


def fixture(channel="gmail", mode="DIRECT", **extra):
    return configured_source(dict(company="demo", connection="test", stream=channel,
                                  provider=channel, mock=True, connection_type=mode, **extra))


class TestMCP(unittest.IsolatedAsyncioTestCase):
    def test_profiles(self):
        self.assertEqual(len(PROVIDERS), 8)
        for name, url in PROVIDERS.items():
            if not url:
                with self.assertRaises(MCPContractError):
                    provider_endpoint(name, None)
            self.assertEqual(provider_endpoint(name, url or "https://example.test/mcp"),
                             url or "https://example.test/mcp")
        self.assertEqual(fixture().endpoint, "http://127.0.0.1:8788/gmail/mcp")
        self.assertEqual(fixture(mode="CUSTOMER_MCP").endpoint, "http://127.0.0.1:8787/mcp")

    def test_fail_closed(self):
        with self.assertRaises(MCPContractError):
            fixture(mode="other")
        with self.assertRaises(MCPContractError):
            fixture(endpoint="https://example.test/gmail/mcp")
        with self.assertRaises(MCPContractError):
            fixture(mode="CUSTOMER_MCP", arguments={"channel": "discord"})
        with self.assertRaises(MCPContractError):
            fixture(token_file="/token")
        with self.assertRaises(MCPContractError):
            groups_for([fixture(), fixture("discord")])
        with self.assertRaises(MCPContractError):
            provider_endpoint("gmail", None, connection_type="CUSTOMER_MCP")

    def test_website_only_on_customer_connection(self):
        source = fixture("website", "CUSTOMER_MCP")
        self.assertEqual(source.endpoint, "http://127.0.0.1:8787/mcp")
        self.assertEqual(source.tool, "collect_voc")
        connector = connector_for(source)
        self.assertEqual(connector.arguments(""), {"channel": "website"})
        self.assertEqual(connector.arguments("website:3"), {"channel": "website", "cursor": "website:3"})
        with self.assertRaises(MCPContractError):
            fixture("website")
        with self.assertRaises(MCPContractError):
            fixture("website", "CUSTOMER_MCP", arguments={"channel": "gmail"})
        with self.assertRaises(MCPContractError):
            fixture("website", "CUSTOMER_MCP", endpoint="http://127.0.0.1:8787/website/mcp")

    def test_website_cursor_isolation(self):
        connector = connector_for(fixture("website", "CUSTOMER_MCP"))
        info = {"channel": "website", "latest_cursor": "website:3"}
        for invalid in ("gmail:3", "website:", "website:-1", "website:bad"):
            with self.subTest(cursor=invalid), self.assertRaises(MCPContractError):
                connector.at_latest(info, invalid)
        with self.assertRaises(MCPContractError):
            connector.at_latest(dict(info, channel="notion"), "")
        with self.assertRaises(MCPContractError):
            connector.parse_page({"items": [], "next_cursor": "gmail:1", "has_more": False}, "")

    async def test_website_increment_and_replay(self):
        source = fixture("website", "CUSTOMER_MCP")
        db = Mock()
        db.initialize.side_effect = [Checkpoint("website:3"), Checkpoint("website:4")]
        status = {"channel": "website", "latest_cursor": "website:4"}
        item = {"source_id": "website-004", "body": "  example  ", "channel": "website",
                "collected_at": "2026-01-02T10:00:00Z"}
        page = {"items": [item], "next_cursor": "website:4", "has_more": False}
        with (patch(__package__ + ".mcp_source.connect"),
              patch(__package__ + ".mcp_source.discover_tool", new_callable=AsyncMock),
              patch(__package__ + ".mcp_source.call_tool", side_effect=[status, page, status]) as call):
            await sync_group([source], db, once=True)
            await sync_group([source], db, once=True)
            self.assertEqual(call.await_args_list[1].args[2], {"channel": "website", "cursor": "website:3"})
        db.save_page.assert_called_once()
        saved = db.save_page.call_args
        self.assertEqual(saved.kwargs["advance"], Checkpoint("website:4"))
        event, = saved.args[2]
        self.assertEqual(event["raw"], item)
        self.assertIsNone(event["context"]["external_sender"])
        self.assertEqual(event["context"]["mapped"]["sender"], "test:fixture-website")

    async def test_foreign_item_rejects_whole_page(self):
        source = fixture("website", "CUSTOMER_MCP")
        db = Mock()
        db.initialize.return_value = Checkpoint("")
        item = {"source_id": "website-001", "body": "example", "channel": "website"}
        replies = [{"channel": "website", "latest_cursor": "website:2"},
                   {"items": [item, dict(item, channel="gmail")], "next_cursor": "website:2", "has_more": False}]
        with (patch(__package__ + ".mcp_source.connect"),
              patch(__package__ + ".mcp_source.discover_tool", new_callable=AsyncMock),
              patch(__package__ + ".mcp_source.call_tool", side_effect=replies),
              self.assertRaises(MCPContractError)):
            await sync_group([source], db, once=True)
        db.save_page.assert_not_called()

    async def test_customer_one_session_separate_positions(self):
        streams = [fixture(c, "CUSTOMER_MCP") for c in ("gmail", "notion", "discord")]
        self.assertEqual(len(groups_for(streams)), 1)
        db = Mock()
        db.initialize.side_effect = lambda scope, _: Checkpoint(scope.source + ":3")
        async def status(client, tool, args):
            return dict(channel=args["channel"], latest_cursor=args["channel"] + ":3")
        with (patch(__package__ + ".mcp_source.connect") as session,
              patch(__package__ + ".mcp_source.discover_tool", new_callable=AsyncMock) as discover,
              patch(__package__ + ".mcp_source.call_tool", side_effect=status)):
            await sync_group(streams, db, once=True)
            session.assert_called_once()
            self.assertEqual([c.args[1] for c in discover.await_args_list], ["get_cursor"] * 3)
        db.save_page.assert_not_called()

    async def test_direct_nested_page_preserves_raw(self):
        source = fixture("notion")
        record = {"id": "n1", "creator": {"id": 2}, "text": "  original  ", "extra": [1]}
        db = Mock()
        db.initialize.return_value = Checkpoint("n0")
        with (patch(__package__ + ".mcp_source.connect"),
              patch(__package__ + ".mcp_source.discover_tool", new_callable=AsyncMock) as discover,
              patch(__package__ + ".mcp_source.call_tool", new_callable=AsyncMock) as call):
            call.return_value = {"data": {"pages": [record], "next_cursor": "n1", "has_more": False}}
            await sync_group([source], db, once=True)
            self.assertEqual(discover.await_args.args[1], "list_feedback")
            self.assertEqual(call.await_args.args[2], {"cursor": "n0"})
        saved = db.save_page.call_args
        self.assertEqual(saved.kwargs["advance"], Checkpoint("n1"))
        event = saved.args[2][0]
        self.assertEqual(event["raw"], record)
        self.assertEqual(event["context"]["connection_type"], "DIRECT")
        self.assertEqual(event["context"]["external_sender"], "2")
        with self.assertRaises(MCPContractError):
            mapped_event(source, {"id": "bad", "text": "missing sender"})

    async def test_oauth_refresh_and_binding(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "credentials.json"
            settings = dict(company="one", connection="sales", endpoint="https://example.test/mcp")
            path.write_text(json.dumps(dict(settings, token_url="https://example.test/token",
                                            client_id="demo", refresh_token="fake")))
            source = configured_source(dict(settings, stream="all", tool="list_voc", oauth_file=str(path),
                                            fields=dict(id="id", body="text", sender="sender")))
            with patch(__package__ + ".mcp_auth.httpx2.AsyncClient") as http:
                post = http.return_value.__aenter__.return_value.post
                post.return_value = Mock(status_code=200, json=lambda: dict(
                    token_type="Bearer", access_token="synthetic", expires_in=3600, refresh_token="rotated"))
                self.assertEqual(await access_token(source), "synthetic")
                self.assertEqual(await access_token(source), "synthetic")
                post.assert_awaited_once()
                self.assertEqual(json.loads(path.read_text())["refresh_token"], "rotated")
                with self.assertRaises(MCPContractError):
                    from dataclasses import replace
                    await access_token(replace(source, company="two"))
