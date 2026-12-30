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


def record(source, ok):
    if os.getenv("MCP_CHANNEL"):
        if ok:
            success[source.scope] = time.monotonic()
        else:
            success.pop(source.scope, None)
            READY.unlink(missing_ok=True)


def check(stores, sources):
    with connect_db() as db, db.transaction():
        db.execute("SET LOCAL statement_timeout='5s'")
        preflight(db, os.environ["MCP_CHANNEL"])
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
        elif all(s.scope in paused or time.monotonic() - success.get(s.scope, -float("inf")) <
                 2 * poll_interval(s) + 30
                 for s in sources):
            READY.touch()
        else:
            READY.unlink(missing_ok=True)
        await asyncio.sleep(5)


if __name__ == "__main__":
    path = {"live": LIVE, "ready": READY}[sys.argv[1]]
    sys.exit(0 if path.exists() and time.time() - path.stat().st_mtime < 30 else 1)
