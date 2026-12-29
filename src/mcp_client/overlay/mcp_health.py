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


def check(stores):
    with connect_db() as db, db.transaction():
        db.execute("SET LOCAL statement_timeout='5s'")
        preflight(db, os.environ["MCP_CHANNEL"])
        for store in stores.values():
            store.lease.check(db)


async def managed(sources, groups, policy_path, once):
    from .mcp_runtime import run_hybrid
    from .mcp_source import sync_group
    leases = bindings(sources, json.loads(policy_path.read_text(encoding="utf-8")))
    stores = {scope: CaptureStore(ROOT, lease=lease) for scope, lease in leases.items()}
    READY.unlink(missing_ok=True)
    if once:
        await asyncio.to_thread(check, stores)
        for group in groups:
            await sync_group(group, stores, once=True)
        return

    task = None
    state = None
    while True:
        LIVE.touch()
        try:
            await asyncio.to_thread(check, stores)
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
        elif all(time.monotonic() - success.get(s.scope, -float("inf")) <
                 2 * (s.poll_seconds or (10 if s.gmail_direct else 60)) + 30
                 for s in sources):
            READY.touch()
        else:
            READY.unlink(missing_ok=True)
        await asyncio.sleep(5)


if __name__ == "__main__":
    path = {"live": LIVE, "ready": READY}[sys.argv[1]]
    sys.exit(0 if path.exists() and time.time() - path.stat().st_mtime < 30 else 1)
