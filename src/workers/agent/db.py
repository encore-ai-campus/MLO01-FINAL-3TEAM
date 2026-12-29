"""Deployment configuration; never include the connection string in a diagnostic."""
import os
from pathlib import Path
from time import time

from psycopg.conninfo import conninfo_to_dict


def connection_options(*, required):
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn and not required:
        return {}  # existing local PGHOST/PGUSER fixtures
    try:
        options = conninfo_to_dict(dsn)
    except Exception:
        raise SystemExit("Invalid DATABASE_URL") from None
    if not all(options.get(field) for field in ("host", "dbname", "user")):
        raise SystemExit("DATABASE_URL requires host, dbname and user")
    return {"conninfo": dsn}


def pulse():
    if os.environ.get("AGENT_DEPLOYED") == "1":
        Path("/tmp/agent-ready").touch()


if __name__ == "__main__":
    marker = Path("/tmp/agent-ready")
    raise SystemExit(0 if marker.is_file() and time() - marker.stat().st_mtime < 360 else 1)
