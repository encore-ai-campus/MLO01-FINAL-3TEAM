"""Offline MCP reply execution, discovery and isolation from collection."""

from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from . import mcp_client, mcp_reply
from .discord_mcp_server import COMPANY, GUILD, PARENT, create_reply_server, reply_app
from .mcp_client import MCPContractError, call_tool, discover_tool
from .mcp_profiles import provider_endpoint
from .mcp_reply import ReplyGrant, ReplyOutcomeUnknown, gmail_reply, probe_reply


GMAIL = ReplyGrant("tenant", "gmail", "account", "https://gmailmcp.googleapis.com/mcp/v1",
                   "reply", "fixture-secret")
DISCORD = ReplyGrant("tenant", "discord", "guild", "https://bot.example.test/mcp",
                     "send_voc_reply", "fixture-secret")
INITIAL = replace(GMAIL, provider="notion_gmail", allowed_tool="send_message")


def probe(grant):
    return probe_reply(grant, company=grant.company, provider=grant.provider, connection=grant.connection)


class GmailExecution(unittest.IsolatedAsyncioTestCase):
    async def test_first_email_requires_bound_grant_and_complete_receipt(self):
        grant = mcp_reply.GmailInitialGrant("tenant", "notion_gmail", "support@example.test", GMAIL.endpoint,
                                            "send_message", "fixture", "user@example.test", "t", "e")
        target = dict(company="tenant", connection=grant.connection, ticket_id="t", event_id="e",
                      body="배송 확인")
        with patch.object(mcp_reply, "connect") as connect:
            for change in (dict(ticket_id="other"), dict(event_id="other"),
                           dict(company="other")):
                with self.assertRaises(MCPContractError):
                    await mcp_reply.gmail_initial(grant, **{**target, **change})
            connect.assert_not_called()
            client = AsyncMock()
            connect.return_value.__aenter__.return_value = client
            tool = SimpleNamespace(name="reply", annotations=ToolAnnotations(read_only_hint=False), input_schema={})
            client.list_tools.return_value = SimpleNamespace(tools=[tool], next_cursor=None)
            with self.assertRaises(MCPContractError):
                await mcp_reply.gmail_initial(grant, **target)
            client.call_tool.assert_not_awaited()
            tool.name = "send_message"
            for result, expected in ((SimpleNamespace(is_error=False, structured_content={"id": "partial"}), "partial"),
                                     (TimeoutError(), None)):
                client.call_tool.reset_mock()
                client.call_tool.side_effect = [result]
                with self.assertRaises(ReplyOutcomeUnknown) as error:
                    await mcp_reply.gmail_initial(grant, **target)
                self.assertEqual(error.exception.provider_message_id, expected)
                client.call_tool.assert_awaited_once()

    def send(self, grant=GMAIL, **overrides):
        target = dict(company="tenant", connection="account", message_id="original-9",
                      thread_id="thread-7", body="확인 부탁드립니다.")
        return gmail_reply(grant, **{**target, **overrides})

    async def test_reply_only_to_original_message_with_attachment(self):
        server = MCPServer("gmail-fixture")
        calls = []

        @server.tool(annotations=ToolAnnotations(read_only_hint=False), structured_output=True)
        def reply(messageId: str, body: str, replyAll: bool, attachments: list[dict]) -> dict[str, str]:
            calls.append((messageId, body, replyAll, attachments))
            return {"id": "sent-1", "threadId": "thread-7"}

        with patch.object(mcp_client, "streamable_http_client", return_value=server) as transport:
            sent = await self.send(files=[dict(filename="확인.txt", content_type="text/plain", content=b"abc")])
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(transport.call_args.args, (GMAIL.endpoint,))
        self.assertEqual(sent, "sent-1")
        self.assertEqual(calls, [("original-9", "확인 부탁드립니다.", False, [
            {"filename": "확인.txt", "mimeType": "text/plain", "content": "YWJj"},
        ])])

    async def test_reject_before_write(self):
        with patch.object(mcp_reply, "connect") as connect:
            for change in (dict(message_id=""), dict(message_id="<rfc@example.test>"),
                           dict(thread_id=""), dict(body=" "), dict(company="other"),
                           dict(grant=replace(GMAIL, endpoint=provider_endpoint("gmail", None)))):
                with self.subTest(change=change), self.assertRaises(MCPContractError):
                    await self.send(**change)
            connect.assert_not_called()
            client = AsyncMock()
            connect.return_value.__aenter__.return_value = client
            tool = SimpleNamespace(name="reply", annotations=ToolAnnotations(read_only_hint=False),
                                   input_schema={"required": ["unexpected"]})
            client.list_tools.return_value = SimpleNamespace(tools=[tool], next_cursor=None)
            with self.assertRaises(MCPContractError):
                await self.send()
            client.call_tool.assert_not_awaited()

    async def test_uncertain_results_never_retry(self):
        with patch.object(mcp_reply, "connect") as connect:
            client = AsyncMock()
            connect.return_value.__aenter__.return_value = client
            tool = SimpleNamespace(name="reply", annotations=ToolAnnotations(read_only_hint=False), input_schema={})
            client.list_tools.return_value = SimpleNamespace(tools=[tool], next_cursor=None)
            for result in ({"id": "sent", "threadId": "other"}, {"threadId": "thread-7"},
                           {"id": "original-9", "threadId": "thread-7"}, None, TimeoutError()):
                client.call_tool.reset_mock()
                client.call_tool.side_effect = [result if isinstance(result, Exception) else
                                                SimpleNamespace(is_error=result is None, structured_content=result)]
                with self.assertRaises(ReplyOutcomeUnknown):
                    await self.send()
                self.assertEqual(client.input_required_max_rounds, 0)
                client.call_tool.assert_awaited_once_with("reply", {
                    "messageId": "original-9", "body": "확인 부탁드립니다.", "replyAll": False,
                })


