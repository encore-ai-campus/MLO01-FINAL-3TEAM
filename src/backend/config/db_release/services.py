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
    **{f"evaluation.{name}": {"vip_eval_writer": {"SELECT": (), "INSERT": ()}}
       for name in ("agent_version", "environment_version")},
    "evaluation.evaluation_run": {"vip_eval_writer": {
        "SELECT": (), "INSERT": ("run_id", "agent_version", "environment_version", "git_commit_sha",
                                 "dirty", "comparable", "mode", "selection", "expected_count"),
        "UPDATE": ("status", "finished_at", "cost_usd")}},
    "evaluation.evaluation_case": {"vip_eval_writer": {
        "SELECT": (), "INSERT": ("run_id", "case_id", "scenario", "snapshot"),
        "UPDATE": ("status", "execution_result", "latency_ms", "task_success")}},
    "evaluation.evaluation_score": {"vip_eval_writer": {
        "SELECT": (), "INSERT": (), "UPDATE": ("score", "status", "details", "evaluation_reason")}},
    **{f"evaluation.v_evaluation_{name}": {"vip_eval_grafana": {"SELECT": ()}}
       for name in ("summary", "metrics", "failures", "cases")},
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


def check_evaluation_access(cur):
    """Reject effective excess privileges without changing existing grants."""
    cur.execute("""
        SELECT r.rolname,n.nspname,c.relname,a.attname,priv.action
        FROM pg_roles r CROSS JOIN pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
        CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('REFERENCES')) priv(action)
        WHERE r.rolname IN ('vip_eval_writer','vip_eval_grafana')
          AND c.relkind IN ('r','p','v','m','f')
          AND (n.nspname='evaluation' OR
               (n.nspname='public' AND c.relname IN ('ticket','ticket_message')))
          AND has_column_privilege(r.oid,c.oid,a.attnum,priv.action)
    """)
    for role, schema, table, column, action in cur.fetchall():
        target = f"{schema}.{table}"
        allowed = POLICY.get(target, {}).get(role, {}).get(action)
        if allowed is None or (allowed and column not in allowed):
            raise AccessBlocked(f"{role} unexpected {action} on {target}.{column}")
    cur.execute("""
        SELECT r.rolname FROM pg_roles r
        WHERE r.rolname IN ('vip_eval_writer','vip_eval_grafana')
          AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls
            OR has_schema_privilege(r.oid,to_regnamespace('evaluation'),'CREATE')
            OR EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
                 WHERE (n.nspname='evaluation' OR
                       (n.nspname='public' AND c.relname IN ('ticket','ticket_message')))
                   AND c.relkind IN ('r','p','v','m','f')
                   AND has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE,TRIGGER')))
    """)
    for role, in cur.fetchall():
        raise AccessBlocked(f"{role} unexpected administrative or destructive privileges")


def service_access(cur, *, mode="verify", creating=()):
    """Plan without writes, reconcile as the writer, or check as a reader."""
    if mode not in ("plan", "apply", "verify"):
        raise ValueError("invalid service ACL operation")
    cur.execute("SELECT oid FROM pg_roles WHERE rolname=current_user")
    writer, = cur.fetchone()
    check_evaluation_access(cur)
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
