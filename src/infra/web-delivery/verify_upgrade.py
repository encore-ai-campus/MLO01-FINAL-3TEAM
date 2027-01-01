"""Check the upgrade from the target commit, independently of fresh-install CI."""
from contextlib import closing
import json
import os
from pathlib import Path
import sys

import psycopg2

from config.db_release.catalog import compare, snapshot
from config.db_release.services import POLICY
from config.db_release.runner import Blocked, ROOT, plan, run, wait_for_release


def previous_versions(prior, current=ROOT):
    old = [(name, digest) for name, digest, _ in plan(prior / "migrations")]
    new = [(name, digest) for name, digest, _ in plan(current / "migrations")]
    if new[:len(old)] != old:
        raise Blocked("Published migrations must not be edited, renamed, reordered or deleted")
    original = json.loads((prior / "platform.json").read_text())
    desired = json.loads((current / "platform.json").read_text())
    if original != desired and len(new) == len(old):
        raise Blocked("Platform schema changed without a new migration. "
                      "Append a version under src/backend/config/db_release/migrations.")
    # Raw SQL steps also need an explicit access policy for every new table.
    for column in desired.get("column", {}):
        relation = column.rsplit(".", 1)[0]
        if relation not in original.get("relation", {}) and not POLICY.get(relation):
            raise Blocked(f"Missing service policy for new table {relation}")
    return original, old


def verify_upgrade(conn, prior):
    if conn.info.host not in ("127.0.0.1", "localhost") or conn.info.dbname != "vip_upgrade_ci":
        raise Blocked("Expected the disposable vip_upgrade_ci service on loopback")
    original, old = previous_versions(prior)
    with conn, conn.cursor() as cur:
        changes = list(compare(original, snapshot(cur, "platform")))
        if changes:
            raise Blocked(f"Base SQL does not match its own contract: {changes[:5]}")
        # A deployed database already has these versions. Replaying them here
        # would let a PR repair a missing migration by changing history.
        cur.execute("CREATE SCHEMA vip_release")
        cur.execute("""CREATE TABLE vip_release.history (
            version text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
        cur.executemany("INSERT INTO vip_release.history(version,checksum) VALUES (%s,%s)", old)
        # DBA prerequisites in the disposable CI database, after checking the old contract.
        cur.execute("CREATE SCHEMA IF NOT EXISTS evaluation")
        cur.execute("GRANT USAGE ON SCHEMA evaluation TO vip_eval_writer, vip_eval_grafana")
    run(conn, "platform", preflight=True)
    run(conn, "platform", apply=True, exact=True)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.permission WHERE code = 'ticket.read.all'")
        assert cur.fetchone() == (1,), "missing ticket.read.all after upgrade"
    wait_for_release(conn, attempts=1)
    run(conn, "platform", apply=True, exact=True)
    print(f"Upgrade from {old[-1][0]} and replay passed")


if __name__ == "__main__":
    try:
        with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db:
            verify_upgrade(db, Path(sys.argv[1]))
    except Blocked as exc:
        sys.exit(str(exc))
