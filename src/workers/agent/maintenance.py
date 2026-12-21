"""Independent maintenance process. Never starts a model or contacts Discord."""
import argparse
import os
import time

import psycopg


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
        outage = db.execute("""
            UPDATE voc.agent_watch w SET last_checked_at=%s,
              unavailable_since=CASE WHEN last_seen>%s-interval '30 seconds' THEN NULL
                                     ELSE greatest(w.enabled_at,last_seen,w.unavailable_since) END
            FROM (SELECT max(heartbeat_at) last_seen FROM voc.agent_worker) s
            WHERE service='discord-agent' AND enabled_at<=%s
            RETURNING unavailable_since<=%s-interval '5 minutes'
        """, (now,now,now,now)).fetchone()
        if not outage or not outage[0]:
            return 0
        rows = db.execute("""SELECT company_id,ticket_id,customer_message_revision FROM ticket
                             WHERE agent_state IN ('PENDING','PROCESSING')
                             ORDER BY ticket_id LIMIT 200 FOR UPDATE SKIP LOCKED""").fetchall()
        return sum(db.execute("SELECT voc.handoff_agent(%s,%s,%s,'AGENT_WORKER_UNAVAILABLE')",
                              row).fetchone()[0] for row in rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["watch","delivery"])
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.mode == "delivery":
        from .delivery import dispatch
        from .notice import dispatch_notice
        bot = os.environ["VOC_AGENT_BOT_ID"]
    with psycopg.connect(autocommit=True) as db:
        while True:
            if args.mode == "watch":
                now = db.execute("SELECT clock_timestamp()").fetchone()[0]
                result = watch(db, now), deadlines(db, now)
            else:
                result = dispatch(db, bot)
                notice = dispatch_notice(db, bot)
                if result == "IDLE":
                    result = notice
            if args.once:
                print(result)
                return
            if args.mode == "watch" or result == "IDLE":
                time.sleep(1)


if __name__ == "__main__":
    main()
