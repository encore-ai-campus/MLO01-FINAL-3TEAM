"""Offline checks for MCP connection selection and capture boundaries."""
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from .mcp_auth import GOOGLE_TOKEN_URL, access_token, save_gmail_oauth
from .mcp_client import MCPContractError
from .mcp_profiles import PROVIDERS, provider_endpoint
from .mcp_source import configured_source, groups_for, read_sources, sync_group, sync_source
from .mcp_connector import connector_for, mapped_event
from .spool import CaptureStore, Checkpoint


def fixture(channel="gmail", mode="DIRECT", **extra):
    return configured_source(dict(company="demo", connection="test", stream=channel,
                                  provider=channel, mock=True, connection_type=mode, **extra))


def direct_example(provider):
    path = Path(__file__).with_name(f"mcp-{provider}.example.json")
    rows = json.loads(path.read_text(encoding="utf-8"))
    # The deployment examples use Linux paths. Keep credential validation active on Windows.
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "sources.json"
        rows[0]["oauth_file"] = str(Path(directory) / "token.json")
        config.write_text(json.dumps(rows), encoding="utf-8")
        source, = read_sources(config)
        return source


class DirectFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_discord_redaction_precedes_prefix_filter(self):
        from .discord_mcp_server import DiscordReader

        reader = DiscordReader("1", "2", "fake", prefix="VOC-TEST")
        message = {"id": "3", "author": {"id": "4"}, "content": "", "attachments": []}
        with self.assertRaisesRegex(RuntimeError, "Empty Discord content"):
            await reader._items(None, [message])
        self.assertEqual(await reader._items(None, [dict(message, content="other")]), [])

    async def test_notion_second_page_failure_does_not_save_first_page(self):
        from . import mcp_notion

        source = direct_example("notion")
        store = GmailStore()
        before = store.state

        async def pages(source, client):
            yield [{"url": "https://www.notion.so/" + "1" * 32,
                    "문의 제목": "example", "문의 내용": "sample", "문의자": "fixture",
                    "생성 시각": "2026-01-01T00:00:00Z", "수정 시각": "2026-01-01T00:00:00Z"}]
            raise MCPContractError("second page failed")

        with patch.object(mcp_notion, "view_pages", pages):
            with self.assertRaisesRegex(MCPContractError, "second page failed"):
                await sync_source(source, store, None)
        self.assertEqual(store.state, before)
        self.assertFalse(store.events)
        self.assertFalse(store.batches)


class NotionFormTests(unittest.IsolatedAsyncioTestCase):
    async def test_form_and_legacy_rows_saved_once(self):
        source = direct_example("notion")
        store = GmailStore()
        row = {"문의자": "홍길동", "문의 제목": "문의", "문의 내용": "본문",
               "생성 시각": "2026-01-01T00:00:00Z", "수정 시각": "2026-01-01T00:00:00Z"}
        address = "customer@example.com"

        async def pages(*args):
            yield [dict(row, url="https://www.notion.so/" + "1"*32, 이메일=address),
                   dict(row, url="https://www.notion.so/" + "2"*32)]

        with patch("collector.mcp_notion.view_pages", pages), patch("builtins.print") as log:
            await sync_source(source, store, None)
            await sync_source(source, store, None)
        self.assertEqual(len(store.batches), 1)
        form, legacy = store.events.values()
        self.assertEqual(form["context"]["notion_form"]["submitted_email"], address)
        self.assertNotIn("notion_form", legacy["context"])
        self.assertNotIn(address, store.state.position)
        self.assertNotIn(address, str(log.call_args_list))
        self.assertNotIn(row["문의자"], str(log.call_args_list))
        self.assertNotIn(row["문의 내용"], str(log.call_args_list))


class GmailStore:
    """In-memory checkpoint and outbox for offline Gmail collection tests."""

    def __init__(self):
        self.state = Checkpoint("")
        self.events = {}
        self.batches = []

    def initialize(self, scope, initial):
        return self.state

    def existing_mcp_events(self, scope, ids):
        return self.events.keys() & set(ids)

    def notion_gmail_threads(self, company, mailbox):
        return set()

    def save_page(self, scope, expected, events, *, advance, notion_contacts=()):
        if expected != self.state:
            return False
        self.batches.append([e["context"]["external_id"] for e in events])
        for event in events:
            self.events.setdefault(event["event_id"], event)
        if advance:
            self.state = advance
        return True


