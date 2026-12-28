"""Persistent local VoC and synthetic review labels for the customer demo."""
import os
import sqlite3
from contextlib import closing
from pathlib import Path


class Inbox:
    def __init__(self):
        self.path = Path(os.getenv("MOCK_CUSTOMER_DB", Path(__file__).with_name("customer.sqlite3")))
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS voc (
                    seq INTEGER PRIMARY KEY, channel TEXT NOT NULL, source_id TEXT NOT NULL,
                    collected_at TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(channel, source_id)
                );
                CREATE INDEX IF NOT EXISTS voc_channel_seq ON voc(channel, seq);
                CREATE TABLE IF NOT EXISTS sample_review (
                    channel TEXT NOT NULL, source_id TEXT NOT NULL,
                    domain TEXT NOT NULL, category TEXT NOT NULL,
                    is_urgent INTEGER NOT NULL CHECK(is_urgent IN (0, 1)),
                    reason TEXT NOT NULL CHECK(length(reason) > 0),
                    PRIMARY KEY(channel, source_id),
                    FOREIGN KEY(channel, source_id) REFERENCES voc(channel, source_id)
                );
            """)

    def load(self, clients, *, website=()):
        batches = {client.channel: client.collect() for client in clients}
        if website:
            batches["website"] = website
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            added = {}
            for channel, records in batches.items():
                count = 0
                for source_id, timestamp, body, review in records:
                    key = (channel, source_id)
                    existing = db.execute(
                        "SELECT collected_at, body FROM voc WHERE channel=? AND source_id=?", key
                    ).fetchone()
                    if existing is None:
                        db.execute(
                            "INSERT INTO voc(channel, source_id, collected_at, body) VALUES (?,?,?,?)",
                            (*key, timestamp, body),
                        )
                        count += 1
                    elif existing != (timestamp, body):
                        raise ValueError(f"Conflicting record {source_id}. Use a new MOCK_CUSTOMER_DB.")
                    db.execute(
                        "INSERT INTO sample_review VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(channel, source_id) DO UPDATE SET domain=excluded.domain, "
                        "category=excluded.category, is_urgent=excluded.is_urgent, reason=excluded.reason",
                        (*key, *review),
                    )
                added[channel] = count
            return added

    def count(self, channel):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT count(*) FROM voc WHERE channel=?", (channel,)).fetchone()[0]

    def by_ids(self, channel, ids):
        placeholders = ",".join("?" for _ in ids)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT source_id, channel, collected_at, body FROM voc "
                f"WHERE channel=? AND source_id IN ({placeholders})", (channel, *ids)
            )]

    def page(self, channel, offset, limit, ids_only=False):
        """Append-only offsets. Fetch one lookahead row instead of loading all bodies."""
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            columns = "source_id, channel" if ids_only else "source_id, channel, collected_at, body"
            rows = db.execute(
                f"SELECT {columns} FROM voc "
                "WHERE channel=? ORDER BY seq LIMIT ? OFFSET ?", (channel, limit+1, offset)
            ).fetchall()
            if not rows and offset > self.count(channel):
                raise ValueError("Invalid cursor")
            return [dict(r) for r in rows[:limit]], len(rows) > limit

    def records(self, channel):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT source_id, channel, collected_at, body FROM voc WHERE channel=? ORDER BY seq",
                (channel,),
            )]
