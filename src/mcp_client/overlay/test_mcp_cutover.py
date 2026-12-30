"""Offline checks for the Gmail cutover boundary and reply metadata."""
import asyncio
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

from .capture_owner import identity
from .gmail_metadata import attach_headers
from .mcp_client import MCPContractError
from .mcp_gmail import sync_gmail
from .mcp_source import configured_source
from .spool import Checkpoint


class Cutover(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        row, = json.loads(Path(__file__).with_name("mcp-gmail.example.json").read_text())
        row["oauth_file"] = str(Path(row["oauth_file"]).absolute())
        self.source = configured_source(dict(row, company="encore", gmail_label="VOC",
                                             gmail_legacy_mailbox="test@example.invalid",
                                             gmail_since_ms=1700000000123))

    async def test_boundary_live_and_repair(self):
        identity(self.source, "since")
        with self.assertRaises(ValueError):
            identity(self.source, "include")
        store = Mock()
        store.initialize.return_value = Checkpoint("")
        store.notion_gmail_threads.return_value = set()
        store.existing_gmail_events.return_value = set()
        store.save_repair.side_effect = lambda scope, events: len(events)

        async def pages(client, search, query):
            self.assertIn("after:1699999999", query)
            if query.startswith("label:VOC "):
                yield [] if store.notion_gmail_threads.return_value else [{"id": "thread"}], True
            else:
                self.assertTrue(store.notion_gmail_threads.return_value)
                yield [{"id": "unrelated"}, {"id": "thread"}], True

        messages = [dict(id=str(i), threadId="thread", labelIds=["L"], internalDate=str(i),
                         sender="a@example.invalid", subject="test", plaintextBody="hello")
                    for i in (1700000000122, 1700000000123)]
        with patch("collector.mcp_gmail.resolve_label", return_value="L"), \
             patch("collector.mcp_gmail.read_tool"), patch("collector.mcp_gmail.thread_pages", pages), \
             patch("collector.mcp_gmail.thread_messages", return_value=messages), \
             patch("collector.gmail_metadata.attach_headers") as headers:
            for window in (None, (0, 1700000010)):
                self.assertEqual(await sync_gmail(self.source, store, None, window=window), 1)
                event, = headers.call_args.args[1]
                self.assertEqual(event["source_message_id"], "1700000000123")
            store.existing_gmail_events.return_value = {event["event_id"]}
            self.assertEqual(await sync_gmail(self.source, store, None), 0)
            self.assertEqual(headers.call_args.args[1], [])
            store.existing_gmail_events.return_value = set()
            store.notion_gmail_threads.return_value = {"thread"}
            for message in messages:
                message["labelIds"] = []
            self.assertEqual(await sync_gmail(self.source, store, None), 1)
            event, = headers.call_args.args[1]
            self.assertEqual(event["source_message_id"], "1700000000123")

    def test_encrypted_restart(self):
        import os
        import tempfile
        from cryptography.fernet import Fernet, InvalidToken
        from .mcp_auth import _read_oauth, _save
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "key"
            key.write_bytes(Fernet.generate_key())
            path = Path(folder) / "token.json"
            with patch.dict(os.environ, MCP_GMAIL_KEY_FILE=str(key)):
                for value in ("initial-secret", "rotated-secret"):
                    _save(path, {"refresh_token": value})
                    self.assertNotIn(value.encode(), path.read_bytes())
                    self.assertEqual(_read_oauth(path)["refresh_token"], value)
                key.write_bytes(Fernet.generate_key())
                with self.assertRaises(InvalidToken):
                    _read_oauth(path)

    async def test_stop_between_reply_metadata_requests(self):
        raw = dict(id="a", threadId="b", payload={"headers": []})
        guard = Mock(side_effect=[None, asyncio.CancelledError()])
        with (patch("collector.gmail_metadata.connection_token", return_value="test"),
              patch("collector.gmail_metadata.httpx2.AsyncClient") as client):
            response = Mock()
            response.json.return_value = dict(id="a", threadId="b", payload={"headers": []})
            get = AsyncMock(return_value=response)
            client.return_value.__aenter__.return_value.get = get
            with self.assertRaises(asyncio.CancelledError):
                await attach_headers(self.source, [{"raw": raw}, {"raw": raw}], check_enabled=guard)
            get.assert_awaited_once()

    async def test_metadata_identity(self):
        raw = dict(id="a", threadId="b", payload={"headers": []})
        with patch("collector.gmail_metadata.connection_token", return_value="test"), \
             patch("collector.gmail_metadata.httpx2.AsyncClient") as client:
            response = Mock()
            client.return_value.__aenter__.return_value.get = AsyncMock(return_value=response)
            response.json.return_value = dict(id="a", threadId="wrong")
            with self.assertRaises(MCPContractError):
                await attach_headers(self.source, [{"raw": raw}])
            fields = [{"name": "Message-ID", "value": "<id@example.invalid>"},
                      {"name": "Reply-To", "value": "a@example.invalid"}]
            response.json.return_value = dict(id="a", threadId="b", payload={"headers": fields})
            await attach_headers(self.source, [{"raw": raw}])
            self.assertEqual(raw["payload"]["headers"], fields)
