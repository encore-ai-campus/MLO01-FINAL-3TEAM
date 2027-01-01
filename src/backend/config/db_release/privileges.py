"""Check the actual writer's effective rights before touching any migration target.

Use validated plan metadata and catalog values only. Never parse user SQL, log
connection details, switch roles or change grants here.
"""


import json
import os


def report_preflight(errors):
    """Only write structured plan metadata to the Kubernetes termination file."""
    if not os.environ.get("KUBERNETES_SERVICE_HOST"):
        return
    # Leave headroom below Kubernetes' 4096-byte per-container limit.
    rows = []
    for version, target, missing in errors:
        row = [version.split("__")[0], target.split("(")[0], missing]
        if len(json.dumps(rows + [row])) > 4000:
            break
        rows.append(row)
    try:
        # Never create a file on a local runner or follow a symlink.
        with open("/dev/termination-log", "w", encoding="ascii",
                  opener=lambda path, _: os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)) as report:
            json.dump({"vip_preflight": rows}, report)
    except OSError:
        # Reporting must not mask a blocked migration.
        pass


class Blocked(Exception):
    pass


class Preflight:
    def __init__(self, cursor):
        self.cur = cursor
        self.version = "history"
        self.errors = {}
        self.creating = set()
        self.delegates = {}

    def fail(self, target, missing):
        self.errors[(self.version, target, missing)] = None

    def check(self):
        if self.errors:
            report_preflight(self.errors)
            messages = (f"{version} {target} requires {missing}" for version, target, missing in self.errors)
            raise Blocked("DB privilege preflight blocked: " + "; ".join(messages)
                          + ". Review pending objects with the DBA before retrying.")

    def schema(self, schema, *, create=False):
        self.cur.execute("""SELECT has_schema_privilege(oid,'USAGE'), has_schema_privilege(oid,'CREATE')
            FROM pg_namespace WHERE nspname=%s""", (schema,))
        rights = self.cur.fetchone()
        if not rights:
            self.fail(schema, "existing schema")
        elif not rights[0]:
            self.fail(schema, "schema USAGE")
        if create and rights and not rights[1]:
            self.fail(schema, "schema CREATE")
        return bool(rights and rights[0])

    def relation(self, name):
        self.cur.execute("""SELECT c.oid, pg_has_role(c.relowner, 'USAGE')
            FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
            WHERE n.nspname=%s AND c.relname=%s""", name.split("."))
        return self.cur.fetchone()

    def delegate(self, name, oid, *, index=False):
        # A DBA may dedicate one NOLOGIN owner to a single table. Do not
        # impersonate an application login or an owner of unrelated tables.
        schema, table = name.split(".")
        role = f"vip_ddl_{schema}_{table}"
        if len(role) > 63:
            return False
        self.cur.execute("""SELECT r.rolname FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner
            WHERE c.oid=%s AND c.relkind='r' AND r.rolname=%s
              AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                       OR r.rolreplication OR r.rolbypassrls)
              AND pg_has_role(r.oid,'SET')
              AND has_schema_privilege(r.oid,c.relnamespace,'USAGE')
              AND (NOT %s OR has_schema_privilege(r.oid,c.relnamespace,'CREATE'))
              AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
              AND NOT EXISTS (SELECT FROM pg_class other WHERE other.relowner=r.oid
                              AND other.oid<>c.oid AND other.relkind IN ('r','p','v','m','f'))
              AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspowner=r.oid)
              AND NOT EXISTS (SELECT FROM pg_proc WHERE proowner=r.oid)""", (oid, role, index))
        if not self.cur.fetchone():
            return False
        self.delegates[name] = role
        return True

    def owner(self, name, *, replace=False, typed=False, index=False):
        self.schema(name.split(".")[0])
        relation = self.relation(name)
        if not relation:
            if not replace and name not in self.creating:
                self.fail(name, "existing relation")
        elif not relation[1] and not (typed and self.delegate(name, relation[0], index=index)):
            self.fail(name, "OWNER")
        elif index and relation[1]:
            self.schema(name.split(".")[0], create=True)

    def language(self, name):
        self.cur.execute("SELECT has_language_privilege(oid,'USAGE') FROM pg_language WHERE lanname=%s",
                         (name,))
        if self.cur.fetchone() != (True,):
            self.fail(name, "language USAGE")

    def columns(self, table, privilege, columns):
        # Explicit column grants may be narrower than a table-level grant.
        relation = self.relation(table)
        if not relation:
            self.fail(table, "existing relation")
            return
        self.cur.execute("""SELECT attname FROM pg_attribute
            WHERE attrelid=%s AND attnum>0 AND NOT attisdropped
            AND has_column_privilege(attrelid,attnum,%s)""", (relation[0], privilege))
        missing = sorted(set(columns) - {name for name, in self.cur.fetchall()})
        if missing:
            self.fail(table, f"{privilege} ({','.join(missing)})")

    def history(self):
        exists = self.relation("vip_release.history") is not None
        self.schema("vip_release", create=not exists)
        if exists:
            self.columns("vip_release.history", "SELECT", ("version", "checksum"))
        self.check()
        return exists

    def functions(self, signatures, *, trigger=None):
        # Replacing an existing function needs the effective owner of its
        # exact overload. A missing function is created by this migration.
        if not self.schema("voc", create=True):
            return
        for signature in signatures:
            self.cur.execute("""SELECT pg_has_role(proowner,'USAGE'), has_function_privilege(oid,'EXECUTE')
                FROM pg_proc WHERE oid=to_regprocedure(%s)""", (signature,))
            rights = self.cur.fetchone()
            if rights and not rights[0]:
                self.fail(signature, "OWNER")
            if rights and signature == trigger and not rights[1]:
                self.fail(signature, "EXECUTE")

    def inspect(self, version, steps):
        self.version = version
        for step in steps:
            op = step["op"]
            target = step.get("table")
            if op == "create_table":
                self.schema(target.split(".")[0], create=True)
                if not self.relation(target):
                    self.creating.add(target)
            elif op == "add_nullable":
                self.owner(target, typed=True)
            elif op in ("create_index", "create_unique_nonnull_index"):
                self.owner(target, typed=True, index=True)
            elif op == "install_notion_gmail_v1":
                self.schema("public", create=True)
                self.owner("public.ticket_message")
                self.owner("voc.notion_gmail_delivery", replace=True)
                self.owner("voc.notion_gmail_thread", replace=True)
                if not self.relation("voc.notion_gmail_thread"):
                    self.creating.add("voc.notion_gmail_thread")
                self.language("plpgsql")
                relation = self.relation("public.ticket_message")
                if relation:
                    self.cur.execute("SELECT has_table_privilege(%s,'TRIGGER')", (relation[0],))
                    if not self.cur.fetchone()[0]:
                        self.fail("public.ticket_message", "TRIGGER")
                trigger = "voc.retry_notion_gmail_pending()"
                self.functions(("voc.project_ticket(uuid)", trigger), trigger=trigger)
            elif op == "install_agent_always_on_v1":
                self.schema("public")
                self.language("sql")
                self.language("plpgsql")
                self.functions(("voc.agent_open_at(timestamptz)", "voc.route_agent_input()",
                                "voc.agent_step(uuid,uuid,uuid,bigint,uuid,uuid,text,text,uuid[])",
                                "voc.agent_service_handoff(uuid,uuid,bigint,text)"))
            elif op == "install_agent_evidence_v1":
                self.language("plpgsql")
                self.owner("voc.agent_call")
                # V0008 can still be pending during preflight, before decide_result exists.
                self.cur.execute("SELECT has_table_privilege(to_regclass('voc.agent_run'),'SELECT')")
                if self.cur.fetchone() != (True,):
                    self.fail("voc.agent_run", "SELECT")
                self.schema("voc_monitor", create=True)
                self.owner("voc_monitor.agent_decisions_calls", replace=True)
            elif op == "install_agent_end_v1":
                self.language("plpgsql")
                self.owner("voc.agent_run")
                self.schema("voc_monitor", create=True)
                self.owner("voc_monitor.agent_decisions_calls", replace=True)
                self.functions(("voc.agent_step(uuid,uuid,uuid,bigint,uuid,uuid,text,text,uuid[])",
                                "voc.agent_deadline_decision(uuid,uuid,timestamptz)"))
            elif op == "install_agent_question_limit_v1":
                self.language("plpgsql")
                self.owner("public.ticket")
                self.owner("voc.agent_handoff")
                self.functions(("voc.agent_step(uuid,uuid,uuid,bigint,uuid,uuid,text,text,uuid[])",))
            elif op == "install_agent_decision_v1":
                self.language("plpgsql")
                self.owner("voc.agent_call")
                self.owner("voc.agent_run")
                self.schema("voc_monitor", create=True)
                self.owner("voc_monitor.agent_decisions", replace=True)
            elif op == "install_mcp_stream_v1":
                self.schema("voc", create=True)
                if self.relation("voc.mcp_stream"):
                    self.owner("voc.mcp_stream")
                else:
                    self.creating.add("voc.mcp_stream")
            elif op == "install_evaluation_cases":
                self.schema("evaluation", create=True)
                name = "evaluation.v_evaluation_cases"
                if not self.relation(name):
                    self.creating.add(name)
                else:
                    self.owner(name, replace=True)
            elif op == "install_evaluation_v1":
                self.schema("evaluation", create=True)
                self.language("plpgsql")
                for table in ("agent_version", "environment_version", "evaluation_run",
                              "evaluation_case", "evaluation_score", "v_evaluation_summary",
                              "v_evaluation_metrics", "v_evaluation_failures"):
                    name = "evaluation." + table
                    if not self.relation(name):
                        self.creating.add(name)
                    elif table.startswith("v_"):
                        self.owner(name, replace=True)
                    elif not self.relation(name)[1]:
                        self.fail(name, "OWNER")
            elif op == "install_ticket_read_all_v1":
                self.columns("public.permission", "INSERT", ("code", "name"))
                self.columns("public.permission", "SELECT", ("code",))  # ON CONFLICT (code)
            elif op == "install_assignment_rules_v1":
                self.language("plpgsql")
                self.owner("public.company")
                self.owner("public.team")
                # Same resolution order as assignment_rules_v1.sql.
                policy = "public.staff_assignment_policy"
                self.owner(policy if self.relation(policy) else "voc.staff_assignment_policy")
                self.columns("public.permission", "INSERT", ("code", "name"))
                self.columns("public.permission", "SELECT", ("code",))  # ON CONFLICT (code)
            else:
                raise Blocked("missing migration privilege requirements")
