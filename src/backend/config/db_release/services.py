"""Effective PostgreSQL ACLs for the platform image, independent of DDL history."""
from psycopg2 import sql

from .privileges import Blocked


class AccessBlocked(Blocked):
    pass


COLLECTORS = ("mcp_discord", "mcp_gmail", "mcp_notion")
WRITES = {"SELECT": (), "INSERT": (), "UPDATE": ()}
# Empty tuples mean table-level access. MCP startup checks table privileges.
# Only these explicit grants are allowed. No role, PUBLIC or default ACL changes.
POLICY = {
    "voc.collection_audit": {role: WRITES for role in COLLECTORS},
    "voc.mcp_stream": {
        **{role: WRITES for role in COLLECTORS},
        "voc": {"SELECT": (), "UPDATE": ("enabled", "revision", "state")},
    },
    "voc.notion_form_contact": {"mcp_notion": WRITES, "voc": {"SELECT": ()}},
    "voc.notion_gmail_thread": {"mcp_gmail": {"SELECT": ()}},
    "public.ticket": {
        "voc_live_classifier": {"SELECT": ("manually_closed_at",), "UPDATE": ("sentiment",)},
    },
    "public.ticket_message": {"voc_live_classifier": {"SELECT": ("body_version",)}},
}


def missing(cur, role_id, oid, action, columns):
    """Return None when effective rights (including inherited access) suffice."""
    if not columns:
        cur.execute("SELECT has_table_privilege(%s,%s,%s)", (role_id, oid, action))
        return None if cur.fetchone()[0] else ()
    cur.execute("""SELECT attname FROM pg_attribute WHERE attrelid=%s AND attnum>0
        AND NOT attisdropped AND has_column_privilege(%s,attrelid,attnum,%s)""",
                (oid, role_id, action))
    allowed = {name for name, in cur.fetchall()}
    return tuple(col for col in columns if col not in allowed) or None


def service_access(cur, *, mode="verify", creating=()):
    """Plan without writes, reconcile as the writer, or check as a reader."""
    if mode not in ("plan", "apply", "verify"):
        raise ValueError("invalid service ACL operation")
    cur.execute("SELECT oid FROM pg_roles WHERE rolname=current_user")
    writer, = cur.fetchone()
    problems, grants = [], []
    for target, services in POLICY.items():
        schema, table = target.split(".")
        cur.execute("""SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=%s AND c.relname=%s AND c.relkind IN ('r','p','v')""", (schema, table))
        obj = cur.fetchone()
        if not obj and not (mode == "plan" and target in creating):
            problems.append(f"{target} missing relation")
            continue
        for role, rules in services.items():
            cur.execute("""SELECT oid,rolcanlogin AND NOT rolsuper,
                has_database_privilege(oid,current_database(),'CONNECT'),
                has_schema_privilege(oid,%s,'USAGE') FROM pg_roles WHERE rolname=%s""",
                        (schema, role))
            subject = cur.fetchone()
            if not subject or not all(subject[1:]):
                problems.append(f"{role} requires non-superuser LOGIN, CONNECT and {schema} USAGE")
                continue
            if not obj:
                continue
            for action, columns in rules.items():
                if action not in ("SELECT", "INSERT", "UPDATE"):
                    raise Blocked("unsupported service privilege")
                cols = missing(cur, subject[0], obj[0], action, columns)
                if cols is None:
                    continue
                descriptor = action + (" (" + ",".join(cols) + ")" if cols else "")
                if mode == "verify":
                    problems.append(f"{role} needs {descriptor} on {target}")
                    continue
                grantable = missing(cur, writer, obj[0], action + " WITH GRANT OPTION", cols)
                if grantable is not None:
                    problems.append(f"owner must grant {descriptor} on {target} to {role}")
                    continue
                fields = sql.SQL(" ({})").format(sql.SQL(",").join(map(sql.Identifier, cols))) if cols else sql.SQL("")
                grants.append(sql.SQL("GRANT {}{} ON TABLE {} TO {}").format(
                    sql.SQL(action), fields, sql.Identifier(schema, table), sql.Identifier(role)))
    if problems:
        raise AccessBlocked("Service ACL blocked: " + "; ".join(problems))
    if mode == "apply":
        for grant in grants:
            cur.execute(grant)
        service_access(cur)
    return len(grants)
