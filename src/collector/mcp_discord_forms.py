"""Native Discord form intake and reply collection over the shared MCP client."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import discord
from mcp.server import MCPServer
from mcp.server.subscriptions import ResourceUpdated
from mcp.types import ToolAnnotations

from .discord_forms import form_reply
from .discord_mcp_server import snowflake
from .events import COMPANY, TEAM_DISCORD_CHANNEL as PARENT, TEAM_DISCORD_GUILD as GUILD, event_id, status
from .mcp_control import StreamStore
from .mcp_client import MCPContractError, call_tool, discover_tool
from .mcp_audit import RangeUnavailable, run_window
from .spool import Checkpoint, Scope


URI = "voc://discord/form-replies"
FIELDS = {"id": "id", "body": "content", "sender": "author.id"}


def validate_source(s):
    if (s.provider != "discord" or s.tool != "list_voc_thread_messages"
            or s.company != COMPANY or s.connection_type != "DIRECT" or s.mock
            or s.endpoint != "http://127.0.0.1:18767/mcp" or s.change_uri != URI
            or s.fields != FIELDS or s.arguments or s.cursor_argument or s.initial_cursor):
        raise MCPContractError("Use the native team Discord form configuration")


ROOT_TOOL = "list_voc_form_intakes"
PAGE = 8
TEAM = (COMPANY, GUILD, PARENT)


def validate_root(event, bot):
    context, raw = event["context"], event["raw"]
    root = event["source_message_id"]
    author = raw.get("author") or {}
    for value in (root, context["channel_id"], context["form_requester"], bot):
        snowflake(value)
    if ((event["company_id"], event["connection_id"], context["form_parent"]) != TEAM
            or event["channel"] != "discord" or event["origin"] != "discord_history"
            or event["event_id"] != event_id(COMPANY, "discord", GUILD, root)
            or context["form_root"] != root or context["is_thread"] is not True
            or not context["form_title"].strip() or not context["form_requester_name"].strip()
            or raw.get("id") != root or raw.get("channel_id") != context["channel_id"]
            or raw.get("guild_id", GUILD) != GUILD or raw.get("webhook_id")
            or author.get("bot") is not True or author.get("id") != bot
            or raw.get("type", 0) != 0 or not raw.get("content", "").strip()):
        raise MCPContractError("Invalid Discord form registration")


async def notify(bus):
    await bus.publish(ResourceUpdated(URI))


def create_form_server(forms, bus):
    if forms.guild_id != GUILD or str(forms.parent_id) != PARENT:
        raise ValueError("Unexpected form scope")
    server = MCPServer("Ticketz private inquiries", subscriptions=bus)

    # Pace every Discord history page, including long backfills. Never hold this
    # lock during provider I/O or while reading the PostgreSQL intake.
    pace = asyncio.Lock()
    next_call = 0.0

    @server.resource(URI)
    def changes() -> str:
        return "Registered inquiries or replies changed"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=True)
    async def list_voc_form_intakes() -> dict[str, Any]:
        rows = await asyncio.to_thread(forms.store.pending_forms, *TEAM, PAGE + 1)
        bot = str(forms.client.user.id)
        for event in rows[:PAGE]:
            validate_root(event, bot)
        return dict(company=COMPANY, guild=GUILD, parent=PARENT, bot=bot,
                    items=rows[:PAGE], has_more=len(rows) > PAGE)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=True)
    async def list_voc_thread_messages(thread_id: str, cursor: str) -> dict[str, Any]:
        nonlocal next_call
        binding = forms.threads.get(thread_id)
        after = snowflake(cursor)
        if not binding or after < snowflake(binding[0]):
            raise ValueError("Unregistered inquiry or invalid cursor")
        clock = asyncio.get_running_loop().time
        async with pace:
            await asyncio.sleep(max(0, next_call - clock()))
            next_call = clock() + .1
        try:
            async with asyncio.timeout(5):
                rows = await forms.client.http.logs_from(snowflake(thread_id), 100, after=after)
        except (discord.RateLimited, discord.HTTPException, TimeoutError) as error:
            limited = isinstance(error, discord.RateLimited) or getattr(error, "status", None) == 429
            return dict(error="rate_limit" if limited else "history_unavailable",
                        retry_after=int(getattr(error, "retry_after", 30)) + 1)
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
        replies = None
        if company_id := os.getenv("DISCORD_MCP_REPLY_COMPANY_ID"):
            import uvicorn
            from .discord_mcp_server import reply_app
            token = Path("/run/secrets/discord_mcp_reply_token").read_text(encoding="utf-8").strip()
            app = reply_app(forms, company_id, token)
            replies = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18769))
            tasks.create_task(replies.serve())
        try:
            await server.run_streamable_http_async(
                host="127.0.0.1", port=18767, stateless_http=True, json_response=False)
        finally:
            monitor_task.cancel()
            if replies:
                replies.should_exit = True


class HistoryUnavailable(Exception):
    def __init__(self, page):
        self.reason = "rate_limit" if page["error"] == "rate_limit" else "history_unavailable"
        self.delay = max(1, int(page["retry_after"]))


async def _collect(store, client, tool, room, binding, repair, *, window=None):
    scope = Scope(COMPANY, "discord", GUILD, room)
    root = snowflake(binding[0])
    state = await asyncio.to_thread(store.initialize, scope, Checkpoint(str(root)))
    position = snowflake(state.position)
    if window:
        position = window[0]
    elif repair:
        recent = discord.utils.time_snowflake(datetime.now(timezone.utc) - timedelta(hours=1))
        position = max(root, recent)
    count = 0
    for _ in range(1000):
        page = await call_tool(client, tool, {"thread_id": room, "cursor": str(position)})
        if "error" in page:
            raise HistoryUnavailable(page)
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
            if not window or ident <= window[1]:
                events.append(event)
        if repair and events:
            known = await asyncio.to_thread(store.existing_form_events, scope, [e["event_id"] for e in events])
            events = [e for e in events if e["event_id"] not in known]
        advance = Checkpoint(str(end)) if not repair and end > position else None
        if events or advance:
            if not await asyncio.to_thread(store.save_page, scope, state, events, advance=advance,
                                           form_parent=PARENT):
                raise MCPContractError("Concurrent Discord form update")
            count += len(events)
        if window:  # Yield the room after one page. New messages take priority.
            if not page["has_more"] and end < window[1]:
                raise RangeUnavailable("Discord history ended before the recorded watermark")
            return count, end
        if not page["has_more"]:
            return count, end
        state = advance or state
        position = end
    raise MCPContractError("Thread history budget exceeded")


async def readonly(client, name):
    tool = await discover_tool(client, name)
    if not tool.annotations or tool.annotations.read_only_hint is not True:
        raise MCPContractError("Expected a read-only form tool")
    return tool


async def roots(store, client, tool):
    page = await call_tool(client, tool, {})
    items = page.get("items")
    if ((page.get("company"), page.get("guild"), page.get("parent")) != TEAM
            or not isinstance(items, list) or len(items) > PAGE or type(page.get("has_more")) is not bool
            or (page["has_more"] and len(items) != PAGE)):
        raise MCPContractError("Invalid form page")
    for event in items:
        validate_root(event, page["bot"])
    count = await asyncio.to_thread(store.commit_forms, items) if items else 0
    return count, page["has_more"]


async def sync_threads(source, store, client, *, repair=False):
    """Explicit one-shot run. The subscribed worker uses bounded slices instead."""
    validate_source(source)
    total = failures = 0
    if not repair:
        intake = await readonly(client, ROOT_TOOL)
        while True:
            count, more = await roots(store, client, intake)
            total += count
            if not more:
                break
    tool = await readonly(client, source.tool)
    threads = await asyncio.to_thread(store.discord_form_threads, *TEAM)
    for start in range(0, len(threads), 4):
        results = await asyncio.gather(*(
            _collect(store, client, tool, room, tuple(binding), repair)
            for room, *binding in threads[start:start+4]), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                failures += 1
            else:
                total += result[0]
    if failures:
        raise MCPContractError(f"Discord form histories unavailable: {failures}")
    return total


async def audit_thread(source, store, client, tool, room, binding):
    scope = Scope(COMPANY, "discord", GUILD, room)
    state = await asyncio.to_thread(store.checkpoint, scope)
    root = snowflake(binding[0])
    if not state or snowflake(state.position) <= root:
        return 0

    async def read(start, stop):
        return await _collect(store, client, tool, room, binding, True, window=(start, stop))

    count = 0
    for lane in ("recent", "history"):
        count += await run_window(source, store, scope, lane, "discord", root,
                                  snowflake(state.position), 3600000 << 22, read)
    return count


class FormProgress:
    """Per-session progress. A transport ping never acknowledges a page."""
    def __init__(self, active):
        self.worker = asyncio.current_task()
        self.active = active
        self.heartbeat = None
        self.synced = None
        self.intake = None
        self.failed = set()
        self.retry_pending = True


async def run_forms(source, store, client, wake, active, poll, period, alerts):
    """One root reader and up to four histories, including at most two background scans."""
    from .mcp_runtime import DiscordFormSignal, log, failure

    validate_source(source)
    progress = FormProgress(active)
    intake = await readonly(client, ROOT_TOOL)
    history = await readonly(client, source.tool)
    busy = set()
    finished = asyncio.Event()
    changed = asyncio.Event()
    sweep = asyncio.Event()
    audit_requested = asyncio.Event()
    audit_pending = False
    audit_done = asyncio.Event()
    clock = asyncio.get_running_loop().time

    async def read(row, mode):
        room, *binding = row
        started = clock()
        position = delay = count = 0
        reader = client.auditor() if mode == "repair" else client.new_counter()
        reason = None
        try:
            try:
                if mode == "repair":
                    count = await audit_thread(source, store, reader, history, room, tuple(binding))
                else:
                    count, position = await _collect(store, reader, history, room, tuple(binding), False)
            except HistoryUnavailable as error:
                reason, delay = error.reason, error.delay
            except Exception as error:
                reason, delay = failure(error, 0)
                delay = max(5, delay)
            key = (room, mode == "repair")
            if reason:
                progress.failed.add(key)
            if mode != "repair" or reason == "rate_limit":
                if await asyncio.to_thread(store.finish_thread, (*TEAM, room), position, delay):
                    changed.set()
            if not reason:
                progress.failed.discard(key)
            log(source, "discord_mcp_history", mode=mode, count=count, reason=reason, tool_requests=reader.calls,
                retry=delay, elapsed_ms=round((clock()-started)*1000))
        finally:
            busy.remove(room)
            finished.set()

    def schedule(row, mode):
        if row[0] not in busy and len(busy) < 4:
            busy.add(row[0])
            tasks.create_task(read(row, mode))
            return True
        return False

    async def changed_threads():
        # A reply can arrive during a read. Recheck the durable target after
        # finish_thread, including retries with no target after a failed scan.
        while True:
            changed.clear()
            rows = await asyncio.to_thread(store.discord_form_threads, *TEAM, changed=True, limit=16)
            for row in rows:
                schedule(row, "subscription" if source.scope in active else "poll")
            # Bound the wait only while work is outstanding. A blocked room
            # must not prevent another room's retry deadline from firing.
            delay = .5 if rows else await asyncio.to_thread(store.discord_retry_delay, *TEAM)
            if not rows:
                progress.retry_pending = delay is not None
            try:
                await asyncio.wait_for(changed.wait(), delay)
            except TimeoutError:
                pass

    async def scan():
        nonlocal audit_pending
        # Only one sweep at a time. A resubscription during a sweep queues
        # another pass, including rooms already visited before the outage.
        while True:
            await sweep.wait()
            sweep.clear()
            repair = audit_pending
            audit_pending = False
            for mode in (("recovery", "repair") if repair else ("recovery",)):
                after = ""
                while True:
                    rows = await asyncio.to_thread(store.discord_form_threads, *TEAM, after=after, limit=16)
                    for row in rows:
                        while row[0] in busy or len(busy) >= 2:
                            finished.clear()
                            await finished.wait()
                        schedule(row, mode)
                        after = row[0]
                        await asyncio.sleep(.15)
                    if len(rows) < 16:
                        break
            while busy:
                finished.clear()
                await finished.wait()
            progress.synced = clock()
            if repair:
                audit_done.set()

    async def reconcile():
        due = client.audit_due(source.scope, period)
        while True:
            await asyncio.sleep(max(0, due - clock()))
            audit_done.clear()
            audit_requested.set()
            wake.set()
            await audit_done.wait()
            due = client.audit_due(source.scope, period, completed=True)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(scan())
        tasks.create_task(reconcile())
        changes = None
        subscribed = None
        due = clock()
        while True:
            current = source.scope in active
            recover = subscribed is None or current != subscribed
            if isinstance(wake, DiscordFormSignal):
                recover |= wake.recover
                wake.recover = False
            subscribed = current
            wake.clear()
            # Failed subscribe attempts also signal wake. Keep the fallback
            # cadence independent of the listener's shorter reconnect backoff.
            if recover or current or clock() >= due or audit_requested.is_set():
                mode = "recovery" if recover else ("subscription" if current else "poll")
                while True:
                    started = clock()
                    count, more = await roots(store, client, intake)
                    if changes is None:
                        changes = tasks.create_task(changed_threads())
                    changed.set()
                    log(source, "discord_mcp_intake", mode=mode, count=count,
                        tool_requests=1, elapsed_ms=round((clock()-started)*1000))
                    if isinstance(store, StreamStore):
                        store.state = "collecting"
                    if alerts:
                        alerts.transition(source, "connection", False)
                    if not more:
                        progress.intake = clock()
                        break
                    await asyncio.sleep(.1)
                if audit_requested.is_set():
                    audit_requested.clear()
                    audit_pending = True
                if recover or not current or audit_pending:
                    sweep.set()
                due = clock() + poll
            try:
                await asyncio.wait_for(wake.wait(), None if current else max(0, due - clock()))
            except TimeoutError:
                pass
