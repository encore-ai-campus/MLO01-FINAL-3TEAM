"""Watch and delivery entry points. Only delivery contacts Discord."""
import argparse
import os
import time

import psycopg

from .db import connection_options, pulse


def deadlines(db, now):
    with db.transaction():
        rows = db.execute("""SELECT company_id,ticket_id FROM ticket
                             WHERE agent_deadline_at<=%s ORDER BY agent_deadline_at
                             FOR UPDATE SKIP LOCKED""", (now,)).fetchall()
        ended = 0
        for company, ticket in rows:
            decision = db.execute("SELECT voc.agent_deadline_decision(%s,%s,%s)",
                                  (company,ticket,now)).fetchone()[0]
            if decision in ("CLOSED", "EXPIRED"):
                db.execute("""UPDATE ticket SET agent_state=%s,agent_closed_at=agent_deadline_at,
                              agent_deadline_at=NULL,updated_at=clock_timestamp() WHERE ticket_id=%s""",
                           (decision,ticket))
                db.execute("DELETE FROM voc.agent_outbox WHERE ticket_id=%s", (ticket,))
                ended += 1
        return ended


def watch(db, now):
    with db.transaction():
        health = db.execute("""
            UPDATE voc.agent_watch w SET last_checked_at=%s,
              unavailable_since=CASE WHEN last_seen>%s-interval '30 seconds' THEN NULL
                                     ELSE greatest(w.enabled_at,last_seen,w.unavailable_since) END
            FROM (SELECT max(heartbeat_at) last_seen FROM voc.agent_worker) s
            WHERE service='discord-agent' AND enabled_at<=%s
            RETURNING unavailable_since
        """, (now,now,now)).fetchone()
        if health:
            start = health[0]
            db.execute("""UPDATE voc.agent_outage SET recovered_at=%s
                          WHERE recovered_at IS NULL AND started_at IS DISTINCT FROM %s""", (now,start))
            # Freeze all eligible IDs once, including locked tickets.
            db.execute("""
                WITH incident AS (
                    INSERT INTO voc.agent_outage(started_at,confirmed_at)
                    SELECT %s::timestamptz,%s::timestamptz+interval '5 minutes'
                    WHERE %s::timestamptz<=%s-interval '5 minutes'
                    ON CONFLICT DO NOTHING RETURNING started_at
                )
                INSERT INTO voc.agent_outage_target(ticket_id,started_at)
                SELECT t.ticket_id,i.started_at FROM incident i CROSS JOIN public.ticket t
                WHERE t.agent_state IN ('PENDING','PROCESSING')
                ON CONFLICT DO NOTHING
            """, (start,start,start,now))

    # Commit the obligation before doing any work that can fail or be retried.
    with db.transaction():
        rows = db.execute("""
            SELECT t.company_id,t.ticket_id,t.customer_message_revision,t.agent_state
            FROM voc.agent_outage_target q JOIN public.ticket t USING(ticket_id)
            WHERE NOT EXISTS (SELECT FROM public.ticket_message m WHERE m.ticket_id=t.ticket_id
                              AND m.sender_type='agent' AND m.delivery_status IN ('sending','unknown'))
            ORDER BY q.started_at,q.ticket_id LIMIT 200 FOR UPDATE OF t,q SKIP LOCKED
        """).fetchall()
        moved = 0
        for company, ticket, revision, state in rows:
            if state != "HANDOFF":
                if not db.execute("SELECT voc.agent_service_handoff(%s,%s,%s,'AGENT_WORKER_UNAVAILABLE')",
                                  (company,ticket,revision)).fetchone()[0]:
                    continue
                moved += 1
            db.execute("DELETE FROM voc.agent_outage_target WHERE ticket_id=%s", (ticket,))
        db.execute("""DELETE FROM voc.agent_outage_target q WHERE NOT EXISTS
                      (SELECT FROM public.ticket t WHERE t.ticket_id=q.ticket_id)""")
        db.execute("""UPDATE voc.agent_outage a SET completed_at=%s WHERE completed_at IS NULL
                      AND NOT EXISTS (SELECT FROM voc.agent_outage_target q WHERE q.started_at=a.started_at)""",
                   (now,))
        return moved


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["watch","delivery"])
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.mode == "delivery":
        from .delivery import dispatch
        from .notice import dispatch_notice
        bot = os.environ["VOC_AGENT_BOT_ID"]
    options = connection_options(required=os.getenv("AGENT_DEPLOYED") == "1")
    if args.mode == "delivery" and os.getenv("AGENT_DEPLOYED") == "1":
        from apps.tickets.delivery import TEAM_DISCORD_TOKEN
        if not (bot.isdecimal() and os.environ.get("VOC_DISCORD_REPLY_PARENT_ID", "").isdecimal()
                and os.environ.get("VOC_DISCORD_REPLY_SOURCE_COMPANY") and TEAM_DISCORD_TOKEN.read_text().strip()):
            parser.error("missing Discord routing configuration")
    with psycopg.connect(**options, autocommit=True, connect_timeout=5) as db:
        while True:
            if args.mode == "watch":
                now = db.execute("SELECT clock_timestamp()").fetchone()[0]
                result = watch(db, now), deadlines(db, now)
            else:
                result = dispatch(db, bot)
                notice = dispatch_notice(db, bot)
                if result == "IDLE":
                    result = notice
            pulse()
            if args.once:
                print(result)
                return
            if args.mode == "watch" or result == "IDLE":
                time.sleep(1)


if __name__ == "__main__":
    main()
