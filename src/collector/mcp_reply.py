"""Reply-only MCP sessions. Never borrow a collector session or its credentials."""

import base64
import os
import re
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .mcp_client import (MCPContractError, REPLY_TOOLS, connect, listed_tools, tool_payload,
                         validate_arguments, validate_endpoint)


class ReplyOutcomeUnknown(Exception):
    """The write may have reached the server. Do not retry or fall back."""

    def __init__(self, *, provider_message_id=None):
        self.provider_message_id = provider_message_id


@dataclass(frozen=True)
class ReplyGrant:
    """Server-side authorization for one account and tool, never message input."""

    company: str
    provider: str
    connection: str
    endpoint: str = field(repr=False)
    allowed_tool: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class GmailInitialGrant(ReplyGrant):
    recipient: str = field(repr=False)
    ticket_id: str
    event_id: str


def _reply_tool(grant, company, provider, connection):
    if (not isinstance(grant, ReplyGrant)
            or not all(isinstance(v, str) and v.strip() for v in (company, provider, connection))
            or (grant.company, grant.provider, grant.connection) != (company, provider, connection)):
        raise MCPContractError("missing or mismatched MCP reply grant")
    name = REPLY_TOOLS.get(provider)
    if not name or grant.allowed_tool != name:
        raise MCPContractError("MCP reply tool not authorized")
    if not isinstance(grant.token, str) or not grant.token or any(c.isspace() for c in grant.token):
        raise MCPContractError("missing or invalid MCP reply credential")
    if not isinstance(grant.endpoint, str):
        raise MCPContractError("MCP reply endpoint required")
    validate_endpoint(grant.endpoint)
    url = urlsplit(grant.endpoint)
    if (url.scheme != "https"
            or (provider in ("gmail", "notion_gmail") and grant.endpoint != "https://gmailmcp.googleapis.com/mcp/v1")
            or (provider == "discord" and url.hostname in {"gmailmcp.googleapis.com", "mcp.notion.com"})):
        raise MCPContractError("unexpected MCP reply endpoint")
    return name


@asynccontextmanager
async def _reply_session(grant, *, company, provider, connection):
    name = _reply_tool(grant, company, provider, connection)
    options = {}
    if provider == "discord" and (ca := os.getenv("DISCORD_MCP_REPLY_CA_FILE")):
        if grant.endpoint != "https://discord-reply-mcp:8443/mcp":
            raise MCPContractError("unexpected internal Discord endpoint")
        options["tls_context"] = ssl.create_default_context(cafile=ca)
    async with connect(grant.endpoint, token=grant.token, **options) as client:
        # The SDK can repeat tools/call on InputRequiredResult. Writes are single-shot.
        client.input_required_max_rounds = 0
        match = None
        async for tool in listed_tools(client):
            if tool.name != name:
                continue
            if match is not None or not tool.annotations or tool.annotations.read_only_hint is not False:
                raise MCPContractError("ambiguous or undeclared MCP reply tool")
            match = tool
        if match is None:
            raise MCPContractError("MCP reply tool not found")
        yield client, match


async def probe_reply(grant, *, company, provider, connection):
    """Inspect tools/list only. Discovery cannot prove live write permission."""
    async with _reply_session(grant, company=company, provider=provider, connection=connection) as (_, match):
        return match


async def gmail_initial(grant, *, company, connection, ticket_id, event_id, body, files=()):
    """Only a server-bound recipient. No draft, thread, CC or reply parameters."""
    if (not isinstance(grant, GmailInitialGrant)
            or (grant.ticket_id, grant.event_id) != (ticket_id, event_id)
            or not all((ticket_id, event_id))
            or not isinstance(body, str) or not body.strip()
            or not re.fullmatch(r"[^\s@,;<>:\x00-\x1f]+@[^\s@,;<>:\x00-\x1f]+", grant.recipient)
            or grant.recipient.casefold() == connection.casefold()):
        raise MCPContractError("Invalid first email authorization")
    args = {"to": [grant.recipient], "subject": "[Ticats] 접수하신 문의에 대한 답변입니다.", "body": body}
    if files:
        args["attachments"] = _attachments(files)
    result = await _call_reply(grant, company, "notion_gmail", connection, args)
    message, thread = result.get("id"), result.get("threadId")
    def valid(value):
        return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", value)
    if result.get("error") or not valid(message) or not valid(thread):
        raise ReplyOutcomeUnknown(provider_message_id=message if valid(message) else None)
    return message, thread


def _attachments(files):
    return [{"filename": f["filename"], "mimeType": f["content_type"],
             "content": base64.b64encode(f["content"]).decode("ascii")} for f in files]


async def gmail_reply(grant, *, company, connection, message_id, thread_id, body, files=()):
    """Reply once to the original Gmail API message ID, never the RFC Message-ID."""
    if (not isinstance(body, str) or not body.strip()
            or not all(isinstance(v, str) and v and not any(c.isspace() or c in "<>@" for c in v)
                       for v in (message_id, thread_id))):
        raise MCPContractError("invalid Gmail reply target or body")
    arguments = {"messageId": message_id, "body": body, "replyAll": False}
    if files:
        arguments["attachments"] = _attachments(files)
    result = await _call_reply(grant, company, "gmail", connection, arguments)
    sent_id = result.get("id")
    if (not isinstance(sent_id, str) or not sent_id or any(c.isspace() for c in sent_id)
            or sent_id == message_id or result.get("threadId") != thread_id):
        raise ReplyOutcomeUnknown()
    return sent_id


async def discord_reply(grant, *, company, connection, source_company, parent_id, thread_id,
                        requester_id, message_id, ticket_message_id):
    arguments = dict(company_id=company, guild_id=connection, source_company=source_company,
                     parent_id=parent_id, thread_id=thread_id, requester_id=requester_id,
                     message_id=message_id, ticket_message_id=str(ticket_message_id))
    result = await _call_reply(grant, company, "discord", connection, arguments)
    if result == {"status": "rejected"}:
        raise MCPContractError("Discord reply rejected before delivery")
    sent_id = result.get("id")
    if (result.get("status") != "sent" or result.get("thread_id") != thread_id
            or result.get("message_id") != message_id or not isinstance(sent_id, str)
            or not sent_id.isascii() or not sent_id.isdigit() or len(sent_id) > 20
            or not int(message_id) < int(sent_id) < 2**64):
        raise ReplyOutcomeUnknown()
    return sent_id


async def _call_reply(grant, company, provider, connection, arguments):
    attempted = False
    try:
        async with _reply_session(grant, company=company, provider=provider, connection=connection) as (client, tool):
            validate_arguments(tool.input_schema, arguments)
            attempted = True
            return tool_payload(await client.call_tool(tool.name, arguments))
    except Exception:
        # The transport can also fail during session teardown after tools/call.
        if attempted:
            raise ReplyOutcomeUnknown() from None
        raise MCPContractError("MCP reply unavailable") from None
