"""Health for managed K3s workers. Probes have no database side effects."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time

from .capture_owner import CaptureStopped, bindings, preflight
from .events import ROOT
from .spool import CaptureStore, connect_db

LIVE = Path("/tmp/mcp-live")
READY = Path("/tmp/mcp-ready")
success = {}
forms = {}


def track_forms(source, progress):
    scope = source.scope
    forms[scope] = progress

    def stopped(_):
        if forms.get(scope) is progress:
            forms.pop(scope)
            record(source, False)

    progress.worker.add_done_callback(stopped)


def form_heartbeat(source):
    progress = forms.get(source.scope)
    if progress:
        progress.heartbeat = asyncio.get_running_loop().time()


def form_ready(source, poll):
    from .mcp_runtime import seconds
    progress = forms.get(source.scope)
    if (not progress or progress.worker.done() or progress.failed or progress.retry_pending
            or progress.synced is None or progress.intake is None):
        return False
    now = asyncio.get_running_loop().time()
    if source.scope not in progress.active:
        return now - progress.intake < 2 * poll + 30
    # Allow the first successful sync to serve until the first ping.
    last = progress.heartbeat if progress.heartbeat is not None else progress.synced
    return now - last < seconds("MCP_HEARTBEAT_SECONDS", 10) + seconds("MCP_HEARTBEAT_TIMEOUT", 8) + 5


def record(source, ok):
    if os.getenv("MCP_CHANNEL"):
        if ok:
            success[source.scope] = time.monotonic()
        else:
            if source.discord_forms:
                forms.pop(source.scope, None)
            success.pop(source.scope, None)
            READY.unlink(missing_ok=True)


def check(stores, sources):
    with connect_db() as db, db.transaction():
        db.execute("SET LOCAL statement_timeout='5s'")
        preflight(db, os.environ["MCP_CHANNEL"])
        if os.environ["MCP_CHANNEL"] == "discord" and db.execute("SHOW transaction_read_only").fetchone() != ("off",):
            raise PermissionError("Discord capture database is read-only")
        for store in stores.values():
            store.lease.check(db)
        return {s.scope for s in sources if db.execute("""
            SELECT 1 FROM voc.mcp_stream WHERE source_company_id=%s AND source_connection_id=%s
              AND stream=%s AND NOT enabled AND state='off' AND heartbeat>now()-interval '45 seconds'
        """, (s.company, s.connection, s.stream)).fetchone()}


async def managed(sources, groups, policy_path, once):
    from .mcp_runtime import poll_interval, run_hybrid
    from .mcp_control import control_group
    leases = bindings(sources, json.loads(policy_path.read_text(encoding="utf-8")))
    stores = {scope: CaptureStore(ROOT, lease=lease) for scope, lease in leases.items()}
    READY.unlink(missing_ok=True)
    if once:
        await asyncio.to_thread(check, stores, sources)
        for group in groups:
            signals = {s.scope: asyncio.Event() for s in group}
            await control_group(group, stores, signals, set(), None, None, once=True)
        return

    task = None
    state = None
    while True:
        LIVE.touch()
        try:
            paused = await asyncio.to_thread(check, stores, sources)
            current = "authorized"
        except CaptureStopped:
            current = "administrator_stopped"
        except PermissionError:
            current = "not_authorized"
        except Exception as exc:
            current = type(exc).__name__
        if state != current:
            print(json.dumps({"channel": os.environ["MCP_CHANNEL"], "control": current}), flush=True)
            state = current
        if task and task.done():
            if os.environ["MCP_CHANNEL"] == "discord":
                READY.unlink(missing_ok=True)
            await task
            raise RuntimeError("worker exited")
        if state != "authorized":
            READY.unlink(missing_ok=True)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                task = None
                success.clear()
        elif task is None:
            task = asyncio.create_task(run_hybrid(groups, stores))
        elif all(s.scope in paused or (form_ready(s, poll_interval(s)) if s.discord_forms else
                 time.monotonic() - success.get(s.scope, -float("inf")) < 2 * poll_interval(s) + 30)
                 for s in sources):
            READY.touch()
        else:
            READY.unlink(missing_ok=True)
        await asyncio.sleep(5)


if __name__ == "__main__":
    path = {"live": LIVE, "ready": READY}[sys.argv[1]]
    sys.exit(0 if path.exists() and time.time() - path.stat().st_mtime < 30 else 1)