class DiscordExecution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.company = str(uuid4())
        self.http = AsyncMock()
        self.http.get_channel.return_value = dict(id="101", type=12, guild_id=GUILD, parent_id=PARENT)
        self.http.get_thread_member.return_value = dict(id="101", user_id="2002")
        self.rows = {
            1001: dict(id="1001", channel_id="101", author={"id": "9", "bot": True}),
            1002: dict(id="1002", channel_id="101", author={"id": "2002"}),
        }
        self.http.get_message.side_effect = lambda room, ident: self.rows[ident]
        self.http.send_message.return_value = dict(id="1003", channel_id="101", author={"id": "9"},
                                                   message_reference={"message_id": "1002"})
        self.forms = Mock(guild_id=GUILD, parent_id=PARENT, threads={"101": ("1001", "2002", None)})
        self.forms.client.user.id = 9
        self.forms.client.http = self.http
        self.forms.store.discord_reply.return_value = ("확인했습니다 @everyone", [])
        self.args = dict(ticket_message_id=str(uuid4()), company_id=self.company, source_company=COMPANY,
                         guild_id=GUILD, parent_id=PARENT, thread_id="101", requester_id="2002", message_id="1002")
        self.server = create_reply_server(self.forms, self.company)

    async def test_authenticated_reply_to_customer_followup(self):
        app = reply_app(self.forms, self.company, DISCORD.token)
        grant = replace(DISCORD, company=self.company, connection=GUILD, endpoint="https://127.0.0.1:18769/mcp")
        client = httpx2.AsyncClient
        async with app.router.lifespan_context(app):
            async with client(transport=httpx2.ASGITransport(app=app)) as http:
                self.assertEqual((await http.post(grant.endpoint)).status_code, 401)
            with patch.object(mcp_client.httpx2, "AsyncClient",
                              side_effect=lambda **kw: client(transport=httpx2.ASGITransport(app=app), **kw)):
                result = await mcp_reply.discord_reply(
                    grant, company=self.company, connection=GUILD, source_company=COMPANY, parent_id=PARENT,
                    thread_id="101", requester_id="2002", message_id="1002", ticket_message_id=self.args["ticket_message_id"],
                )
        self.assertEqual(result, "1003")
        self.http.send_message.assert_awaited_once()
        args = self.http.send_message.await_args
        self.assertEqual(args.args, (101,))
        payload = args.kwargs["params"].payload
        self.assertEqual(payload["content"], "확인했습니다 @everyone")
        self.assertEqual(payload["message_reference"], dict(channel_id="101", message_id="1002", fail_if_not_exists=True))
        self.assertEqual(payload["allowed_mentions"]["parse"], [])
        self.assertTrue(payload["enforce_nonce"])

    async def test_wrong_scope_registration_or_message_never_sends(self):
        async with Client(self.server) as client:
            self.assertEqual([t.name for t in (await client.list_tools()).tools], ["send_voc_reply"])

            async def denied(**changes):
                result = await client.call_tool("send_voc_reply", {**self.args, **changes})
                self.assertEqual(result.structured_content, {"status": "rejected"})

            for field in ("company_id", "source_company", "guild_id", "parent_id", "thread_id", "requester_id"):
                with self.subTest(field=field):
                    await denied(**{field: "999"})
            await denied(message_id="1000")
            self.forms.store.discord_reply.assert_not_called()
            with patch.object(self.forms.store, "discord_reply", return_value=None):
                await denied(message_id="7777")
            self.http.get_channel.assert_not_awaited()
            for changes in (dict(type=11), dict(guild_id="999"), dict(parent_id="999"), dict(id="999"),
                            dict(thread_metadata={"archived": True})):
                with self.subTest(changes=changes), patch.dict(self.http.get_channel.return_value, changes):
                    await denied()
            with patch.dict(self.http.get_thread_member.return_value, user_id="999"):
                await denied()
            for ident, changes in ((1001, dict(author={"bot": True, "id": "8"})), (1002, dict(id="999")),
                                   (1002, dict(channel_id="999")), (1002, dict(author={"id": "999"})),
                                   (1002, dict(webhook_id="999")), (1002, dict(author={"id": "2002", "bot": True}))):
                with self.subTest(ident=ident, changes=changes), patch.dict(self.rows[ident], changes):
                    await denied()
            self.http.send_message.assert_not_awaited()

    async def test_unconfirmed_delivery_does_not_retry(self):
        grant = replace(DISCORD, company=self.company, connection=GUILD)
        self.http.send_message.return_value["channel_id"] = "999"
        with patch.object(mcp_client, "streamable_http_client", return_value=self.server):
            with self.assertRaises(ReplyOutcomeUnknown):
                await mcp_reply.discord_reply(
                    grant, company=self.company, connection=GUILD, source_company=COMPANY, parent_id=PARENT,
                    thread_id="101", requester_id="2002", message_id="1002", ticket_message_id=self.args["ticket_message_id"],
                )
        self.http.send_message.assert_awaited_once()


