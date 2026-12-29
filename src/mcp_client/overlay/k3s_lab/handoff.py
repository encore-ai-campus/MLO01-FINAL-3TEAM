"""Replay one overlapping Gmail range through both writers, using only lab fixtures."""
import json
from pathlib import Path
import time
from unittest.mock import Mock

import psycopg

from collector.capture_owner import Lease, legacy_key
from collector.events import COMPANY
from collector.mcp_gmail import legacy_event
from collector.mcp_source import configured_source
from collector.sources import save_gmail_page
from collector.spool import CaptureStore, Scope, Checkpoint
from .history import check_preserved, snapshot
from .setup import DSN, SRC

MAIL = "help@example.invalid"
KEY = legacy_key("gmail", MAIL)
HISTORY = Scope(COMPANY, "gmail", MAIL, "voc")


def transfer(db, old, writer):
    result = db.execute("""UPDATE voc.capture_owner SET writer=%s,generation=generation+1
                           WHERE source_key=%s AND generation=%s RETURNING generation""", (writer, KEY, old))
    assert result.fetchone() == (old+1,)


def handoff(db):
    size, = db.execute("SELECT size FROM lab_load WHERE fault=''").fetchone()
    row, = json.loads((SRC/"mcp-gmail.example.json").read_text())
    source = configured_source(dict(row, company=COMPANY, gmail_label="VOC", gmail_legacy_mailbox=MAIL))
    history = snapshot(db)
    transfer(db, 1, "stopped")
    state, = db.execute("SELECT position FROM voc.collector_checkpoint WHERE connection_id='direct-gmail'").fetchone()
    time.sleep(6)
    transfer(db, 2, "legacy")
    store = CaptureStore(SRC, DSN, lease=Lease(KEY, "legacy", 3))
    old = store.initialize(HISTORY, Checkpoint("9000"))

    def get(url, **kwargs):
        ident = url.rsplit("/", 1)[1]
        raw = legacy_event(source, dict(id=ident, threadId="thread1", internalDate=str(int(time.time()*1000)),
                           labelIds=["voc"], sender=ident+"@example.invalid",
                           subject="Example", plaintextBody="Question"))["raw"]
        raw.pop("mcp_message")
        return Mock(status_code=200, json=lambda: raw)

    release, = db.execute("UPDATE lab_load SET size=size+60 RETURNING clock_timestamp()").fetchone()
    saved = save_gmail_page(Mock(get=get), store, HISTORY, old,
                            [f"load{i}" for i in range(size, size+61)], Checkpoint("9060"))
    if not saved:
        raise RuntimeError("legacy save failed")
    transfer(db, 3, "stopped")
    transfer(db, 4, "mcp")
    try:
        store.save_page(HISTORY, Checkpoint("9060"), advance=Checkpoint("9061"))
    except PermissionError:
        pass
    else:
        raise AssertionError("late legacy write accepted")
    assert db.execute("SELECT position FROM voc.collector_checkpoint WHERE connection_id='direct-gmail'").fetchone() == (state,)
    count, p95 = db.execute("""SELECT count(*),percentile_disc(.95) WITHIN GROUP
                     (ORDER BY extract(epoch FROM captured_at-%s)::float)
                     FROM voc.capture_outbox WHERE channel='gmail' AND captured_at >= %s""",
                     (release, release)).fetchone()
    assert count == 60
    Path("/tmp/handoff.json").write_text(json.dumps(dict(previous=state, size=size, history=history)))
    print(f"legacy count={count}, capture P95={p95:.3f}s, stale write rejected")


def verify(db):
    saved = json.loads(Path("/tmp/handoff.json").read_text())
    check_preserved(saved["history"], snapshot(db))
    size = saved["size"]
    assert db.execute("SELECT writer,generation FROM voc.capture_owner WHERE source_key=%s",
                      (KEY,)).fetchone() == ("mcp", 5)
    assert db.execute("SELECT position FROM voc.collector_checkpoint WHERE channel='gmail'").fetchone() == ("9060",)
    watermark, = db.execute("SELECT position FROM voc.collector_checkpoint WHERE connection_id='direct-gmail'").fetchone()
    assert int(watermark) > int(saved["previous"])
    rows = db.execute("""SELECT o.source_message_id, b.context_json->>'transport',
                         b.raw_payload_json->>'threadId', s.sender_ref, m.ticket_id
                         FROM voc.capture_outbox o JOIN voc.bronze_message b ON o.event_id=b.event_id::text
                         JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
                         JOIN public.ticket_message m ON m.source_event_id=b.event_id
                         WHERE o.channel='gmail' AND o.published_at IS NOT NULL AND o.failed_at IS NULL""").fetchall()
    assert len(rows) == size+121
    assert {r[0] for r in rows} == {"mail1"} | {f"load{i}" for i in range(1, size+121)}
    for ident, via, thread, sender, ticket in rows:
        assert ticket and thread == "thread1"
        assert sender == ("alice" if ident == "mail1" else ident)+"@example.invalid"
        legacy = ident != "mail1" and size < int(ident[4:]) <= size+60
        assert via == (None if legacy else "mcp")
    print(f"{len(rows)} unique linked Gmail messages, historyId preserved, MCP cursor advanced")


if __name__ == "__main__":
    if not Path("/tmp/lab419.json").is_file():
        raise RuntimeError("requires disposable runner")
    with psycopg.connect(DSN, autocommit=True) as db:
        import sys
        {"transfer": handoff, "verify": verify}[sys.argv[1]](db)
