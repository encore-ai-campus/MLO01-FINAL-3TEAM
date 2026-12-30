"""PostgreSQL ownership and live membership of one MCP connection."""
import asyncio
from contextlib import contextmanager
import os

import psycopg

from .events import TEAM_DISCORD_CHANNEL, TEAM_DISCORD_GUILD
from .spool import CaptureStore, connect_db


def route(s):
    if s.discord_forms:
        return "discord", TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL
    if s.gmail_legacy_mailbox:
        return "gmail", s.gmail_legacy_mailbox, ""
    return "mcp", s.connection, s.stream


class StreamStore(CaptureStore):
    """Fence every transaction, including to_thread calls surviving cancellation."""
    manages_mcp_stream = True

    def __init__(self, base, ident, revision):
        super().__init__(base.root, base.dsn)
        if hasattr(base, "lease"):
            self.lease = base.lease
        self.ident = ident
        self.revision = revision
        self.state = "connecting"

    @contextmanager
    def connect(self):
        with super().connect() as db:
            if not db.execute("""SELECT 1 FROM voc.mcp_stream
                                  WHERE id=%s AND revision=%s AND enabled FOR UPDATE""",
                              (self.ident, self.revision)).fetchone():
                raise asyncio.CancelledError("MCP stream revision expired")
            yield db

    def check_enabled(self):
        with self.connect():
            pass

    def _insert(self, db, event):
        saved = super()._insert(db, event)
        if saved:
            db.execute("UPDATE voc.mcp_stream SET last_collected_at=clock_timestamp() WHERE id=%s",
                       (self.ident,))
        return saved


class Membership(dict):
    def __init__(self):
        super().__init__()
        self.changed = asyncio.Event()
        self.applied = asyncio.Event()
        self.in_session = False


def initially_enabled(db, s):
    # Preserve existing checkpoints and the independently approved K3s handoff.
    # A first-time, unapproved configuration waits for an administrator.
    if s.provider not in ("gmail", "discord", "notion") or os.getenv("MCP_CHANNEL"):
        return True
    if os.getenv("MCP_NEW_STREAMS_ENABLED") == "1":
        return True
    if s.discord_forms:
        return bool(db.execute("""SELECT 1 FROM voc.discord_form_intake WHERE company_id=%s
                                  AND guild_id=%s AND parent_id=%s LIMIT 1""",
                               (s.company, TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL)).fetchone())
    return bool(db.execute("""SELECT 1 FROM voc.collector_checkpoint WHERE company_id=%s
                              AND channel=%s AND connection_id=%s AND scope_id=%s""", s.scope).fetchone())


def once_stores(db, group, bases):
    # An explicit one-shot import must not advertise a live controller, create
    # a persistent switch or override an existing OFF. The group lock is held.
    selected = {}
    for s in group:
        row = db.execute("""SELECT id,revision,enabled,provider,route_type,route_connection,route_channel
                            FROM voc.mcp_stream WHERE source_company_id=%s AND source_connection_id=%s
                            AND stream=%s""", (s.company, s.connection, s.stream)).fetchone()
        if row is None:
            if route(s)[0] != "mcp" and db.execute("""
                    SELECT 1 FROM voc.mcp_stream WHERE source_company_id=%s AND route_type=%s
                      AND route_connection=%s AND route_channel=%s""", (s.company, *route(s))).fetchone():
                raise ValueError("Native source already bound to another stream")
            selected[s.scope] = bases[s.scope]
        elif row[3:] != (s.provider or "", *route(s)):
            raise ValueError("MCP route changed; migrate the binding explicitly")
        elif row[2]:
            selected[s.scope] = StreamStore(bases[s.scope], row[0], row[1])
    return selected


