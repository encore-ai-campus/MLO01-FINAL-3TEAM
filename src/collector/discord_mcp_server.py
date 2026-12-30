"""Separate Discord MCP servers for collection and private form replies."""

import asyncio
import base64
import hmac
import io
import os
from pathlib import Path
from typing import Any
from uuid import UUID

import discord
import httpx2
from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from .events import COMPANY, TEAM_DISCORD_CHANNEL as PARENT, TEAM_DISCORD_GUILD as GUILD
from .sources import human_message


def snowflake(value: str) -> int:
    if (not isinstance(value, str) or not value.isascii() or not value.isdigit()
            or len(value) > 20 or value.startswith("0") or int(value) >= 2**64):
        raise ValueError("Invalid Discord ID")
    return int(value)


class DiscordReader:
    """Keep the bot credential and allowed channel outside the MCP tool arguments."""

    def __init__(self, guild_id: str, channel_id: str, token: str, prefix: str = ""):
        snowflake(guild_id)
        snowflake(channel_id)
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Invalid Discord bot credential")
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.prefix = prefix
        self._headers = {
            "Authorization": "Bot " + token,
            "User-Agent": "DiscordBot (https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM, 1.0)",
        }

    async def _get(self, http, suffix="", params=None):
        url = f"https://discord.com/api/v10/channels/{self.channel_id}{suffix}"
        try:
            response = await http.get(url, params=params)
            if response.status_code == 200:
                return response.json()
            if response.status_code == 404 and suffix.startswith("/messages/"):
                return None  # Deleted reply parent. Do not swallow channel or permission failures.
        except (httpx2.HTTPError, ValueError):
            raise RuntimeError("Discord request failed") from None
        raise RuntimeError(f"Discord returned HTTP {response.status_code}")

    async def _reply_root(self, http, row, parents, roots):
        """Follow only same-author replies inside this channel, including across pages."""
        author = row["author"]["id"]
        current = row
        chain = []
        while current["id"] not in roots:
            mid = current["id"]
            chain.append(mid)
            ref = current.get("message_reference") or {}
            parent_id = ref.get("message_id")
            if (current.get("type") != 19 or not parent_id
                    or ref.get("channel_id", self.channel_id) != self.channel_id
                    or ref.get("guild_id", self.guild_id) != self.guild_id):
                break
            # Discord IDs increase with creation time. Reject loops and forward references.
            if snowflake(parent_id) >= snowflake(mid):
                raise RuntimeError("Invalid Discord reply chain")
            if parent_id not in parents:
                parents[parent_id] = await self._get(http, "/messages/" + parent_id)
            parent = parents[parent_id]
            if parent is None:
                break
            if (parent.get("id") != parent_id or parent.get("channel_id") != self.channel_id
                    or parent.get("guild_id", self.guild_id) != self.guild_id):
                raise RuntimeError("Unexpected Discord reply scope")
            if (not human_message(parent) or parent["author"]["id"] != author
                    or (self.prefix and not parent.get("content", "").startswith(self.prefix))):
                break
            current = parent
        root = roots.get(current["id"], current["id"])
        for mid in chain:
            roots[mid] = root
        return root

    async def _items(self, http, rows):
        parents = {row["id"]: row for row in rows}
        roots = {}
        items = []
        for row in rows:
            if not human_message(row):
                continue
            content = row.get("content")
            if not isinstance(content, str):
                raise RuntimeError("Missing Discord message content")
            # Check for redaction before a prefix filter can silently advance the cursor.
            if not content.strip() and not row.get("attachments"):
                raise RuntimeError("Empty Discord content; check message content intent")
            if self.prefix and not content.startswith(self.prefix):
                continue
            if not content.strip():
                content = "첨부파일만 있음"
            items.append({
                "message": row,
                "body": content,
                "sender_id": row["author"]["id"],
                "conversation_id": await self._reply_root(http, row, parents, roots),
            })
        return items

    async def page(self, cursor: str | None, limit: int) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Discord page size must be between 1 and 100")
        after = snowflake(cursor) if cursor is not None else 0
        async with httpx2.AsyncClient(headers=self._headers, timeout=10, trust_env=False,
                                      follow_redirects=False) as http:
            channel = await self._get(http)
            if (not isinstance(channel, dict) or channel.get("guild_id") != self.guild_id
                    or channel.get("id") != self.channel_id or channel.get("type") != 0):
                raise RuntimeError("Discord text channel does not match the configured server")
            rows = await self._get(http, "/messages", {"after": str(after), "limit": limit})
            if not isinstance(rows, list) or len(rows) > limit:
                raise RuntimeError("Invalid Discord history page")
            for row in rows:
                if (not isinstance(row, dict) or row.get("channel_id") != self.channel_id
                        or row.get("guild_id", self.guild_id) != self.guild_id
                        or snowflake(row.get("id")) <= after):
                    raise RuntimeError("Unexpected Discord message scope or position")
            rows.sort(key=lambda row: int(row["id"]))
            if len({row["id"] for row in rows}) != len(rows):
                raise RuntimeError("Duplicate Discord history entry")
            items = await self._items(http, rows)
            return {"items": items, "next_cursor": rows[-1]["id"] if rows else cursor,
                    "has_more": len(rows) == limit}