class TestGmailDirect(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = direct_example("gmail")
        self.store = GmailStore()
        self.client = Mock()
        self.client.list_tools = AsyncMock(return_value=Mock(next_cursor=None, tools=[
            Mock(input_schema={}, annotations=Mock(read_only_hint=True))
            for _ in range(3)
        ]))
        for tool, name in zip(self.client.list_tools.return_value.tools,
                              ("list_labels", "search_threads", "get_thread")):
            tool.name = name
        self.pages = {None: {"threads": [{"id": "thread"}]}}
        self.messages = {"thread": []}
        self.client.call_tool = AsyncMock(side_effect=self.respond)

    async def respond(self, name, args):
        if name == "search_threads":
            data = self.pages[args.get("pageToken")]
        elif name == "list_labels":
            data = {"labels": [{"labelId": "label1", "name": "Optional"}]}
        else:
            self.assertEqual(name, "get_thread")
            thread = args["threadId"]
            messages = self.messages[thread]
            data = {"id": thread, "messages": messages, "messageCount": len(messages)}
        return Mock(is_error=False, structured_content=data)

    @staticmethod
    def mail(mid, *labels, **overrides):
        return dict({"id": mid, "threadId": "thread", "labelIds": list(labels),
                     "sender": "customer@example.test", "plaintextBody": "body", "subject": "title",
                     "date": "2026-01-01T00:00:00Z", "internalDate": "1767225600000"}, **overrides)

    async def test_gmail_session_cache_and_replies(self):
        from .mcp_gmail import GmailCache
        from .mcp_runtime import LimitedTools, ToolSlots

        client = LimitedTools(self.client, ToolSlots(2))
        client.gmail_cache = GmailCache()
        src = replace(self.source, gmail_label="Optional")
        self.pages[None]["threads"].append({"id": "thread"})
        self.messages["thread"].append(self.mail("first", "label1"))
        with patch(__package__ + ".mcp_gmail.time.time", return_value=1767225601):
            self.assertEqual(await sync_source(src, self.store, client), 1)
            self.assertEqual(client.calls, 4)
            reader = client.auditor()
            self.messages["thread"].append(self.mail("reply", "label1"))
            self.assertEqual(await sync_source(src, self.store, reader), 1)
            self.assertEqual(reader.calls, 2)
            self.assertEqual(self.client.list_tools.await_count, 1)
            client.gmail_cache.expires = 0
            self.assertEqual(await sync_source(src, self.store, client), 0)
            self.assertEqual(self.client.list_tools.await_count, 2)
            self.assertEqual(client.calls, 8)
            client.gmail_cache.invalidate()
            self.client.list_tools.return_value.tools[1].annotations.read_only_hint = False
            with self.assertRaises(MCPContractError):
                await sync_source(src, self.store, client)
            self.assertFalse(client.gmail_cache.tools)

    async def test_inbound_thread_and_empty_body(self):
        messages = self.messages["thread"]
        messages.extend([self.mail("read", "INBOX"), self.mail("unread", "UNREAD"),
                         self.mail("archive", "CATEGORY_PERSONAL", plaintextBody=""),
                         self.mail("reply", plaintextBody="new\n> quoted previous text"),
                         self.mail("blank", subject="", plaintextBody=None), self.mail("read")])
        for label in ("SENT", "TRASH", "DRAFT", "SPAM", "CATEGORY_UPDATES", "CATEGORY_PROMOTIONS"):
            messages.append(self.mail(label, "INBOX", label))
        await sync_source(self.source, self.store, self.client)
        events = {e["context"]["external_id"]: e for e in self.store.events.values()}
        self.assertEqual(set(events), {"read", "unread", "archive", "reply", "blank"})
        self.assertEqual(len(self.store.batches[0]), 5)
        self.assertEqual(events["archive"]["context"]["mapped"]["body"], "title")
        self.assertEqual(events["archive"]["raw"]["plaintextBody"], "")
        self.assertEqual(events["blank"]["context"]["mapped"]["body"], "본문 없음")
        self.assertEqual(events["reply"]["raw"], messages[3])
        self.assertEqual({e["context"]["mapped"]["conversation_id"] for e in events.values()}, {"thread"})
        self.assertNotIn("query", self.client.call_tool.await_args_list[0].args[1])

    async def test_existing_mailbox_preserves_native_event_and_thread(self):
        from .events import COMPANY, event_id
        mailbox = "shared@example.test"
        source = replace(self.source, company=COMPANY, gmail_label="VOC", gmail_legacy_mailbox=mailbox)
        self.assertNotEqual(source.scope, replace(source, gmail_legacy_mailbox=None).scope)
        old = event_id(COMPANY, "gmail", mailbox, "old")
        new = event_id(COMPANY, "gmail", mailbox, "reply")
        self.messages["thread"] = [self.mail("old", "label1"), self.mail("skip", "INBOX"),
                                   self.mail("reply", "label1", "CATEGORY_UPDATES"),
                                   self.mail("outbound", "label1", "SENT")]
        self.store.existing_gmail_events = Mock(return_value={old})
        self.store.save_page = Mock(return_value=True)
        with patch(__package__ + ".mcp_gmail.resolve_label", return_value="label1"):
            self.assertEqual(await sync_source(source, self.store, self.client), 1)
        self.store.existing_gmail_events.assert_called_once_with(COMPANY, mailbox, [old, new])
        event, = self.store.save_page.call_args.args[2]
        self.assertEqual((event["event_id"], event["channel"], event["connection_id"]), (new, "gmail", mailbox))
        self.assertEqual(event["raw"]["threadId"], "thread")
        self.assertEqual(event["raw"]["mcp_message"], self.messages["thread"][2])
        self.assertEqual(event["context"], {"label": "VOC", "transport": "mcp"})

    async def test_mailbox_request_counts_and_failed_second_scan(self):
        from .events import COMPANY
        from .mcp_gmail import sync_gmail, thread_pages

        source = replace(self.source, company=COMPANY, gmail_label="VOC",
                         gmail_legacy_mailbox="lab@example.test")
        registered = {"0", "1", "50", "500", "999"}
        self.store.notion_gmail_threads = Mock(return_value=registered)
        self.store.existing_gmail_events = Mock(return_value=set())
        self.store.save_page = Mock(return_value=True)
        fail = True

        async def respond(client, name, args):
            if name == "get_thread":
                ident = args["threadId"]
                labels = ["label1"] if int(ident) < 20 else []
                return dict(id=ident, messages=[self.mail(ident, *labels, threadId=ident)])
            self.assertEqual(args["view"], "THREAD_VIEW_IDS_ONLY")
            size = 20 if args.get("query", "").startswith("label:VOC") else 1000
            start = int(args.get("pageToken", 0))
            if fail and start == 50:
                raise TimeoutError
            end = min(size, start + args["pageSize"])
            page = dict(threads=[{"id": str(i)} for i in range(start, end)])
            if end < size:
                page["nextPageToken"] = str(end)
            return page

        async def broad(client, search, query, mailbox, registered):
            async for rows, _ in thread_pages(client, search, query):
                yield rows, False, False
            yield [], True, True

        with patch(__package__ + ".mcp_gmail.resolve_label", return_value="label1"), \
             patch(__package__ + ".mcp_gmail.read_tool", side_effect=lambda client, name: name), \
             patch(__package__ + ".mcp_gmail.call_tool", side_effect=respond) as call:
            with self.assertRaises(TimeoutError):
                await sync_gmail(source, self.store, self.client)
            self.assertTrue(self.store.save_page.called)
            self.assertTrue(all(c.kwargs["advance"] is None for c in self.store.save_page.call_args_list))
            fail = False

            async def measure(searches, details):
                call.reset_mock()
                self.store.save_page.reset_mock()
                await sync_gmail(source, self.store, self.client)
                names = [c.args[1] for c in call.await_args_list]
                self.assertEqual(names.count("search_threads"), searches)
                self.assertEqual(names.count("get_thread"), details)
                self.assertIsNotNone(self.store.save_page.call_args.kwargs["advance"])
                return {e["source_message_id"] for c in self.store.save_page.call_args_list for e in c.args[2]}

            with patch(__package__ + ".mcp_gmail.intake_pages", broad):
                expected = await measure(20, 1000)
            self.assertEqual(await measure(21, 23), expected)
            self.store.notion_gmail_threads.return_value = set()
            self.assertEqual(expected - await measure(1, 20), {"50", "500", "999"})

    async def test_only_registered_notion_thread_can_skip_voc_label(self):
        from .events import COMPANY
        mailbox = "shared@example.test"
        source = replace(self.source, company=COMPANY, gmail_label="VOC", gmail_legacy_mailbox=mailbox)
        async def search(name, args):
            if name == "search_threads":
                if args.get("query", "").startswith("label:VOC"):
                    rows = dict(threads=[{"id": "voc"}])
                elif "pageToken" not in args:
                    rows = dict(threads=[{"id": "other"}, {"id": "voc"}], nextPageToken="next")
                else:
                    rows = dict(threads=[{"id": "thread"}])
                return Mock(is_error=False, structured_content=rows)
            return await self.respond(name, args)
        self.client.call_tool.side_effect = search
        self.messages["voc"] = [self.mail("direct", "label1", threadId="voc")]
        self.messages["thread"] = [self.mail("reply"), self.mail("staff", "SENT"), self.mail("junk", "SPAM")]
        self.store.notion_gmail_threads = Mock(return_value={"thread", "voc"})
        self.store.existing_gmail_events = Mock(return_value=set())
        self.store.save_page = Mock(return_value=True)
        with patch(__package__ + ".mcp_gmail.resolve_label", return_value="label1"):
            self.assertEqual(await sync_source(source, self.store, self.client), 2)
        self.store.notion_gmail_threads.assert_called_once_with(COMPANY, mailbox)
        self.assertEqual([c.args[1]["threadId"] for c in self.client.call_tool.await_args_list
                          if c.args[0] == "get_thread"], ["voc", "thread"])
        self.assertIsNone(self.store.save_page.call_args_list[0].kwargs["advance"])
        event, = self.store.save_page.call_args.args[2]
        self.assertEqual(event["source_message_id"], "reply")

    async def test_migration_checks_oauth_owner_and_label(self):
        from .events import COMPANY
        from .mcp_auth import connection_token
        source = replace(self.source, company=COMPANY, gmail_label="VOC", gmail_legacy_mailbox="qa@example.test")
        for change in (dict(gmail_label=None), dict(company="other"), dict(oauth_file=None)):
            with self.assertRaises(MCPContractError):
                replace(source, **change)
        with patch(__package__ + ".mcp_auth.access_token", return_value="synthetic"), \
                patch(__package__ + ".mcp_auth.httpx2.AsyncClient") as client:
            profile = Mock()
            client.return_value.__aenter__.return_value.get.return_value = profile
            profile.json.return_value = {"emailAddress": "qa+alias@example.test"}
            with self.assertRaises(MCPContractError):
                await connection_token(source)
            profile.json.return_value = {"emailAddress": "QA@example.test"}
            self.assertEqual(await connection_token(source), "synthetic")

    async def test_optional_label_is_checked_on_each_message(self):
        self.messages["thread"] = [self.mail("a", "label1"), self.mail("b"), self.mail("c", "label1", "SENT")]
        await sync_source(replace(self.source, gmail_label="Optional"), self.store, self.client)
        self.assertEqual(self.store.batches, [["a"]])
        with self.assertRaises(MCPContractError):
            await sync_source(replace(self.source, gmail_label="missing"), self.store, self.client)

    async def test_restart_and_new_reply(self):
        self.pages[None]["nextPageToken"] = "temporary"
        self.pages["temporary"] = {"threads": [{"id": "second"}]}
        self.messages["thread"] = [self.mail("first")]
        self.messages["second"] = [self.mail("broken", threadId="wrong")]
        with self.assertRaises(MCPContractError):
            await sync_source(self.source, self.store, self.client)
        self.assertEqual(self.store.state, Checkpoint(""))
        self.assertEqual(self.store.batches, [["first"]])
        self.messages["second"] = [self.mail("second-mail", threadId="second")]
        self.client.call_tool.reset_mock()
        with patch(__package__ + ".mcp_gmail.time.time", return_value=1767225600):
            await sync_source(self.source, self.store, self.client)
        self.assertNotIn("pageToken", self.client.call_tool.await_args_list[0].args[1])
        self.assertEqual(self.store.batches, [["first"], ["second-mail"]])
        self.assertEqual(self.store.state, Checkpoint("1767225600"))

        self.messages["thread"].extend([
            self.mail("sent", "SENT"), self.mail("reply", internalDate="1767225900000"),
            self.mail("too-old", internalDate="1767224999999"),
            self.mail("boundary", internalDate="1767225000000"),
        ])
        self.client.call_tool.reset_mock()
        with patch(__package__ + ".mcp_gmail.time.time", return_value=1767232800):
            await sync_source(self.source, self.store, self.client)
        self.assertEqual(self.client.call_tool.await_args_list[0].args[1]["query"], "after:1767224999")
        self.assertEqual(self.store.batches[-2:], [["reply", "boundary"], []])
        self.assertEqual(self.store.state, Checkpoint("1767232800"))
        self.assertEqual(len(self.store.events), 4)

    async def test_incomplete_search_never_advances(self):
        self.store.state = Checkpoint("1767225600")
        for page in ({"omittedContent": {"omittedReasonCounts": [{"omittedCount": 1}]}},
                     {"threads": [], "nextPageToken": "loop"}, {"threads": "bad"}):
            self.pages = {None: page, "loop": page}
            with self.assertRaises(MCPContractError):
                await sync_source(self.source, self.store, self.client)
            self.assertEqual(self.store.state, Checkpoint("1767225600"))
            self.assertEqual(self.store.batches, [])

    async def test_empty_search_and_configurable_overlap(self):
        self.store.state = Checkpoint("1767225600")
        self.pages = {None: {"resultCountEstimate": 0}}
        with patch(__package__ + ".mcp_gmail.time.time", return_value=1767225700):
            await sync_source(replace(self.source, gmail_overlap_minutes=2), self.store, self.client)
        self.assertEqual(self.client.call_tool.await_args.args[1]["query"], "after:1767225479")
        self.assertEqual(self.store.state, Checkpoint("1767225700"))
        with self.assertRaises(MCPContractError):
            replace(self.source, gmail_overlap_minutes=-1)

    async def test_duplicate_only_replay_then_one_new_reply(self):
        self.messages["thread"] = [self.mail("m1"), self.mail("m2", "SENT")]
        with patch(__package__ + ".mcp_gmail.time.time", return_value=1767225600):
            await sync_source(self.source, self.store, self.client)
            await sync_source(self.source, self.store, self.client)
            self.messages["thread"].append(self.mail("m3", plaintextBody="reply\n> old answer"))
            await sync_source(self.source, self.store, self.client)
        self.assertEqual(self.store.batches, [["m1"], [], ["m3"]])
        self.assertEqual(len(self.store.events), 2)

    async def test_gmail_tool_failure_and_storage_failure(self):
        self.store.state = Checkpoint("1767225600")
        self.messages["thread"] = [self.mail("new")]
        with patch.object(self.client, "call_tool", AsyncMock(return_value=Mock(is_error=True))):
            with self.assertRaises(MCPContractError):
                await sync_source(self.source, self.store, self.client)
        self.assertEqual(self.store.state, Checkpoint("1767225600"))
        with patch.object(self.store, "save_page", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                await sync_source(self.source, self.store, self.client)
        self.assertEqual(self.store.state, Checkpoint("1767225600"))
        self.assertFalse(self.store.events)

    def test_outbox_lookup_is_scoped_without_a_database(self):
        store = CaptureStore(Path("."))
        with patch.object(store, "connect") as connect:
            self.assertEqual(store.existing_mcp_events(self.source.scope, []), set())
            connect.assert_not_called()
            execute = connect.return_value.__enter__.return_value.execute
            execute.return_value = [("existing",)]
            ids = ["existing", "new"]
            self.assertEqual(store.existing_mcp_events(self.source.scope, ids), {"existing"})
            sql, params = execute.call_args.args
            self.assertIn("channel='mcp'", sql)
            self.assertEqual(params, (self.source.company, self.source.connection, ids))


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

    async def test_gmail_oauth_offline_and_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "token.json"
            source = configured_source(dict(company="ticketz-test", connection="direct-gmail",
                                            provider="gmail", stream="gmail", tool="search_threads",
                                            oauth_file=str(path), fields=dict(id="id", body="text", sender="sender")))
            creds = Mock(token_uri=GOOGLE_TOKEN_URL, expiry=datetime(2020, 1, 1), token="expired",
                         refresh_token="original", client_id="demo", client_secret="fake")
            save_gmail_oauth(path, creds, source.company, source.connection)
            original = path.read_bytes()
            creds.refresh_token = None
            with self.assertRaises(MCPContractError):
                save_gmail_oauth(path, creds, source.company, source.connection)
            with patch(__package__ + ".mcp_auth.httpx2.AsyncClient") as http:
                post = http.return_value.__aenter__.return_value.post
                with self.assertRaises(MCPContractError):
                    await access_token(replace(source, company="other"))
                post.assert_not_awaited()
                post.return_value = Mock(status_code=400)
                with self.assertRaises(MCPContractError):
                    await access_token(source)
                self.assertEqual(path.read_bytes(), original)
                post.return_value = Mock(status_code=200, json=lambda: dict(
                    token_type="Bearer", access_token="renewed", expires_in=3600))
                self.assertEqual(await access_token(source), "renewed")
                self.assertEqual(await access_token(source), "renewed")
                self.assertEqual(post.await_count, 2)
                self.assertEqual(post.await_args.args[0], GOOGLE_TOKEN_URL)
                data = json.loads(path.read_text())
                self.assertEqual(data["refresh_token"], "original")
                data["token_url"] = "https://example.test/token"
                path.write_text(json.dumps(data))
                with self.assertRaises(MCPContractError):
                    await access_token(source)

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
                    await access_token(replace(source, company="two"))