def register(db, group):
    ids = {}
    with db.transaction():
        for s in group:
            enabled = initially_enabled(db, s)
            ids[s.scope], = db.execute("""
                INSERT INTO voc.mcp_stream AS m
                  (source_company_id,source_connection_id,stream,provider,route_type,route_connection,
                   route_channel,enabled,heartbeat,state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),%s)
                ON CONFLICT(source_company_id,source_connection_id,stream) DO UPDATE
                SET revision=m.revision+1, heartbeat=now(),
                    state=CASE WHEN m.enabled THEN 'connecting' ELSE 'off' END
                WHERE (m.provider,m.route_type,m.route_connection,m.route_channel)=
                      (excluded.provider,excluded.route_type,excluded.route_connection,excluded.route_channel)
                RETURNING id
            """, (s.company, s.connection, s.stream, s.provider or "", *route(s),
                  enabled, "connecting" if enabled else "off")).fetchone() or (None,)
            if ids[s.scope] is None:
                raise ValueError("MCP route changed; migrate the binding explicitly")
    return ids


def refresh(db, ids, states):
    with db.transaction():
        for ident, revision, state in states:
            db.execute("""UPDATE voc.mcp_stream SET state=%s, heartbeat=now()
                          WHERE id=%s AND revision=%s AND
                              (state<>%s OR heartbeat < now()-interval '10 seconds')""",
                       (state, ident, revision, state))
        return {ident: (enabled, revision) for ident, enabled, revision in db.execute(
            "SELECT id, enabled, revision FROM voc.mcp_stream WHERE id=ANY(%s)", (list(ids.values()),))}


async def cancel(task):
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def control_group(group, store, signals, hooks, slots, alerts, *, once=False):
    from .mcp_runtime import supervise
    from .mcp_source import sync_group
    first = group[0]
    bases = store if isinstance(store, dict) else {s.scope: store for s in group}
    key = f"mcp:{first.company}:{first.connection}"
    while True:
        task = None
        try:
            with await asyncio.to_thread(connect_db, bases[first.scope].dsn, target_session_attrs="read-write") as db:
                lock = await asyncio.to_thread(db.execute, "SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key,))
                if not lock.fetchone()[0]:
                    if once:
                        raise RuntimeError("MCP connection is already running")
                    await asyncio.sleep(3)
                    continue
                if once:
                    selected = await asyncio.to_thread(once_stores, db, group, bases)
                    if selected:
                        await sync_group([s for s in group if s.scope in selected], selected, once=True)
                    return
                try:
                    ids = await asyncio.to_thread(register, db, group)
                except (ValueError, psycopg.IntegrityError):
                    if once:
                        raise
                    print("MCP registration conflict; verify stream routing", flush=True)
                    await asyncio.sleep(10)
                    continue
                current = Membership()
                active = []
                versions = {}
                try:
                    while True:
                        if task and task.done():
                            await task
                            raise RuntimeError("MCP supervisor exited")
                        states = [(ids[k], version, current[k].state if k in current else "off")
                                  for k, (_, version) in versions.items()]
                        desired = await asyncio.to_thread(refresh, db, ids, states)
                        next_versions = {k: desired[i] for k, i in ids.items()}
                        if versions != next_versions:
                            for s in group:
                                k = s.scope
                                if versions.get(k) == next_versions[k]:
                                    continue
                                enabled, revision = next_versions[k]
                                if alerts and k in current:
                                    alerts.forget(s)
                                current.pop(k, None)
                                signals[k].clear()
                                if enabled:
                                    current[k] = StreamStore(bases[k], ids[k], revision)
                            versions = next_versions
                            active[:] = [s for s in group if s.scope in current]
                            if not active:
                                await cancel(task)
                                task = None
                                if alerts:
                                    alerts.forget(first, connection=True)
                            elif task is None:
                                task = asyncio.create_task(supervise(active, current, signals, hooks, slots, alerts))
                            else:
                                current.applied.clear()
                                current.changed.set()
                                if current.in_session:
                                    await current.applied.wait()
                            continue
                        await asyncio.sleep(1)
                finally:
                    await cancel(task)
        except psycopg.Error:
            if once:
                raise
            await asyncio.sleep(3)