class ReplyDiscovery(unittest.IsolatedAsyncioTestCase):
    async def test_reply_connections_use_only_tools_list(self):
        self.assertEqual(provider_endpoint("gmail", None), "https://gmailmcp.googleapis.com/mcp/v1self")
        with self.assertRaises(MCPContractError):
            provider_endpoint("gmail", GMAIL.endpoint)
        for grant in (GMAIL, DISCORD, INITIAL):
            server = MCPServer("offline")
            invoked = Mock()

            @server.tool(name=grant.allowed_tool, annotations=ToolAnnotations(read_only_hint=False))
            def reply(body: str) -> str:
                invoked(body)
                return "unexpected"

            # Replace the HTTP transport, keeping the real session and tools/list protocol.
            with self.subTest(provider=grant.provider), patch.object(
                mcp_client, "streamable_http_client", return_value=server,
            ) as transport:
                tool = await probe(grant)
                self.assertEqual(tool.name, grant.allowed_tool)
                self.assertEqual(transport.call_args.args, (grant.endpoint,))
                http = transport.call_args.kwargs["http_client"]
                self.assertEqual(http.headers["Authorization"], "Bearer fixture-secret")
                self.assertTrue(http.is_closed)
                self.assertNotIn(grant.token, repr(grant))
                invoked.assert_not_called()

    async def test_collection_rejects_reply_tools_even_if_mislabeled(self):
        client = AsyncMock()
        for name, hint in (("reply", True), ("send_voc_reply", False), ("notion-create-comment", None),
                           ("send_message", True), ("other_write", False)):
            tool = SimpleNamespace(name=name, input_schema={},
                                   annotations=None if hint is None else ToolAnnotations(read_only_hint=hint))
            client.list_tools.return_value = SimpleNamespace(tools=[tool], next_cursor=None)
            with self.subTest(name=name), self.assertRaises(MCPContractError):
                await discover_tool(client, name)
            with self.assertRaises(MCPContractError):
                await call_tool(client, tool, {})
        client.call_tool.assert_not_awaited()

    async def test_refuse_before_connecting(self):
        with patch.object(mcp_reply, "connect") as connect:
            for grant in (None, replace(GMAIL, company="foreign"), replace(GMAIL, connection="other"),
                          replace(GMAIL, provider="notion"), replace(GMAIL, token=""),
                          replace(GMAIL, allowed_tool="send"), replace(GMAIL, allowed_tool="send_voc_reply"),
                          replace(GMAIL, endpoint=provider_endpoint("gmail", None)),
                          replace(GMAIL, endpoint="https://other.example.test/mcp/v1")):
                with self.subTest(grant=grant), self.assertRaises(MCPContractError):
                    await probe_reply(grant, company="tenant", provider="gmail", connection="account")
            for grant in (replace(DISCORD, endpoint="http://127.0.0.1:8000/mcp"),
                          replace(DISCORD, endpoint=GMAIL.endpoint),
                          replace(INITIAL, endpoint=DISCORD.endpoint), replace(GMAIL, provider="unknown")):
                with self.assertRaises(MCPContractError):
                    await probe(grant)
            connect.assert_not_called()

    async def test_paginated_discovery_fails_closed(self):
        def page(name, hint=False, cursor=None):
            tool = SimpleNamespace(name=name, annotations=None if hint is None else ToolAnnotations(read_only_hint=hint))
            return SimpleNamespace(tools=[tool], next_cursor=cursor)

        with patch.object(mcp_reply, "connect") as connect:
            client = AsyncMock()
            connect.return_value.__aenter__.return_value = client
            client.list_tools.side_effect = [page("send", cursor="next"), page("reply")]
            self.assertEqual((await probe(GMAIL)).name, "reply")
            for pages in ([page("send")], [page("reply", True)], [page("reply", None)],
                          [page("reply", cursor="next"), page("reply")],
                          [page("reply", cursor="next"), page("other", cursor="next")]):
                client.list_tools.side_effect = pages
                with self.assertRaises(MCPContractError):
                    await probe(GMAIL)
            for error in (TimeoutError, PermissionError):
                client.list_tools.side_effect = error
                with self.assertRaises(error):
                    await probe(GMAIL)
            client.call_tool.assert_not_awaited()
