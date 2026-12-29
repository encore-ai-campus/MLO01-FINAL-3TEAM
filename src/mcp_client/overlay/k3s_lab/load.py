"""Run inside the disposable #419 runner only. Time from fixture release, not event time."""
import json
import math
import sys
import time
from pathlib import Path

import psycopg

from .setup import DSN


def percentile(values):
    return round(sorted(values)[math.ceil(.95*len(values))-1], 3)


def measure(db, size, fault):
    prior, mode = db.execute("SELECT size,fault FROM lab_load").fetchone()
    if mode or not prior < size <= 500 or fault not in ("normal", "429", "delay", "database", "auth"):
        raise ValueError("use a clean lab and a strictly increasing batch size")
    expected = {"discord": {str(10100+i) for i in range(prior+1, size+1)},
                "gmail": {f"load{i}" for i in range(prior+1, size+1)},
                "mcp": {f"{i:032x}" for i in range(prior+1, size+1)}}
    peaks = {"queue": 0, "db_connections": 0}
    if fault == "database":
        db.execute("REVOKE INSERT ON voc.capture_outbox FROM lab_notion")
    if fault == "auth":
        # Expire credentials on the next heartbeat before releasing any events.
        db.execute("UPDATE lab_load SET fault='auth'")
        time.sleep(13)
    released, = db.execute("UPDATE lab_load SET size=%s, fault=%s RETURNING clock_timestamp()",
                           (size, fault)).fetchone()
    start = time.monotonic()
    cleared = None
    last = -1
    try:
        while time.monotonic()-start < 180:
            elapsed = time.monotonic()-start
            if fault != "normal" and cleared is None and elapsed >= 15:
                if fault == "database":
                    db.execute("GRANT INSERT ON voc.capture_outbox TO lab_notion")
                db.execute("UPDATE lab_load SET fault=''")
                cleared = time.monotonic()
                print("fault cleared", flush=True)
            rows = db.execute("""SELECT o.channel,coalesce(b.context_json->>'external_id',o.source_message_id),
                   extract(epoch from o.captured_at-%s)::float,extract(epoch from q.queue_completed_at-%s)::float,
                   s.sender_ref,m.ticket_id,o.failed_at,q.queue_error
                FROM voc.capture_outbox o LEFT JOIN voc.bronze_message b ON o.event_id=b.event_id::text
                LEFT JOIN voc.standardize_outbox q ON q.event_id=b.event_id AND q.target_schema_version=4
                LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
                LEFT JOIN public.ticket_message m ON m.source_event_id=b.event_id
                WHERE o.captured_at >= %s""", (released, released, released)).fetchall()
            assert all(not r[6] and not r[7] for r in rows), "pipeline error"
            n, = db.execute("""SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                               AND usename IN ('lab_discord','lab_gmail','lab_notion')""").fetchone()
            peaks["db_connections"] = max(peaks["db_connections"], n)
            done = [r for r in rows if r[3] is not None and r[4] and r[5]]
            counts = {k: sum(r[0] == k for r in done) for k in expected}
            peaks["queue"] = max(peaks["queue"], len(rows)-len(done))
            if int(elapsed)//5 != last:
                last = int(elapsed)//5
                print(round(elapsed, 1), counts, peaks, flush=True)
            if len(done) == (size-prior)*3 and (fault == "normal" or cleared):
                assert len(rows) == len(done)
                report = dict(peaks, mode=fault, start=prior, end=size, seconds=round(elapsed, 2),
                              recovery_s=None if cleared is None else round(time.monotonic()-cleared, 2))
                for channel, ids in expected.items():
                    group = [r for r in rows if r[0] == channel]
                    assert {r[1] for r in group} == ids
                    report[channel] = dict(count=len(group), capture_p95_s=percentile([r[2] for r in group]),
                                           silver_p95_s=percentile([r[3] for r in group]))
                print(json.dumps(report), flush=True)
                return
            time.sleep(.2)
        raise TimeoutError(counts)
    finally:
        db.execute("UPDATE lab_load SET fault=''")
        if fault == "database":
            db.execute("GRANT INSERT ON voc.capture_outbox TO lab_notion")


if __name__ == "__main__":
    if not Path("/tmp/lab419.json").is_file():
        raise RuntimeError("use the disposable fixture runner")
    with psycopg.connect(DSN, autocommit=True) as db:
        measure(db, int(sys.argv[1]), sys.argv[2])
