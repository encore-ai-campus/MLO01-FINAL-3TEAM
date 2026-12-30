"""Check the actual writer's effective rights before touching any migration target.

Use validated plan metadata and catalog values only. Never parse user SQL, log
connection details, switch roles or change grants here.
"""


class Blocked(Exception):
    pass


class Preflight:
    def __init__(self, cursor):
        self.cur = cursor
        self.version = "history"
        self.errors = {}
        self.creating = set()

    def fail(self, target, missing):
        self.errors[f"{self.version} {target} requires {missing}"] = None

    def check(self):
        if self.errors:
            raise Blocked("DB privilege preflight blocked: " + "; ".join(self.errors)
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

    def owner(self, name, *, replace=False):
        self.schema(name.split(".")[0])
        relation = self.relation(name)
        if not relation:
            if not replace and name not in self.creating:
                self.fail(name, "existing relation")
        elif not relation[1]:
            self.fail(name, "OWNER")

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
                self.owner(target)
            elif op in ("create_index", "create_unique_nonnull_index"):
                self.schema(target.split(".")[0], create=True)
                self.owner(target)
            elif op == "install_notion_gmail_v1":
                self.schema("public", create=True)
                self.owner("public.ticket_message")
                self.owner("voc.notion_gmail_delivery", replace=True)
                self.owner("voc.notion_gmail_thread", replace=True)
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
