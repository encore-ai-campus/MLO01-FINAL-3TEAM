"""Team Discord form replies. Keep the original native identity and per-thread cursors."""
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from mcp.server import MCPServer
from mcp.server.subscriptions import ResourceUpdated
from mcp.types import ToolAnnotations

from .discord_forms import form_reply
from .discord_mcp_server import snowflake
from .events import COMPANY, TEAM_DISCORD_CHANNEL as PARENT, TEAM_DISCORD_GUILD as GUILD, status
from .mcp_client import MCPContractError, call_tool, discover_tool
from .spool import Checkpoint, Scope


URI = "voc://discord/form-replies"
FIELDS = {"id": "id", "body": "content", "sender": "author.id"}


def validate_source(s):
    if (s.provider != "discord" or s.tool != "list_voc_thread_messages"
            or s.company != COMPANY or s.connection_type != "DIRECT" or s.mock
            or s.endpoint != "http://127.0.0.1:18767/mcp" or s.change_uri != URI
            or s.fields != FIELDS or s.arguments or s.cursor_argument or s.initial_cursor):
        raise MCPContractError("Use the native team Discord form configuration")


async def notify(bus):
    await bus.publish(ResourceUpdated(URI))


def create_form_server(forms, bus):
    if forms.guild_id != GUILD or str(forms.parent_id) != PARENT:
        raise ValueError("Unexpected form scope")
    server = MCPServer("Ticketz private inquiries", subscriptions=bus)

    @server.resource(URI)
    def changes() -> str:
        return "Registered inquiry replies changed"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=True)
    async def list_voc_thread_messages(thread_id: str, cursor: str) -> dict[str, Any]:
        binding = forms.threads.get(thread_id)
        after = snowflake(cursor)
        if not binding or after < snowflake(binding[0]):
            raise ValueError("Unregistered inquiry or invalid cursor")
        rows = await forms.client.http.logs_from(snowflake(thread_id), 100, after=after)
        if (forms.threads.get(thread_id) != binding or not isinstance(rows, list) or len(rows) > 100):
            raise ValueError("Invalid Discord history")
        items = []
        for row in sorted(rows, key=lambda m: snowflake(m["id"])):
            if (row.get("channel_id") != thread_id or row.get("guild_id", GUILD) != GUILD
                    or snowflake(row["id"]) <= after):
                raise ValueError("Unexpected Discord history scope or order")
            after = int(row["id"])
            author = row.get("author") or {}
            if (author.get("id") == binding[1] and not author.get("bot") and not row.get("webhook_id")
                    and row.get("type", 0) in (0, 19) and not (row.get("content") or "").strip()
                    and not row.get("attachments")):
                raise ValueError("Missing Discord message content")
            if forms.followup(row, row, "discord_history", thread_id):
                items.append(row)
        return dict(company=COMPANY, guild=GUILD, parent=PARENT, thread=thread_id,
                    channel_name=forms.parent.name, items=items, next_cursor=str(after), has_more=len(rows) == 100)

    return server


async def serve_forms(forms, bus):
    server = create_form_server(forms, bus)

    async def monitor():
        while True:
            if forms.client.is_ready():
                status("discord", "ready", channel_id=PARENT, forms=True)
            else:
                await notify(bus)
            await asyncio.sleep(15)

    async with asyncio.TaskGroup() as tasks:
        monitor_task = tasks.create_task(monitor())
        try:
            await server.run_streamable_http_async(
                host="127.0.0.1", port=18767, stateless_http=True, json_response=False)
        finally:
            monitor_task.cancel()


async def _collect(store, client, tool, room, binding, repair):
    scope = Scope(COMPANY, "discord", GUILD, room)
    root = snowflake(binding[0])
    state = await asyncio.to_thread(store.initialize, scope, Checkpoint(str(root)))
    position = snowflake(state.position)
    if repair:
        recent = discord.utils.time_snowflake(datetime.now(timezone.utc) - timedelta(hours=1))
        position = max(root, recent)
    count = 0
    for _ in range(1000):
        page = await call_tool(client, tool, {"thread_id": room, "cursor": str(position)})
        if ((page.get("company"), page.get("guild"), page.get("parent"), page.get("thread"))
                != (COMPANY, GUILD, PARENT, room) or type(page.get("has_more")) is not bool
                or not isinstance(page.get("items"), list) or len(page["items"]) > 100):
            raise MCPContractError("Invalid form response")
        end = snowflake(page["next_cursor"])
        if end < position or (end == position and (page["has_more"] or page["items"])):
            raise MCPContractError("Invalid thread cursor")
        events = []
        previous = position
        for row in page["items"]:
            ident = snowflake(row["id"])
            event = form_reply(GUILD, PARENT, binding, row, row, "discord_history", room, page["channel_name"])
            if not event or row.get("guild_id", GUILD) != GUILD or not previous < ident <= end:
                raise MCPContractError("Invalid form reply")
            previous = ident
            if not repair or not await asyncio.to_thread(store.contains, event["event_id"]):
                events.append(event)
        advance = Checkpoint(str(end)) if not repair and end > position else None
        if events or advance:
            if not await asyncio.to_thread(store.save_page, scope, state, events, advance=advance):
                raise MCPContractError("Concurrent Discord form update")
            count += len(events)
        if not page["has_more"]:
            return count
        state = advance or state
        position = end
    raise MCPContractError("Thread history budget exceeded")


async def sync_threads(source, store, client, *, repair=False):
    validate_source(source)
    tool = await discover_tool(client, source.tool)
    if not tool.annotations or tool.annotations.read_only_hint is not True:
        raise MCPContractError("Expected a read-only form tool")
    threads = await asyncio.to_thread(store.discord_form_threads, COMPANY, GUILD, PARENT)
    total = failures = 0
    for room, root, owner, category in threads:
        try:
            total += await _collect(store, client, tool, room, (root, owner, category), repair)
        except (MCPContractError, ValueError, KeyError, TypeError):
            # A deleted or inaccessible thread must not block other inquiries.
            failures += 1
    if failures:
        raise MCPContractError(f"Discord form histories unavailable: {failures}")
    return total
