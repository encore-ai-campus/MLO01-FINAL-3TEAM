"""Run via stdin on the lab DB worker after the synthetic pipeline has drained."""
import json
import os
from pathlib import Path
import sys

import psycopg

from collector.events import archive_path, event_id


def verify(expected):
    dsn = os.environ["DATABASE_URL"]
    if dsn != "postgresql://voc:local419@postgres/voc_queue":
        raise RuntimeError("use the disposable lab DB worker")
    with psycopg.connect(dsn) as db:
        db.execute("SET TRANSACTION READ ONLY")
        rows = db.execute("""
            SELECT o.event_id, o.company_id, o.channel, o.connection_id, o.source_message_id,
                   b.raw_payload_json, s.sender_ref, m.ticket_id
            FROM voc.capture_outbox o
            JOIN voc.bronze_message b ON b.event_id=o.event_id::uuid
            JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
            JOIN public.ticket_message m ON m.source_event_id=b.event_id
            WHERE o.published_at IS NOT NULL AND o.failed_at IS NULL
        """).fetchall()
        assert db.execute("SELECT count(*) FROM voc.capture_outbox").fetchone() == (expected,)
    assert len(rows) == len({r[0] for r in rows}) == expected
    assert len({r[7] for r in rows if r[2] == "discord"}) == 1
    for uid, company, channel, connection, message, raw, sender, ticket in rows:
        assert uid == event_id(company, channel, connection, message)
        key = dict(company_id=company, channel=channel, connection_id=connection, source_message_id=message)
        assert json.loads(archive_path(Path("/data"), key).read_bytes()) == raw
        assert sender and ticket
    print(f"{expected} unique events with matching files, Bronze, Silver and ticket messages")


if __name__ == "__main__":
    verify(int(sys.argv[1]))
