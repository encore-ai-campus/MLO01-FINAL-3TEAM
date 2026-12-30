"""Destructive integration checks, exclusively for the disposable CI database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import os
from tempfile import TemporaryDirectory

import psycopg2

from .runner import Blocked, ROOT, ddl, run, wait_for_release


def connect():
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    if conn.info.dbname != "vip_migration_ci" or conn.info.host not in ("127.0.0.1", "localhost"):
        raise RuntimeError("expected isolated vip_migration_ci on loopback")
    return conn


def apply():
    with closing(connect()) as conn:
        run(conn, "platform", True)


def seed_reply(execute):
    """One historical direct reply in the disposable platform fixture."""
    return execute("""
        DO $$
        DECLARE
            d uuid := gen_random_uuid(); c uuid := gen_random_uuid();
            ch uuid := gen_random_uuid(); e uuid := gen_random_uuid();
        BEGIN
            INSERT INTO domain(domain_id,name) VALUES(d,'migration');
            INSERT INTO company(company_id,domain_id,email_domain) VALUES(c,d,'migration.invalid');
            INSERT INTO channel(channel_id,company_id,type,name) VALUES(ch,c,'gmail','migration');
            INSERT INTO voc.ticket_source_connection VALUES('fixture','gmail','account','',c,ch);
            INSERT INTO voc.bronze_message VALUES(e,'fixture','gmail','account','original','qa',now(),'{}','{}');
            INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,
                source_connection_id,source_message_id,source_conversation_id,message_kind,sender_ref,
                body_text,body_version,received_at,source_metadata_json)
            VALUES(4,e,'fixture','gmail','account','original','thread','customer_inquiry',
                   'customer@example.invalid','question',1,now(),'{"label_ids":[],"to_addresses":[]}');
        END $$;
        INSERT INTO ticket_message(ticket_id,body,sender_type,message_type,delivery_status,
                                   created_at,sent_at,provider_message_id)
        SELECT ticket_id,'legacy reply','staff','reply','sent',now(),now(),'legacy-id'
        FROM ticket_message WHERE body='question' RETURNING ticket_message_id
    """)


def check_reply(conn, message_id):
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT ticket_id FROM ticket_message WHERE ticket_message_id=%s
            AND body='legacy reply' AND delivery_status='sent' AND provider_message_id='legacy-id'
            AND sent_at IS NOT NULL AND delivery_route IS NULL AND delivery_started_at IS NULL
            AND delivery_recorded_at IS NULL AND retry_of_message_id IS NULL""", (message_id,))
        ticket_id, = cur.fetchone()
        insert = """INSERT INTO ticket_message(ticket_id,body,sender_type,message_type,created_at,
                    delivery_route,retry_of_message_id) VALUES(%s,'fixture','staff','reply',now(),%s,%s)"""
        cur.execute(insert, (ticket_id, "gmail_mcp", message_id))
        for route, parent, error in (
            ("unsupported", None, psycopg2.errors.CheckViolation),
            ("discord_mcp", "00000000-0000-0000-0000-000000000000", psycopg2.errors.ForeignKeyViolation),
            ("notion_gmail_send", message_id, psycopg2.errors.UniqueViolation),
        ):
            cur.execute("SAVEPOINT rejected_reply")
            try:
                cur.execute(insert, (ticket_id, route, parent))
            except error:
                cur.execute("ROLLBACK TO rejected_reply")
            else:
                raise AssertionError("invalid reply accepted")


def main():
    with closing(connect()) as conn:
        def execute(statement):
            with conn, conn.cursor() as cur:
                cur.execute(statement)
                if cur.description:
                    return cur.fetchone()[0]

        def rejected(**kwargs):
            try:
                run(conn, "platform", True, **kwargs)
            except Blocked:
                return
            raise AssertionError("migration should have stopped")

        run(conn, "platform", exact=True)
        message_id = seed_reply(execute)
        execute("CREATE SCHEMA vip_release; DROP TABLE voc.collection_audit; DROP INDEX public.agent_deadlines")
        rejected()
        try:
            wait_for_release(conn, attempts=1)
        except Blocked:
            pass
        else:
            raise AssertionError("worker should wait for schema writer")
        assert execute("SELECT to_regclass('voc.collection_audit') IS NULL AND "
                       "to_regclass('vip_release.history') IS NULL")
        execute("CREATE INDEX agent_deadlines ON public.ticket(agent_deadline_at,ticket_id) "
                "WHERE agent_deadline_at IS NOT NULL")
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _: apply(), range(3)))
        wait_for_release(conn, attempts=1)
        run(conn, "platform", True, exact=True)
        check_reply(conn, message_id)
        assert execute("SELECT count(*) FROM vip_release.history") == len(list((ROOT / "migrations").glob("*.json")))
        execute("ALTER TABLE voc.collection_audit ADD CONSTRAINT unexpected CHECK (lane <> 'recent')")
        rejected()
        execute("ALTER TABLE voc.collection_audit DROP CONSTRAINT unexpected")
        execute("UPDATE vip_release.history SET checksum='modified'")
        rejected()
        execute("TRUNCATE vip_release.history")
        with TemporaryDirectory() as path:
            Path(path, "V0001__rollback.json").write_text(
                '[{"op":"add_nullable","table":"public.ticket","name":"temp_flag","type":"boolean"},'
                '{"op":"create_index","table":"public.ticket","name":"temp_idx","columns":["no_such_column"]}]')
            try:
                run(conn, "platform", True, directory=Path(path))
            except psycopg2.errors.UndefinedColumn:
                pass
            else:
                raise AssertionError("SQL failure not detected")
        assert not execute("SELECT count(*) FROM pg_attribute WHERE attrelid='public.ticket'::regclass "
                           "AND attname='temp_flag'")
        assert execute("SELECT count(*) FROM vip_release.history") == 0
        for step in ({"op": "drop", "table": "voc.ticket"},
                     {"op": "add_nullable", "table": "public.ticket_message", "type": "text",
                      "name": "route", "choices": []},
                     {"op": "add_nullable", "table": "public.ticket_message", "type": "uuid",
                      "name": "retry", "references_self": "other.id"},
                     {"op": "create_unique_nonnull_index", "table": "public.ticket_message",
                      "name": "idx", "column": "retry", "where": "true"},
                     {"op": "add_nullable", "table": "voc.ticket", "type": "text;", "name": "flag"},
                     {"op": "add_nullable", "table": "voc.ticket", "type": "text", "name": "flag;--"}):
            try:
                ddl(step)
            except Blocked:
                continue
            raise AssertionError("unsafe plan")
    print("migration concurrency, replay, rollback, drift and plan checks passed")


if __name__ == "__main__":
    main()
