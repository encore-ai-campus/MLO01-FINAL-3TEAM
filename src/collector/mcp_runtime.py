"""One connection owner per customer/connection, one serialized worker per stream."""
import asyncio
import json
import os
import random
import time

import psycopg

from .mcp_alerts import configured_alerts
from .mcp_auth import access_token, connection_token, NotionReauthorizationRequired
from .mcp_client import connect, MCPContractError
from .mcp_source import repair_pages, sync_source
from .mcp_webhook import receiver


def seconds(name, default):
    value = int(os.getenv(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


def log(s, event, **fields):
    print(json.dumps(dict(time=time.time(), company=s.company, connection=s.connection,
                          stream=s.stream, event=event, **fields)), flush=True)


def backoff(attempt):
    return random.uniform(.8, 1) * min(60, 2 ** min(6, attempt))


def failure(error, attempt):
    if isinstance(error, BaseExceptionGroup):
        return failure(error.exceptions[0], attempt)
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if status == 429:
        value = response.headers.get("Retry-After", "")
        return "rate_limit", int(value) if value.isdecimal() else 60
    if status in (401, 403) or isinstance(error, NotionReauthorizationRequired):
        return "auth", 300
    if isinstance(error, psycopg.Error):
        return "database", backoff(attempt)
    if isinstance(error, MCPContractError):
        return "contract_or_cursor", 60
    return type(error).__name__, backoff(attempt)


def resource(s):
    if s.change_uri:
        return s.change_uri
    if s.customer_mock:
        return f"voc://customer/{s.provider}"
    if s.provider == "discord" and s.tool == "list_voc_messages":
        return "voc://discord/messages"


async def reconcile(s, store, client):
    if s.discord_forms:
        from .mcp_discord_forms import sync_threads
        return await sync_threads(s, store, client, repair=True)
    if s.gmail_direct:
        from .mcp_gmail import sync_gmail
        return await sync_gmail(s, store, client, repair_minutes=max(
            s.gmail_overlap_minutes, seconds("MCP_GMAIL_REPAIR_MINUTES", 60)))
    if s.notion_view:
        from .mcp_notion import sync_notion
        return (await sync_notion(s, store, client, reconcile=True)).new
    if s.customer_mock:
        # Only the synthetic customer contract defines numeric offsets.
        state = await asyncio.to_thread(store.checkpoint, s.scope)
        if not state or not state.position:
            return 0
        offset = int(state.position.split(":")[1])
        start = f"{s.provider}:{max(0, offset - 100)}"
    elif s.provider == "discord" and s.tool == "list_voc_messages":
        # Discord snowflake lower bound, one hour of messages.
        start = str((int(time.time() - 3600) * 1000 - 1420070400000) << 22)
    elif not s.cursor_argument:
        start = ""
    else:
        log(s, "historical_range_unavailable")
        return None
    return await repair_pages(s, store, client, start)


class LimitedTools:
    """Release the shared permit between pages and before PostgreSQL I/O."""
    def __init__(self, client, slots):
        self.client = client
        self.slots = slots
        self.calls = 0

    def new_counter(self):
        """Count a concurrent stream independently under the same global limit."""
        return LimitedTools(self.client, self.slots)

    async def list_tools(self, **kwargs):
        async with self.slots:
            self.calls += 1
            return await self.client.list_tools(**kwargs)

    async def call_tool(self, *args):
        async with self.slots:
            self.calls += 1
            return await self.client.call_tool(*args)


async def worker(s, store, client, wake, active, slots, alerts=None):
    client = LimitedTools(client, slots)
    poll = s.poll_seconds or (seconds("MCP_GMAIL_SECONDS", 10) if s.gmail_direct
                              else seconds("MCP_POLL_SECONDS", 60))
    period = s.reconcile_seconds or seconds("MCP_RECONCILE_SECONDS", 300)
    if s.discord_forms:
        from .mcp_discord_forms import run_forms
        return await run_forms(s, store, client, wake, active, poll, period, alerts)
    clock = asyncio.get_running_loop().time
    audit = clock() + random.uniform(.5, 1) * period
    due = clock()
    attempt = 0
    while True:
        now = clock()
        if not wake.is_set() and min(audit, due) > now:
            try:
                await asyncio.wait_for(wake.wait(), min(audit, due) - now)
            except TimeoutError:
                pass
            continue
        # Give new signals priority, but do not let an event storm starve reconciliation.
        repair = now >= audit and (not wake.is_set() or now - audit >= period * .1)
        if not repair:
            wake.clear()
        started = clock()
        try:
            client.calls = 0
            if repair:
                result = await reconcile(s, store, client)
            else:
                result = await sync_source(s, store, client)
                if alerts:
                    alerts.transition(s, "connection", False)
            log(s, "reconciled" if repair else "sync_complete",
                tool_requests=client.calls, count=getattr(result, "new", result), elapsed_ms=round((clock()-started)*1000))
            attempt = 0
        except Exception as error:
            kind, delay = failure(error, attempt)
            log(s, "audit_failed" if repair else "sync_failed", reason=kind, retry=delay)
            if repair and kind == "rate_limit":
                await asyncio.sleep(delay)
            if not repair:
                if kind not in ("database", "contract_or_cursor", "rate_limit"):
                    raise
                attempt += 1
                await asyncio.sleep(delay)
                wake.set()
                continue
        if repair:
            audit = clock() + period
            # Notion reconciliation already reads the whole view.
            if s.notion_view and s.scope in active:
                due = audit
        else:
            due = clock() + (period if s.scope in active else poll)
            if wake.is_set():
                await asyncio.sleep(.1)


async def listen(group, client, signals, active, ready, alerts=None):
    wanted = {s.scope: resource(s) for s in group if resource(s)}
    caps = client.server_capabilities
    if not wanted or not getattr(caps.resources, "subscribe", False):
        if alerts:
            for s in group:
                if s.scope in wanted:
                    alerts.subscription(s, False)
        ready.set()
        return
    attempt = 0
    while True:
        try:
            available = {str(r.uri) for r in (await client.list_resources()).resources}
            uris = sorted(set(wanted.values()) & available)
            if not uris:
                if alerts:
                    for s in group:
                        if s.scope in wanted:
                            alerts.subscription(s, False)
                ready.set()
                return
            async with client.listen(resource_subscriptions=uris) as events:
                accepted = events.honored.resource_subscriptions or []
                for s in group:
                    if alerts and s.scope in wanted:
                        alerts.subscription(s, wanted[s.scope] in accepted,
                                            None if wanted[s.scope] in accepted else "not_accepted")
                    if wanted.get(s.scope) in accepted:
                        active.add(s.scope)
                        signals[s.scope].set()
                        log(s, "subscribed")
                ready.set()
                if not accepted:
                    return
                subscribed_at = time.monotonic()
                async for event in events:
                    for s in group:
                        if s.scope in wanted and wanted[s.scope] == getattr(event, "uri", None):
                            if not signals[s.scope].is_set():
                                log(s, "changed")
                            signals[s.scope].set()
                if time.monotonic() - subscribed_at >= 60:
                    attempt = 0
                raise ConnectionError("notification stream ended")
        except Exception as error:
            for scope in wanted:
                active.discard(scope)
                signals[scope].set()
            ready.set()
            kind, delay = failure(error, attempt)
            if alerts:
                for s in group:
                    if s.scope in wanted:
                        alerts.subscription(s, False, kind)
            log(group[0], "subscription_fallback", reason=kind, retry=delay)
            await asyncio.sleep(delay)
            attempt += 1


class CredentialRotation(ConnectionError):
    pass


async def heartbeat(group, client, token, active):
    s = group[0]
    interval = seconds("MCP_HEARTBEAT_SECONDS", 10)
    tick = 0
    while True:
        await asyncio.sleep(interval)
        started = time.monotonic()
        if (s.oauth_file or s.token_file) and await access_token(s) != token:
            raise CredentialRotation("credential rotation")
        # Frequent pollers already exercise the transport. Never send removed ping methods.
        if active or any((v.poll_seconds or (seconds("MCP_GMAIL_SECONDS", 10) if v.gmail_direct
                                             else seconds("MCP_POLL_SECONDS", 60))) > interval
                         for v in group):
            async with asyncio.timeout(seconds("MCP_HEARTBEAT_TIMEOUT", 8)):
                await client.list_tools()
            if tick % 6 == 0:
                log(s, "heartbeat_ok", elapsed_ms=round((time.monotonic()-started)*1000))
        tick += 1


async def session(group, store, client, token, signals, hooks, slots, alerts=None):
    active = set(hooks).intersection(s.scope for s in group)
    ready = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(listen(group, client, signals, active, ready, alerts))
        await ready.wait()
        for s in group:
            log(s, "connected", mode="event" if s.scope in active else "poll")
            tasks.create_task(worker(s, store, client, signals[s.scope], active, slots, alerts))
        tasks.create_task(heartbeat(group, client, token, active))


async def supervise(group, store, signals, hooks, slots, alerts=None):
    s = group[0]
    attempt = 0
    while True:
        started = time.monotonic()
        try:
            token = await connection_token(s)
            async with connect(s.endpoint, token=token) as client:
                await session(group, store, client, token, signals, hooks, slots, alerts)
        except Exception as error:
            if time.monotonic() - started > 60:
                attempt = 0
            kind, delay = failure(error, attempt)
            attempt += 1
            if alerts and kind != "CredentialRotation":
                alerts.transition(s, "connection", True, kind)
            log(s, "disconnected", reason=kind, attempt=attempt, retry=delay)
            await asyncio.sleep(delay)


async def run_hybrid(groups, store):
    streams = [s for group in groups for s in group]
    signals = {s.scope: asyncio.Event() for s in streams}
    slots = asyncio.Semaphore(seconds("MCP_CONCURRENCY", 8))
    async with receiver(streams, signals) as hooks, asyncio.TaskGroup() as tasks:
        alerts = configured_alerts()
        if alerts:
            tasks.create_task(alerts.run())
        for group in groups:
            tasks.create_task(supervise(group, store, signals, hooks, slots, alerts))
