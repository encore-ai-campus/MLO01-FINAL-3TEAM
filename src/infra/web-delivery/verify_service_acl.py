"""Run last, only against the disposable PostgreSQL 16 upgrade fixture."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import psycopg2
from psycopg2 import sql

from config.db_release.runner import Blocked, ROOT, run, wait_for_release
from config.db_release.services import COLLECTORS, service_access


@contextmanager
def blocked(reason):
    try:
        yield
    except Blocked as error:
        if reason not in str(error):
            raise
    else:
        raise AssertionError(f"should block {reason}")


def exercise(conn):
    if conn.info.host not in ("localhost", "127.0.0.1") or conn.info.dbname != "vip_upgrade_ci":
        raise Blocked("expected isolated vip_upgrade_ci on loopback")

    def execute(statement):
        with conn, conn.cursor() as cur:
            cur.execute(statement)
            if cur.description:
                row = cur.fetchone()
                return row[0] if row else None

    @contextmanager
    def login(role):
        # SET ROLE as postgres alone could mask a missing SET membership.
        execute(sql.SQL("SET SESSION AUTHORIZATION {}").format(sql.Identifier(role)))
        try:
            yield
        finally:
            execute("RESET SESSION AUTHORIZATION")

    with login("voc"):
        execute("SELECT * FROM voc.mcp_stream LIMIT 0")
        execute("UPDATE voc.mcp_stream SET enabled=false,revision=revision+1,state='off' WHERE false")
        assert not execute("SELECT has_table_privilege('voc.mcp_stream','DELETE,INSERT,UPDATE,TRUNCATE')")
        assert not execute("SELECT has_column_privilege('voc.mcp_stream','provider','UPDATE')")
    for role in COLLECTORS:
        with login(role):
            execute("""INSERT INTO voc.mcp_stream
                (source_company_id, source_connection_id, stream, provider, route_connection, route_channel)
                VALUES ('test','test','test','test','test','test')
                ON CONFLICT (source_company_id,source_connection_id,stream)
                DO UPDATE SET revision=mcp_stream.revision+1 RETURNING id""")
            assert not execute("SELECT has_table_privilege('voc.mcp_stream','DELETE,TRUNCATE')")
    with login("voc_live_classifier"):
        execute("SELECT manually_closed_at FROM public.ticket LIMIT 0")
        execute("UPDATE public.ticket SET sentiment=NULL WHERE false")
    assert not execute("SELECT has_table_privilege('voc_live_classifier','voc.mcp_stream','SELECT,INSERT,UPDATE')")
    execute("""CREATE ROLE vip_test_writer NOINHERIT;
               CREATE ROLE vip_test_reader NOINHERIT;
               GRANT USAGE ON SCHEMA vip_release TO vip_test_reader;
               GRANT SELECT(version,checksum) ON vip_release.history TO vip_test_reader;
               CREATE ROLE vip_ddl_public_team NOLOGIN;
               GRANT USAGE ON SCHEMA vip_release, voc, public TO vip_test_writer;
               GRANT SELECT(version,checksum), INSERT(version,checksum) ON vip_release.history TO vip_test_writer;
               ALTER TABLE voc.mcp_stream OWNER TO vip_test_writer;
               REVOKE UPDATE (enabled) ON voc.mcp_stream FROM voc""")
    # Drift must stop both the read-only init container and the writer.
    for privilege, target, role in (
        ("SELECT", "public.ticket", "vip_eval_grafana"),
        ("SELECT (body)", "public.ticket_message", "vip_eval_writer"),
        ("UPDATE", "evaluation.agent_version", "vip_eval_writer"),
        ("UPDATE (judge_model)", "evaluation.environment_version", "vip_eval_writer"),
        ("DELETE", "evaluation.evaluation_case", "vip_eval_grafana"),
    ):
        execute(f"GRANT {privilege} ON {target} TO {role}")
        for preflight in (True, False):
            with blocked(f"{role} unexpected"):
                run(conn, "platform", apply=not preflight, preflight=preflight)
        execute(f"REVOKE {privilege} ON {target} FROM {role}")
    run(conn, "platform", preflight=True)
    with login("vip_test_reader"):
        with blocked("voc needs UPDATE (enabled)"):
            wait_for_release(conn, attempts=1)
    with login("vip_test_writer"):
        run(conn, "platform", preflight=True)
        assert not execute("SELECT has_column_privilege('voc','voc.mcp_stream','enabled','UPDATE')")
        run(conn, "platform", apply=True)
    with login("vip_test_reader"):
        wait_for_release(conn, attempts=1)
        assert not execute("SELECT has_schema_privilege('voc','USAGE')")
    with login("vip_test_writer"):
        with conn, conn.cursor() as cur:
            assert service_access(cur, mode="apply") == 0
    execute("REVOKE USAGE ON SCHEMA voc FROM mcp_notion")
    with blocked("mcp_notion requires"):
        run(conn, "platform", apply=True)
    execute("GRANT USAGE ON SCHEMA voc TO mcp_notion")
    execute("ALTER ROLE mcp_notion NOLOGIN")
    with blocked("mcp_notion requires"):
        run(conn, "platform")
    execute("ALTER ROLE mcp_notion LOGIN")

    with TemporaryDirectory() as path:
        directory = Path(path)
        for old in (ROOT / "migrations").glob("*.json"):
            copyfile(old, directory / old.name)
        version = len(list(directory.iterdir())) + 1
        pending = directory / f"V{version:04d}__team.json"
        pending.write_text(json.dumps([{"op": "create_table", "table": "voc.unapproved",
                                        "columns": {"id": "uuid"}, "primary_key": ["id"]}]))
        with blocked("missing service policy"):
            run(conn, "platform", apply=True, directory=directory)
        pending.write_text(json.dumps([{"op": "add_nullable", "table": "public.team",
                                        "name": "assignment_overrides", "type": "jsonb"}]))
        execute("""ALTER TABLE public.team DROP COLUMN assignment_overrides;
                   ALTER TABLE public.team OWNER TO vip_ddl_public_team""")
        with login("vip_test_writer"), blocked("public.team requires OWNER"):
            run(conn, "platform", preflight=True, directory=directory)
        execute("""GRANT vip_ddl_public_team TO vip_test_writer WITH INHERIT FALSE, SET TRUE;
                   CREATE TABLE public.unrelated (id int);
                   ALTER TABLE public.unrelated OWNER TO vip_ddl_public_team""")
        with login("vip_test_writer"), blocked("public.team requires OWNER"):
            run(conn, "platform", apply=True, directory=directory)
        execute("""DROP TABLE public.unrelated;
                   REVOKE SELECT ON voc.notion_gmail_thread FROM mcp_gmail;
                   REVOKE UPDATE (enabled) ON voc.mcp_stream FROM voc""")
        with login("vip_test_writer"):
            for preflight in (True, False):
                with blocked("owner must grant SELECT on voc.notion_gmail_thread"):
                    run(conn, "platform", apply=not preflight, preflight=preflight, directory=directory)
            assert execute("SELECT count(*) FROM vip_release.history") == version - 1
            assert not execute("""SELECT EXISTS (SELECT FROM pg_attribute
                WHERE attrelid='public.team'::regclass AND attname='assignment_overrides')""")
            assert not execute("SELECT has_column_privilege('voc','voc.mcp_stream','enabled','UPDATE')")
        prepare = Path(__file__).with_name("prepare-v0004-service-access.sql").read_text()
        execute("REVOKE SELECT,INSERT,UPDATE ON voc.notion_form_contact FROM mcp_notion")
        execute("""ALTER TABLE voc.notion_form_contact OWNER TO voc;
                   ALTER VIEW voc.notion_gmail_thread OWNER TO voc;
                   GRANT SELECT ON voc.notion_gmail_delivery, voc.ticket_source_connection TO voc""")
        with login("vip_test_writer"):
            try:
                execute(prepare)
            except psycopg2.errors.RaiseException as exc:
                assert "effective ownership" in str(exc)
            else:
                raise AssertionError("non-owner ran the V0004 preparation")
        with login("voc"):
            for _ in range(2):
                execute(prepare)
        with login("mcp_notion"):
            execute("SELECT * FROM voc.notion_form_contact LIMIT 0")
            assert not execute("SELECT has_table_privilege('voc.notion_form_contact','DELETE')")
        with login("mcp_gmail"):
            execute("SELECT * FROM voc.notion_gmail_thread LIMIT 0")
            assert not execute("SELECT has_table_privilege('voc.notion_form_contact','SELECT')")
            assert not execute("SELECT has_table_privilege('voc.notion_gmail_thread','UPDATE,INSERT,DELETE')")
        with login("vip_test_writer"):
            run(conn, "platform", preflight=True, directory=directory)
            run(conn, "platform", apply=True, directory=directory)
            assert execute("SELECT current_user") == "vip_test_writer"
            assert execute("SELECT count(*) FROM vip_release.history") == version
            assert execute("SELECT has_column_privilege('voc','voc.mcp_stream','enabled','UPDATE')")
            run(conn, "platform", apply=True, directory=directory)
    print("service login, least privilege, drift, owner delegation, rollback and retry passed")


if __name__ == "__main__":
    with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db:
        exercise(db)
