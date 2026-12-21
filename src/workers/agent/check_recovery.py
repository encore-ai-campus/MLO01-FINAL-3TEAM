"""Boundary and lost-response checks for test_agent_schema.sh's private DB."""
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg

from collector.events import event_id, make_event
from collector.pipeline import record_bronze
from collector.silver import store_silver
from collector.spool import CaptureStore


def deadline_checks(dsn, tenant, ticket, root):
    now = datetime(2026, 12, 24, 5, tzinfo=timezone.utc)
    ms = timedelta(milliseconds=1)
    query = "SELECT voc.agent_deadline_decision(%s,%s,%s)"

    def decision(at):
        with psycopg.connect(dsn) as db:
            return db.execute(query, (tenant, ticket, at)).fetchone()[0]

    def event(ident, received, owner="883"):
        msg = {"id": ident, "channel_id": "880", "content": "test", "author": {"id": owner}}
        e = make_event("discord", root[0], ident, "discord_history", msg,
                       channel_id="880", is_thread=True, form_root="881", form_parent=root[1], form_requester=owner)
        e.update(company_id="discord-closure", received_at=received.isoformat(),
                 event_id=event_id("discord-closure", "discord", root[0], ident))
        return e

    store = CaptureStore(Path("."), dsn=dsn)
    with psycopg.connect(dsn, autocommit=True) as db:
        for state, end in [("WAITING_CUSTOMER", "EXPIRED"), ("ANSWERED", "CLOSED")]:
            db.execute("UPDATE ticket SET agent_state=%s, agent_deadline_at=%s WHERE ticket_id=%s",
                       (state, now, ticket))
            assert decision(now - ms) == "KEEP"
            assert decision(now) == end
        assert store.stage(event("890", now, "883"))
        assert store.stage(event("891", now - ms, "999"))
        assert store.stage(event("892", now + ms))
        assert decision(now + ms) == "CLOSED"
        earlier = event("893", now - ms)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db.transaction():
                assert store._insert(db, earlier)
                future = pool.submit(decision, now)
                assert db.execute(query, (tenant, ticket, now)).fetchone()[0] == "WAIT_FOR_SILVER"
            assert future.result(timeout=5) == "WAIT_FOR_SILVER"
        with store.claim() as staged:
            assert staged["event_id"] == earlier["event_id"]
        # Simulate Kafka acknowledgement before Bronze is visible.
        row = db.execute("SELECT envelope,published_at FROM voc.capture_outbox WHERE event_id=%s",
                         (earlier["event_id"],)).fetchone()
        assert row[0] is None and row[1] is not None
        assert decision(now + ms) == "WAIT_FOR_SILVER"
        assert db.execute("SELECT count(*) FROM voc.agent_receipt WHERE ticket_id=%s AND received_at<%s",
                          (ticket, now)).fetchone()[0] == 1
        # Use a separate connection as the standardizer. The later envelope reaches Bronze first.
        with psycopg.connect(dsn, row_factory=psycopg.rows.dict_row) as pipeline:
            assert record_bronze(pipeline, event("890", now))
        assert decision(now) == "WAIT_FOR_SILVER"
        with psycopg.connect(dsn, row_factory=psycopg.rows.dict_row) as pipeline:
            assert record_bronze(pipeline, earlier)
            pipeline.execute("UPDATE voc.standardize_outbox SET verified_message_kind='customer_inquiry' "
                             "WHERE event_id=%s", (earlier["event_id"],))
            store_silver(pipeline, dict(schema_version=4, event_id=earlier["event_id"], company_id="discord-closure",
                         channel="discord", connection_id=root[0], source_message_id="893",
                         source_conversation_id="880", source_channel_id="880", source_channel_name=None,
                         reply_to_message_id=None, sender_ref="883", sender_display_name="fixture",
                         message_kind="customer_inquiry", title=None, body_text="test", body_version=1,
                         occurred_at="2026-12-24T06:00:00.000000Z",
                         received_at=(now-ms).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), source_metadata={}))
        assert decision(now + ms) == "KEEP"  # Silver cleared the old deadline.
        assert db.execute("SELECT agent_state,agent_deadline_at FROM ticket WHERE ticket_id=%s",
                          (ticket,)).fetchone() == ("PENDING", None)
        db.execute("DELETE FROM voc.agent_outbox WHERE ticket_id=%s", (ticket,))
        print("OK D04/I03 deadline, reversed Bronze arrival, late Silver, original receipt retained")


