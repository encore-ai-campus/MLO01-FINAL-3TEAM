"""One connection owner per customer/connection, one serialized worker per stream."""
import asyncio
import json
import os
import random
import time

import psycopg

from .mcp_alerts import configured_alerts
from .mcp_control import Membership, StreamStore, cancel, control_group
from .mcp_auth import access_token, connection_token, NotionReauthorizationRequired
from .mcp_client import connect, MCPContractError, MCPThrottle
from .mcp_source import sync_source
from .mcp_audit import reconcile
from .mcp_webhook import receiver


def seconds(name, default):
    value = int(os.getenv(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


def log(s, event, **fields):
    print(json.dumps(dict(time=time.time(), company=s.company, connection=s.connection,
                          stream=s.stream, event=event, **fields)), flush=True)


def poll_interval(s):
    return s.poll_seconds or (seconds("MCP_GMAIL_SECONDS", 600) if s.gmail_direct
                              else seconds("MCP_POLL_SECONDS", 60))


def backoff(attempt):
    return random.uniform(.8, 1) * min(60, 2 ** min(6, attempt))


def failure(error, attempt):
    if isinstance(error, BaseExceptionGroup):
        return failure(error.exceptions[0], attempt)
    if isinstance(error, MCPThrottle):
        return ("quota" if error.quota else "rate_limit"), error.retry
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    # Some SDK transports wrap the HTTP status in an MCPError. Never log its payload.
    if type(error).__name__ == "MCPError":
        message = str(error).lower()
        if "quota" in message or "resource_exhausted" in message or "too many requests" in message:
            return "quota", 60
        if "unauthenticated" in message or "permission_denied" in message:
            return "auth", 300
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


class DiscordFormSignal(asyncio.Event):
    # Keep a resubscription distinct from coalesced message notifications.
    recover = False


class ToolSlots(asyncio.Semaphore):
    """At most one audit call globally, leaving capacity for foreground calls."""
    def __init__(self, count):
        super().__init__(count)
        self.background = asyncio.Semaphore(1)
        # A reconnect replaces session workers, not the audit deadline.
        self.deadlines = {}


class LimitedTools:
    """Release the shared permit between pages and before PostgreSQL I/O."""
    def __init__(self, client, slots, guard=None):
        self.guard = guard
        self.client = client
        self.slots = slots
        self.calls = 0
        self.gmail_cache = None

    def new_counter(self):
        """Count a concurrent stream independently under the same global limit."""
        return LimitedTools(self.client, self.slots, self.guard)

    def audit_due(self, scope, period, *, completed=False):
        now = asyncio.get_running_loop().time()
        deadlines = getattr(self.slots, "deadlines", None)
        if deadlines is None:
            return now + period
        if completed:
            deadlines[scope] = now + period
        return deadlines.setdefault(scope, now + period)

    def auditor(self):
        reader = LimitedTools(self.new_counter(), getattr(self.slots, "background", asyncio.Semaphore(1)))
        reader.gmail_cache = self.gmail_cache
        return reader

    async def list_tools(self, **kwargs):
        async with self.slots:
            if self.guard:
                await asyncio.to_thread(self.guard.check_enabled)
            self.calls += 1
            return await self.client.list_tools(**kwargs)

    async def call_tool(self, *args):
        async with self.slots:
            if self.guard:
                await asyncio.to_thread(self.guard.check_enabled)
            self.calls += 1
            return await self.client.call_tool(*args)


async def worker(s, store, client, wake, active, slots, alerts=None):
    client = LimitedTools(client, slots, store if isinstance(store, StreamStore) else None)
    poll = poll_interval(s)
    if s.gmail_direct:
        from .mcp_gmail import GmailCache
        client.gmail_cache = GmailCache()
    period = s.reconcile_seconds or seconds("MCP_RECONCILE_SECONDS", 1800)
    if s.discord_forms:
        from .mcp_discord_forms import run_forms
        return await run_forms(s, store, client, wake, active, poll, period, alerts)
    if s.notion_view or (not s.cursor_argument and not s.gmail_direct):
        # A view/snapshot has no durable page cursor. Reconcile on the same worker
        # so the snapshot cannot overwrite a concurrent webhook update.
        return await collect_live(s, store, client, wake, active, poll, period, alerts, snapshot=True)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(audit_loop(s, store, client, period))
        await collect_live(s, store, client, wake, active, poll, period, alerts)


async def audit_loop(s, store, client, period):
    clock = asyncio.get_running_loop().time
    due = client.audit_due(s.scope, period)
    while True:
        await asyncio.sleep(max(0, due - clock()))
        for lane in ("recent", "history"):
            reader = client.auditor()
            started = clock()
            try:
                result = await reconcile(s, store, reader, lane)
                if result is None:
                    break
                log(s, "reconciled", lane=lane, count=result, tool_requests=reader.calls,
                    elapsed_ms=round((clock()-started)*1000))
            except Exception as error:
                kind, delay = failure(error, 0)
                if client.gmail_cache:
                    client.gmail_cache.invalidate()
                log(s, "audit_failed", lane=lane, reason=kind, retry=max(delay, period))
                if kind in ("rate_limit", "quota", "auth"):
                    await asyncio.sleep(max(0, delay - period))
                    break
        due = client.audit_due(s.scope, period, completed=True)


async def collect_live(s, store, client, wake, active, poll, period, alerts, *, snapshot=False):
    clock = asyncio.get_running_loop().time
    audit = client.audit_due(s.scope, period) if snapshot else float("inf")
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
            reader = client.auditor() if repair else client
            if repair:
                result = await reconcile(s, store, reader)
            else:
                result = await sync_source(s, store, client)
                if isinstance(store, StreamStore):
                    store.state = "collecting"
                if alerts:
                    alerts.transition(s, "connection", False)
            log(s, "reconciled" if repair else "sync_complete",
                tool_requests=reader.calls, count=getattr(result, "new", result), elapsed_ms=round((clock()-started)*1000))
            attempt = 0
        except Exception as error:
            kind, delay = failure(error, attempt)
            if s.gmail_direct:
                if client.gmail_cache:
                    client.gmail_cache.invalidate()
                delay = max(delay, poll)
            log(s, "audit_failed" if repair else "sync_failed", reason=kind, retry=delay)
            if repair and kind == "rate_limit":
                await asyncio.sleep(delay)
            if not repair:
                if isinstance(store, StreamStore):
                    store.state = kind if kind in ("quota", "rate_limit") else "failed"
                # A provider limit on a shared MCP server must not reconnect sibling streams.
                retry_here = kind in ("database", "contract_or_cursor", "rate_limit") or (
                    kind == "quota" and not s.gmail_direct)
                if not retry_here:
                    raise
                attempt += 1
                await asyncio.sleep(delay)
                wake.set()
                continue
        if repair:
            audit = client.audit_due(s.scope, period, completed=True)
            # Notion reconciliation already reads the whole view.
            if s.scope in active:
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
                        if isinstance(signals[s.scope], DiscordFormSignal):
                            signals[s.scope].recover = True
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
    if all(v.gmail_direct for v in group):
        # Polls check connectivity. Refresh OAuth on the same cadence.
        interval = min(map(poll_interval, group))
    tick = 0
    while True:
        await asyncio.sleep(interval)
        started = time.monotonic()
        if (s.oauth_file or s.token_file) and await access_token(s) != token:
            raise CredentialRotation("credential rotation")
        # Frequent pollers already exercise the transport. Never send removed ping methods.
        if active or any(not v.gmail_direct and (v.poll_seconds or seconds("MCP_POLL_SECONDS", 60)) > interval
                         for v in group):
            async with asyncio.timeout(seconds("MCP_HEARTBEAT_TIMEOUT", 8)):
                await client.list_tools()
            if tick % 6 == 0:
                log(s, "heartbeat_ok", elapsed_ms=round((time.monotonic()-started)*1000))
        tick += 1


async def session(group, store, client, token, signals, hooks, slots, alerts=None):
    if isinstance(store, Membership):
        store.in_session = True
        try:
            return await live_session(group, store, client, token, signals, hooks, slots, alerts)
        finally:
            store.in_session = False
            store.applied.set()
    active = set(hooks).intersection(s.scope for s in group)
    ready = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(listen(group, client, signals, active, ready, alerts))
        await ready.wait()
        for s in group:
            log(s, "connected", mode="event" if s.scope in active else "poll")
            tasks.create_task(worker(s, store, client, signals[s.scope], active, slots, alerts))
        tasks.create_task(heartbeat(group, client, token, active))


async def live_session(group, stores, client, token, signals, hooks, slots, alerts):
    # Replace only the resource subscription when membership changes. Workers for
    # unaffected streams keep their session, cursor, polling and audit deadlines.
    running = {}
    active = set()
    listener = None

    async def start_forms(s, bound, ready):
        # Keep the membership loop free to cancel a paused stream during setup.
        await asyncio.wait_for(ready.wait(), 30)
        await worker(s, bound, client, signals[s.scope], active, slots, alerts)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(heartbeat(group, client, token, active))
        while True:
            stores.changed.clear()
            members = [(s, stores[s.scope]) for s in group]
            for scope, (bound, task) in list(running.items()):
                if stores.get(scope) is not bound:
                    await cancel(task)
                    del running[scope]
            await cancel(listener)
            active.clear()
            active.update(set(hooks).intersection(stores))
            ready = asyncio.Event()
            listener = tasks.create_task(listen([s for s, _ in members], client, signals, active,
                                                ready, alerts))
            for s, bound in members:
                if s.scope not in running and stores.get(s.scope) is bound:
                    log(s, "connected", mode="poll")
                    if s.discord_forms:
                        task = tasks.create_task(start_forms(s, bound, ready))
                    else:
                        task = tasks.create_task(worker(s, bound, client, signals[s.scope], active, slots, alerts))
                    running[s.scope] = bound, task
            if not stores.changed.is_set():
                stores.applied.set()
            await stores.changed.wait()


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
            if s.gmail_direct and kind != "CredentialRotation":
                delay = max(delay, poll_interval(s))
            attempt += 1
            if isinstance(store, Membership):
                if not group:
                    return
                s = group[0]
                for bound in store.values():
                    bound.state = kind if kind in ("quota", "rate_limit") else (
                        "auth_error" if kind == "auth" else "reconnecting")
            if alerts and kind != "CredentialRotation":
                alerts.transition(s, "connection", True, kind)
            log(s, "disconnected", reason=kind, attempt=attempt, retry=delay)
            if isinstance(store, Membership):
                try:
                    await asyncio.wait_for(store.changed.wait(), delay)
                    store.changed.clear()
                except TimeoutError:
                    pass
                s = group[0]
            else:
                await asyncio.sleep(delay)


async def run_hybrid(groups, store):
    streams = [s for group in groups for s in group]
    signals = {s.scope: DiscordFormSignal() if s.discord_forms else asyncio.Event() for s in streams}
    slots = ToolSlots(seconds("MCP_CONCURRENCY", 8))
    async with receiver(streams, signals) as hooks, asyncio.TaskGroup() as tasks:
        alerts = configured_alerts()
        if alerts:
            tasks.create_task(alerts.run())
        for group in groups:
            tasks.create_task(control_group(group, store, signals, hooks, slots, alerts))