CHANGE_URI = "voc://discord/messages"


def create_server(reader: DiscordReader, bus=None) -> MCPServer:
    server = MCPServer("Ticketz Discord", subscriptions=bus or False)
    if bus is not None:
        @server.resource(CHANGE_URI)
        def messages() -> str:
            return "Use list_voc_messages to retrieve changes."

    @server.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=True)
    async def list_voc_messages(cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Read user messages after a Discord message ID from the configured text channel."""
        return await reader.page(cursor, limit)

    return server


async def _check_thread(forms, thread, root, requester, message):
    http = forms.client.http
    room = snowflake(thread)
    channel = await http.get_channel(room)
    if (channel.get("id") != thread or channel.get("type") != 12
            or channel.get("guild_id") != GUILD or channel.get("parent_id") != PARENT
            or channel.get("thread_metadata", {}).get("archived")
            or channel.get("thread_metadata", {}).get("locked")):
        return False
    member = await http.get_thread_member(room, snowflake(requester))
    if member.get("id") != thread or member.get("user_id") != requester:
        return False
    for ident in dict.fromkeys((root, message)):
        row = await http.get_message(room, snowflake(ident))
        author = row.get("author") or {}
        if (row.get("id") != ident or row.get("channel_id") != thread
                or row.get("guild_id", GUILD) != GUILD or row.get("webhook_id")):
            return False
        if ident == root:
            # The bot posts the form on behalf of the registered requester.
            if (author.get("id") != str(forms.client.user.id) or author.get("bot") is not True
                    or row.get("type", 0) != 0):
                return False
        elif not human_message(row) or author.get("id") != requester:
            return False
    return True


def create_reply_server(forms, company_id):
    """Private, single-company write server. Never mount on the collection listener."""
    if forms.guild_id != GUILD or str(forms.parent_id) != PARENT:
        raise ValueError("Unexpected Discord form scope")
    tenant = str(UUID(str(company_id)))
    server = MCPServer("Ticats Discord replies")

    @server.tool(annotations=ToolAnnotations(read_only_hint=False), structured_output=True)
    async def send_voc_reply(ticket_message_id: str, company_id: str, source_company: str,
                             guild_id: str, parent_id: str, thread_id: str, requester_id: str,
                             message_id: str) -> dict[str, str]:
        """Reply to a registered inquiry using the approved ticket message stored in PostgreSQL."""
        denied = {"status": "rejected"}
        scope = (source_company, guild_id, parent_id, thread_id)
        binding = forms.threads.get(thread_id)
        if (company_id != tenant or scope[:3] != (COMPANY, GUILD, PARENT)
                or not binding or binding[1] != requester_id or thread_id == parent_id):
            return denied
        root = binding[0]
        try:
            ident = UUID(ticket_message_id)
            if snowflake(message_id) < snowflake(root):
                return denied
            target = await asyncio.to_thread(forms.store.discord_reply, ident, tenant, scope,
                                              root, requester_id, message_id)
            if not target or not target[0].strip() or len(target[0]) > 2000:
                return denied
            if not await _check_thread(forms, thread_id, root, requester_id, message_id):
                return denied
            if forms.threads.get(thread_id) != binding:
                return denied
        except (ValueError, discord.HTTPException, discord.RateLimited, TimeoutError):
            return denied

        body, attachments = target
        files = [discord.File(io.BytesIO(content), filename=name) for name, _, content in attachments]
        reference = {"message_id": message_id, "channel_id": thread_id, "fail_if_not_exists": True}
        nonce = base64.urlsafe_b64encode(ident.bytes).decode("ascii").rstrip("=")
        with discord.http.handle_message_parameters(
            content=body, message_reference=reference, allowed_mentions=discord.AllowedMentions.none(),
            nonce=nonce, files=files or discord.utils.MISSING,
        ) as params:
            sent = await forms.client.http.send_message(int(thread_id), params=params)
        if (sent.get("channel_id") != thread_id or sent.get("guild_id", GUILD) != GUILD
                or (sent.get("author") or {}).get("id") != str(forms.client.user.id)
                or (sent.get("message_reference") or {}).get("message_id") != message_id
                or snowflake(sent.get("id")) <= int(message_id)):
            return {"status": "unknown"}
        return {"status": "sent", "id": sent["id"], "thread_id": thread_id, "message_id": message_id}

    return server


def reply_app(forms, company_id, token):
    """Dedicated loopback listener behind the deployment's HTTPS endpoint."""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import Response

    if not token or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("Discord MCP reply token required")
    app = create_reply_server(forms, company_id).streamable_http_app(stateless_http=True, json_response=True)

    async def authorize(request, call_next):
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), b"Bearer " + token.encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=authorize)
    return app