def delivery_checks(dsn, tenant, ticket):
    import json
    import subprocess
    import socket
    from http.client import HTTPConnection, RemoteDisconnected
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from .recovery import delivery_nonce, Evidence, reconcile

    key = uuid4()
    sent = datetime(2026, 12, 21, 5, tzinfo=timezone.utc)
    accepted = []
    class DropAfterAccept(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/channels/880/messages"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            accepted.append(Evidence("9001", payload["nonce"], "880", "77", sent))
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True

    with psycopg.connect(dsn) as db:
        db.execute("""UPDATE ticket SET agent_state='SENDING',agent_deadline_at=NULL,
                   customer_message_revision=2,agent_question_count=4 WHERE ticket_id=%s""", (ticket,))
        run = db.execute("""INSERT INTO voc.agent_run(ticket_id,revision,worker_id,build_revision)
                         VALUES(%s,2,gen_random_uuid(),'offline') RETURNING run_id""", (ticket,)).fetchone()[0]
        db.execute("""INSERT INTO voc.agent_outbox(ticket_id,latest_revision,pending_count,active_run_id,delivery_due_at)
                      VALUES(%s,2,0,%s,now())""", (ticket,run))
        db.execute("""INSERT INTO ticket_message(ticket_id,body,sender_type,message_type,delivery_status,
                    created_at,request_key,agent_kind,agent_run_id,agent_last_attempt_at,agent_attempts)
                    VALUES(%s,'fixture','agent','reply','sending',%s,%s,'ASK',%s,%s,1)""",
                   (ticket, sent, key, run, sent))
    with HTTPServer(("127.0.0.1", 0), DropAfterAccept) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = HTTPConnection(*server.server_address, timeout=3)
            client.request("POST", "/channels/880/messages", json.dumps(
                {"content": "fixture", "nonce": delivery_nonce(key), "enforce_nonce": True}))
            try:
                client.getresponse()
                raise AssertionError("Response should have been lost")
            except RemoteDisconnected:
                pass
            finally:
                client.close()
            # Crash before recording a response. Fresh interpreters have no in-memory state.
            for _ in range(2):
                subprocess.run([sys.executable, "-c", """
import sys, psycopg
from uuid import UUID
from workers.agent.recovery import reconcile
with psycopg.connect(sys.argv[1]) as db:
    assert reconcile(db, *map(UUID,sys.argv[2:]), '77', None) == 'unknown'
""", dsn, str(tenant), str(ticket), str(key)], check=True)
            with psycopg.connect(dsn) as db:
                assert db.execute("""SELECT agent_question_count,agent_deadline_at,agent_state
                                   FROM ticket WHERE ticket_id=%s""", (ticket,)).fetchone() == (4,None,'SENDING')
                assert db.execute("""SELECT active_run_id,delivery_due_at FROM voc.agent_outbox
                                   WHERE ticket_id=%s""", (ticket,)).fetchone() == (run,None)
                from dataclasses import replace
                for change in (dict(channel_id="881"), dict(author_id="78"), dict(nonce="wrong"),
                               dict(sent_at=sent-timedelta(seconds=1))):
                    wrong = replace(accepted[0], **change)
                    assert reconcile(db, tenant, ticket, key, '77', wrong) == 'unknown'
            def confirm(_):
                with psycopg.connect(dsn) as db:
                    return reconcile(db, tenant, ticket, key, '77', accepted[0])
            with ThreadPoolExecutor(max_workers=2) as pool:
                assert list(pool.map(confirm, range(2))) == ['sent','sent']
            with psycopg.connect(dsn) as db:
                row = db.execute("""SELECT t.agent_state,t.agent_question_count,t.agent_deadline_at,
                                    m.agent_attempts,m.provider_message_id,o.active_run_id,o.delivery_due_at
                                    FROM ticket t JOIN ticket_message m USING(ticket_id)
                                    JOIN voc.agent_outbox o USING(ticket_id) WHERE m.request_key=%s""",
                                 (key,)).fetchone()
                assert row == ('WAITING_CUSTOMER',5,sent+timedelta(hours=72),1,'9001',None,None), row
            assert len(accepted)==1
            print("OK F08/E15 lost reply, 2 process restarts, wrong thread, concurrent confirmation")
        finally:
            server.shutdown()
            thread.join()


def main():
    host, name = sys.argv[1:]
    assert host.startswith("/tmp/") and name in ("fresh", "legacy")
    dsn = psycopg.conninfo.make_conninfo(host=host, dbname=name, user="postgres")
    with psycopg.connect(dsn) as db:
        tenant, ticket, guild, parent = db.execute("""
            SELECT t.company_id,t.ticket_id,b.source_connection_id,b.context_json->>'form_parent'
            FROM ticket t JOIN voc.bronze_message b ON b.event_id=t.source_event_id
            WHERE b.source_company_id='discord-closure' AND b.source_message_id='881'
        """).fetchone()
    deadline_checks(dsn, tenant, ticket, (guild, parent))
    delivery_checks(dsn, tenant, ticket)


if __name__ == "__main__":
    main()
