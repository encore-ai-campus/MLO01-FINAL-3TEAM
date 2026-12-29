"""Read-only assertions in the #419 K3s lab, including terminal ticket identities."""
import psycopg
from .setup import DSN


def verify():
    with psycopg.connect(DSN) as db:
        db.execute("SET TRANSACTION READ ONLY")
        rows = db.execute("""SELECT o.event_id, o.channel, o.source_message_id, b.raw_payload_json,
                         s.sender_ref, m.ticket_id, t.recontact_pending_at
          FROM voc.capture_outbox o JOIN voc.bronze_message b ON b.event_id=o.event_id::uuid
          JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
          JOIN public.ticket_message m ON m.source_event_id=b.event_id
          JOIN public.ticket t ON t.ticket_id=m.ticket_id
          WHERE o.published_at IS NOT NULL AND o.failed_at IS NULL AND s.message_kind='customer_inquiry'
          ORDER BY o.channel, o.source_message_id""").fetchall()
        assert db.execute("SELECT count(*) FROM voc.capture_outbox").fetchone() == (len(rows),)
        assert len(rows) in (4, 5) and len({r[0] for r in rows}) == len(rows)
        assert len({r[5] for r in rows}) == 3
        discord = [r for r in rows if r[1] == "discord"]
        assert [r[2] for r in discord] == ["10000", "10001", "10002"][:len(rows)-2]
        assert all(r[3]["attachments"] and not r[3]["content"] and r[4] == "2002" for r in discord)
        assert len({r[5] for r in discord}) == 1 and discord[-1][6] is not None
        gmail, = [r for r in rows if r[1] == "gmail"]
        assert gmail[2] == "mail1" and gmail[3]["threadId"] == "thread1" and gmail[4] == "alice@example.invalid"
        notion, = [r for r in rows if r[1] == "mcp"]
        assert notion[3]["url"].endswith("1"*32) and notion[4] == "direct-notion-voc:tester"
        print(f"{len(rows)} unique captures, Bronze, Silver and ticket messages, 3 tickets")


if __name__ == "__main__":
    verify()
