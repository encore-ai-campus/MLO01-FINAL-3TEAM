from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from .mcp_mapping import MappingPlan, ToolPolicy, dry_run
from .mcp_source import Source, configured_source
from .mcp_connector import connector_for

ROOT = Path(__file__).parent


def website():
    def fixture(name):
        return json.loads((ROOT / "fixtures/mcp_mapping" / name).read_text(encoding="utf8"))

    source = Source("customer-a", "homepage-01", "website", "https://support.example.test/mcp",
                    "list_customer_inquiries", dict(id="inquiry_no", body="old_text", sender="customer.email",
                                                    title="subject", occurred_at="created_at", conversation_id="thread_id"),
                    arguments={"limit": 50}, cursor_argument="cursor", items_path="data.items",
                    next_cursor_path="data.next_cursor", has_more_path="data.has_more", mapping_version="3")
    return (source, ToolPolicy(source, fixture("schema.json"), max_limit=100),
            (ROOT / "mcp-mapping.example.json").read_text(), fixture("sample.json"), fixture("expected.json"))


class MappingTests(unittest.TestCase):
    def setUp(self):
        self.source, self.policy, self.text, self.page, self.gold = website()
        self.plan = json.loads(self.text)
        self.item = self.page["data"]["items"][0]

    def check(self, status="INVALID", **changes):
        options = dict(source=self.source, policy=self.policy, proposal=json.dumps(self.plan),
                       schema=self.policy.input_schema, sample=self.page, expected=self.gold)
        result = dry_run(**{**options, **changes})
        self.assertEqual(result.status, status, result.reason)
        self.assertEqual(result.candidate is not None, status == "VALID")
        return result.candidate

    def test_no_io_or_mutation(self):
        before = deepcopy((self.source, self.page))
        with patch("collector.spool.CaptureStore.__init__", side_effect=AssertionError), \
                patch("psycopg.connect", side_effect=AssertionError), \
                patch("collector.mcp_source.connection_token", side_effect=AssertionError), \
                patch("socket.socket.connect", side_effect=AssertionError):
            candidate = self.check("VALID")
            self.check(proposal="bad")
        self.assertEqual(before, (self.source, self.page))
        self.assertEqual(candidate.mapping_version, "3")
        self.assertEqual(candidate.scope, self.source.scope)
        self.assertEqual(candidate.arguments["limit"], 100)
        event = connector_for(candidate).event(self.item)
        self.assertEqual(event["raw"], self.item)
        old = connector_for(self.source).event({**self.item, "old_text": self.item["description"]})
        for key in ("event_id", "context", "source_message_id", "connection_id"):
            self.assertEqual(old[key], event[key])

    def test_reserved_and_unknown(self):
        for key in set(asdict(self.source)) - set(asdict(MappingPlan.from_source(self.source))) | {
                "checkpoint", "database", "guild_id", "extra", "scope"}:
            with self.subTest(key=key):
                self.check(proposal=json.dumps({**self.plan, key: "other"}))

    def test_parser(self):
        for text in ["null", "[]", "{}", "{", self.text + " "*33000,
                     self.text.replace('"limit": 100', '"limit": 1,"limit": 100'),
                     "["*20 + "]"*20, self.text.replace("100", "NaN")]:
            self.check(proposal=text)

    def test_field_paths(self):
        for path in ["a..b", ".id", "items[0]", "f()", "https://x", "a;b", "", None, 3, "missing"]:
            self.plan["fields"]["title"] = path
            self.check()

    def test_missing_or_invalid(self):
        for name in ("id", "body", "sender"):
            plan = deepcopy(self.plan)
            del plan["fields"][name]
            self.check(proposal=json.dumps(plan))
        for key in ("inquiry_no", "description", "customer", "created_at", "thread_id"):
            for bad in (None, "", [], {}, False):
                self.check(sample={"data": {**self.page["data"], "items": [{**self.item, key: bad}]}})
        self.item["created_at"] = "2026-06-10T11:00:00"
        self.check()

    def test_duplicate(self):
        self.page["data"]["items"].append(dict(self.item))
        self.check(expected=None)

    def test_wrong_tool_and_schema_drift(self):
        self.check(read_only=False)
        self.check(schema={"type": "object"})
        for name in ("list_customer_inquiry", "delete_inquiries"):
            self.plan["tool"] = name
            self.check(read_only=True)

    def test_input_schema(self):
        for schema in ({"required": ["account"]}, {"properties": {"cursor": {"type": "integer"}}}):
            self.check(policy=ToolPolicy(self.source, schema, max_limit=100), schema=schema)

    def test_access(self):
        for args in ({"limit": True}, {"limit": 101}, {}, {"limit": 10, "cursor": "1"},
                     {"data": {"view_url": "https://other.test"}}, {"channel_id": "other"}):
            self.plan["arguments"] = args
            self.check()

    def test_same_name_other_server_or_tenant(self):
        for key, value in (("endpoint", "https://other.example.test/mcp"), ("company", "b"),
                           ("connection", "other"), ("stream", "other")):
            self.check(source=replace(self.source, **{key: value}))

    def test_wrong_semantics(self):
        self.plan["fields"].update(body="created_at", sender="description", id="subject")
        self.check("REVIEW_REQUIRED", expected=None)
        self.check()

    def test_identity_and_pagination_changes(self):
        self.item["another_id"] = self.item["inquiry_no"]
        self.plan["fields"]["id"] = "another_id"
        self.check("REVIEW_REQUIRED")
        self.plan["fields"]["id"] = "inquiry_no"
        self.plan["cursor_argument"] = "account"
        self.check()

    def test_website_mock(self):
        source = configured_source(dict(company="a", connection="b", stream="c", mock=True, provider="website"))
        page = dict(items=[dict(channel="website", source_id="1", body="test",
                                collected_at="2026-06-10T01:00:00Z")], next_cursor="website:1", has_more=False)
        self.compare(source, page, connector_for(source).event(page["items"][0]))
        page["next_cursor"] = "gmail:1"
        self.compare(source, page, None)

    def compare(self, source, page, event):
        gold = [{k: event["context"][k] for k in ("external_id", "external_sender", "mapped")}] if event else None
        self.check("VALID" if event else "INVALID", source=source, policy=ToolPolicy(source, {}),
                   proposal=json.dumps(asdict(MappingPlan.from_source(source))), schema={}, sample=page,
                   expected=gold, read_only=True)

    def example(self, name):
        row = json.loads((ROOT / f"mcp-{name}.example.json").read_text(encoding="utf8"))[0]
        if "oauth_file" in row:
            row["oauth_file"] = str(Path(row["oauth_file"]).absolute())
        if name == "notion":
            row["arguments"]["data"]["view_url"] = "https://www.notion.so/test"
        return configured_source(row)

    def test_gmail(self):
        from .mcp_gmail import message_event
        source = self.example("gmail")
        msg = dict(id="1", threadId="2", plaintextBody="", subject="Hello", sender="a", date="2026-06-10T01:00:00Z")
        self.compare(source, dict(id="2", messages=[msg]), message_event(connector_for(source), msg))
        self.compare(source, dict(id="3", messages=[msg]), None)

    def test_discord(self):
        source = self.example("discord")
        row = dict(message=dict(id="1", timestamp="2026-06-10T01:00:00Z", author=dict(username="test")),
                   conversation_id="1", body="hello", sender_id="2")
        self.compare(source, dict(items=[row], next_cursor="1", has_more=False), connector_for(source).event(row))

    def test_notion(self):
        from .mcp_notion import map_row
        source = self.example("notion")
        row = {"url": "https://www.notion.so/" + "a"*32, "문의 제목": "Hi", "문의 내용": "test",
               "문의자": "QA", "수정 시각": "2026-06-10T01:00:00Z", "생성 시각": "2026-06-10T01:00:00Z"}
        self.compare(source, dict(results=[row], has_more=False), map_row(connector_for(source), row)[2])

    def test_notion_form_email_keeps_identity(self):
        from .mcp_notion import map_row
        source = self.example("notion")
        row = {"url": "https://www.notion.so/" + "a"*32, "문의 제목": "Hi", "문의 내용": "test",
               "문의자": "홍길동", "수정 시각": "2026-06-10T01:00:00Z", "생성 시각": "2026-06-10T01:00:00Z"}
        connector = connector_for(source)
        legacy = map_row(connector, row)[2]
        self.assertNotIn("notion_form", legacy["context"])
        address = "QA+form@example.com"
        for path in (None, "이메일", "contact.email"):
            with self.subTest(path=path):
                form = {"contact": {"email": address}} if path == "contact.email" else {"이메일": f" {address} "}
                configured = replace(source, notion_email_path=path)
                ident, revision, event = map_row(connector_for(configured), {**row, **form})
                context = event["context"]
                self.assertEqual(context["notion_form"], {"submitted_email": address})
                self.assertEqual(context["external_sender"], "홍길동")
                self.assertEqual(ident, "a"*32)
                self.assertEqual(context["external_id"], ident)
                self.assertEqual(context["mapped"]["conversation_id"], ident)
                self.assertEqual(event["event_id"], legacy["event_id"])
                self.assertEqual(context["mapped"], legacy["context"]["mapped"])
                self.assertEqual(event["raw"], {**row, **form})
                self.assertNotIn(address, repr(revision))
        for bad in (None, "", "  ", 123, ["a@example.com"], "missing@", "a..b@example.com",
                    "a@-bad.com", "a@example.com,b@example.com", "a@example.com\r\nBcc:b@example.com"):
            with self.subTest(bad=bad):
                event = map_row(connector, {**row, "이메일": bad})[2]
                self.assertEqual(event["context"], legacy["context"])

    def test_native_routes_untouched(self):
        from .events import COMPANY
        gmail = replace(self.example("gmail"), company=COMPANY, gmail_label="VOC",
                        gmail_legacy_mailbox="qa@example.test")
        for source in [gmail, self.example("discord-forms")]:
            result = dry_run(source, ToolPolicy(source, {}), json.dumps(asdict(MappingPlan.from_source(source))),
                             {}, schema={})
            self.assertEqual(result.reason, "native_route")

    def test_cursor_contract(self):
        self.page["data"]["new_cursor"] = "c1"
        self.plan["next_cursor_path"] = "data.new_cursor"
        self.check("REVIEW_REQUIRED")
        self.plan["next_cursor_path"] = "data.missing"
        self.check()
        self.plan["next_cursor_path"] = "data.next_cursor"
        source = replace(self.source, initial_cursor="c1")
        self.check(source=source, policy=ToolPolicy(source, self.policy.input_schema, max_limit=100))

    def test_nested_scope_is_fixed(self):
        source = replace(self.source, arguments={"data": {"workspace": "A", "filters": ["inbox"]}})
        self.plan["arguments"] = {"data": {"workspace": "B", "filters": ["inbox"]}}
        self.check(source=source, policy=ToolPolicy(source, {}), schema={})
        self.plan["arguments"] = {"data": {"workspace": "A", "filters": []}}
        self.check(source=source, policy=ToolPolicy(source, {}), schema={})

    def test_result_has_no_reference_to_original_settings(self):
        candidate = self.check("VALID")
        candidate.fields["id"] = "bad"
        candidate.arguments.clear()
        self.assertEqual(self.source.fields["id"], "inquiry_no")
        self.assertEqual(self.source.arguments, {"limit": 50})
        self.check("VALID")
