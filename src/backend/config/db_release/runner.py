"""Run only typed, additive migrations. Never replay bootstrap SQL against a live DB."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import psycopg2
from psycopg2 import sql

from .catalog import SCOPES, compare, snapshot
from .privileges import Blocked, Preflight
from .services import AccessBlocked, POLICY, service_access

ROOT = Path(__file__).parent
TYPES = {"text", "uuid", "integer", "bigint", "boolean", "date", "timestamptz", "jsonb"}
DEFAULTS = {"empty_object": "'{}'::jsonb", "clock": "clock_timestamp()"}
LOCK = 4220271
# PostgreSQL expands the unused m.* fields in the agent_metrics CTE at view
# creation time. V0003 leaves the pre-existing view and its output untouched.
METRICS_BEFORE_V3 = "sha256:c97e7e36dfae0d5f9b1af219a62a6a4124cdace01bab4ac3714cd54a39c43f48"
METRICS_WITH_V3 = "sha256:1cb83c817c6fdb96f8c4b23c1ae64b59bba9cbba5380d6f1d9479f5012915cb3"


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[a-z][a-z0-9_]{0,62}", value):
        raise Blocked("invalid identifier")
    return sql.Identifier(value)


def column(name, kind):
    if kind not in TYPES:
        raise Blocked("unsupported type")
    return sql.SQL("{} {}").format(identifier(name), sql.SQL(kind))


def names(values):
    if not isinstance(values, list) or not values or len(set(values)) != len(values):
        raise Blocked("expected distinct names")
    return sql.SQL(", ").join(map(identifier, values))


def choice_check(name, values):
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise Blocked("invalid choices")
    return sql.SQL(" CHECK ({} IN ({}))").format(
        identifier(name), sql.SQL(", ").join(map(sql.Literal, values)))


def ddl(step):
    # Only reviewed, fixed upgrades. No caller-supplied SQL or file paths.
    upgrades = {
        "install_evaluation_cases": "evaluation_cases.sql",
        "install_evaluation_v1": "evaluation_v1.sql",
        "install_ticket_read_all_v1": "ticket_read_all_v1.sql",
        "install_agent_evidence_v1": "agent_evidence_v1.sql",
        "install_agent_end_v1": "agent_end_v1.sql",
        "install_agent_question_limit_v1": "agent_question_limit_v1.sql",
        "install_agent_decision_v1": "agent_decision_v1.sql",
        "install_mcp_stream_v1": "mcp_stream_v1.sql",
        "install_assignment_rules_v1": "assignment_rules_v1.sql",
        "install_notion_gmail_v1": "notion_gmail_v1.sql",
        "install_agent_always_on_v1": "agent_always_on_v1.sql",
    }
    op = step.get("op")
    if op in upgrades:
        body = (ROOT / upgrades[op]).read_text(encoding="utf-8")
        if step != {"op": op, "sha256": hashlib.sha256(body.encode()).hexdigest()}:
            raise Blocked("unexpected SQL migration")
        return sql.SQL(body)
    schema, table = step["table"].split(".")
    if schema not in ("public", "voc", "knowledge"):
        raise Blocked("unmanaged schema")
    target = sql.SQL("{}.{}").format(identifier(schema), identifier(table))
    keys = set(step) - {"table", "op"}
    if step["op"] == "add_nullable" and keys in (
            {"name", "type"}, {"name", "type", "choices"}, {"name", "type", "references_self"}):
        clause = column(step["name"], step["type"])
        if "choices" in step:
            clause += choice_check(step["name"], step["choices"])
        if "references_self" in step:
            clause += sql.SQL(" REFERENCES {} ({})").format(target, identifier(step["references_self"]))
        return sql.SQL("ALTER TABLE ONLY {} ADD COLUMN IF NOT EXISTS {}").format(target, clause)
    if step["op"] == "create_unique_nonnull_index" and keys == {"name", "column"}:
        return sql.SQL("CREATE UNIQUE INDEX IF NOT EXISTS {} ON {} ({}) WHERE {} IS NOT NULL").format(
            identifier(step["name"]), target, identifier(step["column"]), identifier(step["column"]))
    if step["op"] == "create_index" and keys == {"name", "columns"}:
        return sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} ({})").format(
            identifier(step["name"]), target, names(step["columns"]))
    if step["op"] != "create_table" or not {"columns", "primary_key"} <= keys or (
            keys - {"columns", "primary_key", "defaults", "required", "choices"}):
        raise Blocked("unsupported operation or options")
    columns = step["columns"]
    defaults, required, choices = step.get("defaults", {}), step.get("required", []), step.get("choices", {})
    if (set(required) | set(choices) | set(defaults) | set(step["primary_key"])) - set(columns):
        raise Blocked("unknown column")
    parts = []
    for name, kind in columns.items():
        clause = column(name, kind)
        if name in required:
            clause += sql.SQL(" NOT NULL")
        if name in defaults:
            clause += sql.SQL(" DEFAULT ") + sql.SQL(DEFAULTS[defaults[name]])
        if name in choices:
            clause += choice_check(name, choices[name])
        parts.append(clause)
    parts.append(sql.SQL("PRIMARY KEY ({})").format(names(step["primary_key"])))
    return sql.SQL("CREATE TABLE IF NOT EXISTS {} ({})").format(target, sql.SQL(", ").join(parts))


def plan(directory, *, requirements=None):
    items = []
    for i, path in enumerate(sorted(directory.iterdir()), 1):
        if not re.fullmatch(f"V{i:04d}__[a-z][a-z0-9_]*[.]json", path.name) or path.is_symlink():
            raise Blocked("migration files must be consecutive from V0001")
        body = path.read_bytes()
        steps = json.loads(body)
        if not isinstance(steps, list) or not steps:
            raise Blocked("empty or malformed migration")
        items.append((path.name, hashlib.sha256(body).hexdigest(), [ddl(step) for step in steps]))
        if requirements is not None:
            requirements[path.name] = steps
    if not items:
        raise Blocked("missing migration series")
    return items


def contract(scope):
    return json.loads((ROOT / (scope + ".json")).read_text())


def verify(cur, scope, *, exact=False, upgrading=False):
    expected = contract(scope)
    actual = snapshot(cur, scope)
    # Upgrade CI uses exact=True too. Fresh-install CI still requires the new view.
    if ((upgrading or not exact) and scope == "platform"
            and expected["relation"].get("voc.agent_metrics") == METRICS_WITH_V3
            and actual["relation"].get("voc.agent_metrics") == METRICS_BEFORE_V3):
        expected["relation"]["voc.agent_metrics"] = METRICS_BEFORE_V3
    changes = list(compare(expected, actual))
    # A leftover historical CHECK can still reject traffic even if the new
    # constraint exists. Ignore unrelated archive tables, never remove them.
    issues = [r for r in changes if exact or r[0] in ("missing", "changed") or (
        r[:2] == ("extra", "constraint") and r[2].rsplit(".", 1)[0] in expected["relation"])]
    if issues:
        for issue in issues[:25]:
            print(*issue, file=sys.stderr)
        raise Blocked(f"{scope} schema mismatch ({len(issues)})")
    print(f"{scope} schema passed, {len(changes)} additional or renamed objects")


class RevisionBlocked(Blocked):
    """Waiting longer cannot make an incompatible release history safe."""

    exit_code = 42  # vip-schema-* podFailurePolicy


def history_matches(done, wanted):
    # Only a strict prefix can be completed by the pending web migration.
    shared = min(len(done), len(wanted))
    if done[:shared] != wanted[:shared]:
        raise RevisionBlocked("unknown, reordered or modified migration history")
    if len(done) > len(wanted):
        raise RevisionBlocked("database is ahead of this image; sync the latest GitOps revision")
    return len(done) == len(wanted)


def inspect_pending(cur, migrations, requirements):
    access = Preflight(cur)
    history = access.history()
    done = []
    if history:
        cur.execute('SELECT version,checksum FROM vip_release.history ORDER BY version COLLATE "C"')
        done = cur.fetchall()
        if not history_matches(done, [(name, digest) for name, digest, _ in migrations]):
            access.columns("vip_release.history", "INSERT", ("version", "checksum"))
    for name, _, _ in migrations[len(done):]:
        access.inspect(name, requirements[name])
    access.check()
    for steps in requirements.values():
        for step in steps:
            if step["op"] == "create_table" and not POLICY.get(step["table"]):
                raise Blocked(f"missing service policy for {step['table']}")
    return len(done), history, access


def execute_step(cur, step, statement, delegates):
    role = delegates.get(step.get("table"))
    if not role or step["op"] not in ("add_nullable", "create_index", "create_unique_nonnull_index"):
        cur.execute(statement)
        return
    cur.execute("SELECT current_user")
    original, = cur.fetchone()
    cur.execute(sql.SQL("SET LOCAL ROLE {}").format(identifier(role)))
    cur.execute(statement)
    # On SQL failure the transaction rolls back, including the role change.
    cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(original)))


def run(conn, scope, apply=False, *, exact=False, directory=ROOT / "migrations", preflight=False):
    if apply and preflight:
        raise Blocked("preflight must be read only")
    if (apply or preflight) and scope != "platform":
        raise Blocked("only platform accepts migrations")
    requirements = {}
    migrations = plan(directory, requirements=requirements) if apply or preflight else []
    applied = 0
    with conn, conn.cursor() as cur:
        if apply:
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        else:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute("SET LOCAL search_path = pg_catalog")
        cur.execute("SET LOCAL lock_timeout='5s'")
        cur.execute("SET LOCAL statement_timeout='30s'")
        if apply:
            # READ COMMITTED gives waiters a fresh history snapshot after the lock.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        if apply or preflight:
            applied, history, access = inspect_pending(cur, migrations, requirements)
            if preflight:
                grants = service_access(cur, mode="plan", creating=access.creating)
                print(f"privilege preflight passed, {len(migrations)-applied} pending migrations, "
                      f"{grants} grants on existing objects")
                return
            if not history:
                cur.execute("""CREATE TABLE vip_release.history (
                    version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL
                    DEFAULT clock_timestamp())""")
            for name, digest, statements in migrations[applied:]:
                for step, statement in zip(requirements[name], statements, strict=True):
                    execute_step(cur, step, statement, access.delegates)
                cur.execute("INSERT INTO vip_release.history(version,checksum) VALUES (%s,%s)", (name, digest))
        verify(cur, scope, exact=exact, upgrading=bool(applied))
        if apply:
            grants = service_access(cur, mode="apply")
        elif scope == "platform" and not exact:
            service_access(cur)
    if apply:
        print(f"committed {len(migrations)-applied} migrations, {grants} service grants")


def wait_for_release(conn, *, attempts=24):
    """Independent Argo applications must not race the web writer."""
    wanted = [(name, digest) for name, digest, _ in plan(ROOT / "migrations")]
    for attempt in range(attempts):
        with conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL statement_timeout='10s'")
            cur.execute("SELECT to_regclass('vip_release.history')")
            if cur.fetchone()[0]:
                cur.execute('SELECT version,checksum FROM vip_release.history ORDER BY version COLLATE "C"')
                if history_matches(cur.fetchall(), wanted):
                    verify(cur, "platform")
                    # Web may still be reconciling ACLs with unchanged version history.
                    try:
                        service_access(cur)
                    except AccessBlocked:
                        if attempt + 1 == attempts:
                            raise
                    else:
                        return
        if attempt + 1 < attempts:
            time.sleep(5)
    raise Blocked("platform migration is pending")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("apply", "check", "ci", "export", "wait", "preflight"))
    parser.add_argument("scope", choices=SCOPES)
    args = parser.parse_args()
    dsn = (Path("/run/db/dsn").read_text().strip() if args.mode in ("apply", "check", "wait", "preflight")
           else os.environ["DATABASE_URL"])
    if not dsn:
        raise Blocked("empty database connection")
    with closing(psycopg2.connect(dsn, connect_timeout=5, application_name="vip-db-release")) as conn:
        if args.mode == "wait":
            if args.scope != "platform":
                raise Blocked("expected platform")
            wait_for_release(conn)
        elif args.mode == "export":
            with conn, conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                print(json.dumps(snapshot(cur, args.scope), sort_keys=True, indent=1))
        else:
            run(conn, args.scope, args.mode == "apply", exact=args.mode == "ci", preflight=args.mode == "preflight")


if __name__ == "__main__":
    try:
        main()
    except psycopg2.Error as exc:
        sys.exit("DB release failed: " + (exc.pgcode or type(exc).__name__))
    except RevisionBlocked as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(exc.exit_code)
    except Blocked as exc:
        sys.exit(str(exc))
