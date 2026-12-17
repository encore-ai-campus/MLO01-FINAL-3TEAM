"""Copy the previous capture state while the old collection workers are stopped."""
import json
import sqlite3
from contextlib import closing

from .events import event_id


SQLITE_TABLES = {
    "capture_outbox": ("event_id", "company_id", "channel", "connection_id", "source_message_id",
                       "captured_at", "envelope", "published_at"),
    "collector_checkpoint": ("company_id", "channel", "connection_id", "scope_id", "position", "phase"),
    "discord_form_intake": ("company_id", "guild_id", "parent_id", "thread_id", "root_message_id",
                            "requester_id", "category_id"),
    "capture_issue": ("company_id", "channel", "connection_id", "scope_id", "reason", "reference", "recorded_at"),
}


def import_legacy_capture(store):
    root = store.root
    path = root / "capture.sqlite3"
    with store.connect() as pg:
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as legacy:
                legacy.execute("BEGIN")
                with pg.cursor() as destination:
                    # All identifiers are taken from the fixed schema above.
                    for table, columns in SQLITE_TABLES.items():
                        fields = ", ".join(columns)
                        params = ", ".join(["%s"] * len(columns))
                        query = f"INSERT INTO voc.{table} ({fields}) VALUES ({params}) ON CONFLICT DO NOTHING"
                        source = legacy.execute(f"SELECT {fields} FROM {table}")
                        while rows := source.fetchmany(500):
                            destination.executemany(query, rows)
        for path in sorted((root / "pending").glob("*.json")):
            event = json.loads(path.read_bytes())
            identity = [event[key] for key in ("company_id", "channel", "connection_id", "source_message_id")]
            if path.stem != event["event_id"] or event_id(*identity) != path.stem:
                raise ValueError("invalid legacy pending identity")
            store._insert(pg, event)
        pg.execute("""
            INSERT INTO voc.capture_outbox
                (event_id, company_id, channel, connection_id, source_message_id, captured_at, published_at)
            SELECT event_id::text, source_company_id, source_channel_type, source_connection_id,
                   source_message_id, received_at, statement_timestamp()
            FROM voc.bronze_message
            ON CONFLICT (event_id) DO UPDATE
            SET published_at=excluded.published_at, envelope=NULL
            WHERE capture_outbox.published_at IS NULL
        """)