async def fallback_signals(bus, ready):
    """Keep REST collection moving while Discord reconnects or resumes."""
    from mcp.server.subscriptions import ResourceUpdated
    while True:
        await asyncio.sleep(10)
        if not ready.is_set():
            await bus.publish(ResourceUpdated(CHANGE_URI))


async def serve(reader, token):
    from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated

    enabled = os.getenv("DISCORD_MCP_GATEWAY") == "1"
    bus = InMemorySubscriptionBus() if enabled else None
    server = create_server(reader, bus)

    ready = asyncio.Event()

    async def gateway():
        intents = discord.Intents.none()
        intents.guilds = intents.guild_messages = True
        async with discord.Client(intents=intents) as bot:
            @bot.event
            async def on_message(message):
                if (str(message.channel.id) == reader.channel_id and message.guild
                        and str(message.guild.id) == reader.guild_id and not message.author.bot):
                    await bus.publish(ResourceUpdated(CHANGE_URI))

            @bot.event
            async def on_disconnect():
                ready.clear()

            @bot.event
            async def on_ready():
                ready.set()
                await bus.publish(ResourceUpdated(CHANGE_URI))

            @bot.event
            async def on_resumed():
                ready.set()
                await bus.publish(ResourceUpdated(CHANGE_URI))

            try:
                await bot.start(token, reconnect=True)
            except discord.DiscordException as error:
                print(f"Discord Gateway unavailable: {type(error).__name__}", flush=True)
            finally:
                ready.clear()

    async with asyncio.TaskGroup() as tasks:
        listeners = []
        if enabled:
            listeners = [tasks.create_task(gateway()), tasks.create_task(fallback_signals(bus, ready))]
        try:
            await server.run_streamable_http_async(
                host="127.0.0.1", port=18767, stateless_http=True, json_response=not enabled,
            )
        finally:
            for listener in listeners:
                listener.cancel()


def main():
    token = Path("/run/secrets/discord_token").read_text(encoding="utf-8").strip()
    reader = DiscordReader(
        os.environ["DISCORD_GUILD_ID"], os.environ["DISCORD_CHANNEL_ID"],
        token,
        os.environ.get("DISCORD_VOC_PREFIX", ""),
    )
    from .events import TEAM_DISCORD_CHANNEL
    if reader.channel_id == TEAM_DISCORD_CHANNEL:
        raise ValueError("Use DISCORD_FORM_MCP=1 on the discord service for the team inquiry channel")
    asyncio.run(serve(reader, token))


if __name__ == "__main__":
    main()
