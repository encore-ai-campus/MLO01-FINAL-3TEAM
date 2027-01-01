"""Durable capture and provider checkpoints shared by the three Compose workers."""
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import psycopg
from psycopg.rows import tuple_row

from psycopg.types.json import Jsonb

from .events import DISCORD_FORM_THREAD_DELETE, archive_path, now, source_body_changed


def connect_db(dsn=None, *, row_factory=tuple_row, target_session_attrs=None):
    password_file = Path("/run/secrets/postgres_password")
    options = {"password": password_file.read_text().strip()} if password_file.is_file() else {}
    if target_session_attrs is not None:
        options["target_session_attrs"] = target_session_attrs
    return psycopg.connect(dsn or os.environ.get("DATABASE_URL", "postgresql://voc@postgres/voc"),
                           row_factory=row_factory, autocommit=True, connect_timeout=5, **options)


class Scope(NamedTuple):
    company: str
    channel: str
    connection: str
    source: str


class Checkpoint(NamedTuple):
    position: str
    phase: str = "active"


_SCOPE = "company_id=%s AND channel=%s AND connection_id=%s AND scope_id=%s"


_FORM = "company_id=%s AND guild_id=%s AND parent_id=%s AND thread_id=%s"


def form_key(event):
    context = event["context"]
    return event["company_id"], event["connection_id"], context["form_parent"], context["channel_id"]


class CaptureStore:
    def __init__(self, root, dsn=None):
        self.root = root
        self.dsn = dsn

    @contextmanager
    def connect(self):
        with connect_db(self.dsn, target_session_attrs="read-write") as db, db.transaction():
            yield db

    def _insert(self, db, event):
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        saved = db.execute("""
            INSERT INTO voc.capture_outbox
            (event_id,company_id,channel,connection_id,source_message_id,captured_at,envelope)
            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_id) DO NOTHING
        """, (event["event_id"], event["company_id"], event["channel"], event["connection_id"],
              event["source_message_id"], event["received_at"], payload)).rowcount == 1
        if not saved and event["channel"] == "discord":
            row = db.execute("SELECT envelope FROM voc.capture_outbox WHERE event_id=%s", (event["event_id"],)).fetchone()
            if row[0] is not None:
                first_raw = json.loads(row[0])["raw"]
            else:
                try:
                    first_raw = json.loads(archive_path(self.root, event).read_bytes())
                except FileNotFoundError:
                    # Bronze-confirmed legacy rows can predate the local archive.
                    return False
            if source_body_changed("discord", first_raw, event["raw"]):
                message = first_raw.get("d", first_raw)
                scope = message.get("channel_id") or event["context"].get("channel_id") or event["connection_id"]
                db.execute("""INSERT INTO voc.capture_issue VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                           (event["company_id"], "discord", event["connection_id"], scope,
                            "source_body_changed", event["event_id"], now()))
        return saved

    def stage(self, event):
        with self.connect() as db:
            if (event["origin"] != DISCORD_FORM_THREAD_DELETE and event["channel"] == "discord"
                    and event["context"].get("form_parent") and not getattr(self, "lease", None)
                    and self._native_enabled(db, event["company_id"], "discord", event["connection_id"],
                                             event["context"]["form_parent"]) is not None):
                return False
            if event["origin"] == DISCORD_FORM_THREAD_DELETE:
                db.execute("""UPDATE voc.discord_form_intake SET deleted=true, pending_root=NULL,
                              reply_target=NULL WHERE """ + _FORM, form_key(event))
            return self._insert(db, event)

    def stage_many(self, events):
        with self.connect() as db:
            for event in events:
                self._insert(db, event)

    manages_mcp_stream = False

    @staticmethod
    def _native_enabled(db, company, kind, connection, channel):
        row = db.execute("""SELECT enabled FROM voc.mcp_stream
                            WHERE source_company_id=%s AND route_type=%s
                              AND route_connection=%s AND route_channel=%s FOR SHARE""",
                         (company, kind, connection, channel)).fetchone()
        return row[0] if row else None

    def native_enabled(self, company, kind, connection, channel):
        with self.connect() as db:
            return self._native_enabled(db, company, kind, connection, channel)

    def register_form(self, event):
        context = event["context"]
        with self.connect() as db:
            if self._native_enabled(db, event["company_id"], "discord", event["connection_id"],
                                    context["form_parent"]) is False:
                raise ValueError("Discord intake is paused")
            db.execute("""INSERT INTO voc.discord_form_intake
                          (company_id,guild_id,parent_id,thread_id,root_message_id,requester_id,category_id,pending_root)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (*form_key(event), event["source_message_id"], context["form_requester"],
                        context.get("form_category_id", ""), Jsonb(event)))

    def pending_forms(self, company, guild, parent, limit):
        with self.connect() as db:
            return [row[0] for row in db.execute("""
                SELECT pending_root FROM voc.discord_form_intake
                WHERE company_id=%s AND guild_id=%s AND parent_id=%s AND pending_root IS NOT NULL
                  AND NOT deleted ORDER BY thread_id LIMIT %s""", (company, guild, parent, limit))]

    def commit_forms(self, events):
        count = 0
        with self.connect() as db:
            for event in events:
                # Compare the entire MCP result against the registered original under the row lock.
                row = db.execute("""SELECT pending_root, root_message_id, requester_id, category_id
                                    FROM voc.discord_form_intake WHERE """ + _FORM +
                                 " AND NOT deleted FOR UPDATE", form_key(event)).fetchone()
                if not row or row[0] is None:
                    continue  # deletion or another consumer won
                context = event["context"]
                if row != (event, event["source_message_id"], context["form_requester"],
                           context.get("form_category_id", "")):
                    raise ValueError("Unregistered Discord root")
                count += self._insert(db, event)
                db.execute("UPDATE voc.discord_form_intake SET pending_root=NULL WHERE " + _FORM, form_key(event))
        return count

    def mark_reply(self, event):
        with self.connect() as db:
            db.execute("""UPDATE voc.discord_form_intake SET reply_target=greatest(reply_target,%s::numeric)
                          WHERE NOT deleted AND """ + _FORM, (event["source_message_id"], *form_key(event)))

    def finish_thread(self, key, position, delay):
        with self.connect() as db:
            row = db.execute("""UPDATE voc.discord_form_intake SET
                          reply_target=CASE WHEN reply_target > %s::numeric THEN reply_target END,
                          retry_after=CASE WHEN %s::int > 0 THEN now()+%s*interval '1 second'
                                           WHEN reply_target > %s::numeric THEN now()+interval '5 seconds' END
                          WHERE (reply_target IS NOT NULL OR retry_after IS NOT NULL OR %s::int > 0)
                            AND """ + _FORM + " RETURNING retry_after",
                             (position, delay, delay, position, delay, *key)).fetchone()
            return bool(row and row[0])

    def discord_retry_delay(self, company, guild_id, parent_id):
        with self.connect() as db:
            row = db.execute("""SELECT EXTRACT(EPOCH FROM min(retry_after)-now())
                                FROM voc.discord_form_intake AS intake
                                WHERE company_id=%s AND guild_id=%s AND parent_id=%s
                                  AND NOT deleted AND retry_after IS NOT NULL
                                  AND NOT EXISTS (
                                      SELECT 1 FROM voc.capture_outbox AS deletion
                                      WHERE deletion.company_id=intake.company_id
                                        AND deletion.channel='discord'
                                        AND deletion.connection_id=intake.guild_id
                                        AND deletion.source_message_id='thread-delete-'||intake.thread_id
                                  )""", (company, guild_id, parent_id)).fetchone()
            return float(row[0]) if row[0] is not None else None

    def stage_discord_form(self, event, parent_id, thread_id, requester_id, category_id):
        with self.connect() as db:
            if (not getattr(self, "lease", None)
                    and self._native_enabled(db, event["company_id"], "discord",
                                             event["connection_id"], parent_id) is not None):
                raise ValueError("Discord intake managed by MCP")
            db.execute("""INSERT INTO voc.discord_form_intake
                          (company_id,guild_id,parent_id,thread_id,root_message_id,requester_id,category_id)
                          VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                       (event["company_id"], event["connection_id"], parent_id, thread_id,
                        event["source_message_id"], requester_id, category_id or ""))
            self._insert(db, event)

    def discord_form_threads(self, company, guild_id, parent_id, *, after="", limit=None, changed=False):
        with self.connect() as db:
            return db.execute("""SELECT thread_id,root_message_id,requester_id,NULLIF(category_id,'')
                                 FROM voc.discord_form_intake AS intake
                                 WHERE company_id=%s AND guild_id=%s AND parent_id=%s
                                   AND NOT deleted AND thread_id > %s
                                   AND (%s::int IS NULL OR retry_after IS NULL OR retry_after <= now())
                                   AND (NOT %s OR reply_target IS NOT NULL OR retry_after IS NOT NULL)
                                   AND NOT EXISTS (
                                       SELECT 1 FROM voc.capture_outbox AS deletion
                                       WHERE deletion.company_id=intake.company_id
                                         AND deletion.channel='discord'
                                         AND deletion.connection_id=intake.guild_id
                                         AND deletion.source_message_id='thread-delete-'||intake.thread_id
                                   ) ORDER BY thread_id LIMIT %s""",
                              (company, guild_id, parent_id, after, limit, changed, limit)).fetchall()

    def discord_reply(self, ticket_message_id, company_id, scope, root, requester, message_id):
        """Load only an approved reply pinned to the registered private inquiry."""
        with self.connect() as db:
            row = db.execute("""
                SELECT m.body FROM public.ticket_message m
                JOIN public.ticket t ON t.ticket_id=m.ticket_id AND t.assignee_id=m.staff_user_id
                JOIN public.ticket_message q ON q.ticket_id=t.ticket_id AND q.source_event_id=m.reply_source_event_id
                JOIN voc.silver_message s ON s.event_id=q.source_event_id AND s.schema_version=4
                JOIN voc.bronze_message b ON b.event_id=s.event_id
                JOIN voc.bronze_message origin ON origin.event_id=t.source_event_id
                JOIN voc.ticket_source_connection r ON r.company_id=t.company_id AND r.channel_id=t.channel_id
                    AND r.source_channel_type='discord' AND r.source_company_id=s.source_company_id
                    AND r.source_connection_id=s.source_connection_id
                JOIN voc.discord_form_intake f ON (f.company_id,f.guild_id,f.parent_id,f.thread_id)=
                    (r.source_company_id,r.source_connection_id,r.source_channel_id,s.source_channel_id)
                WHERE m.ticket_message_id=%s AND t.company_id=%s
                  AND m.sender_type='staff' AND m.message_type='reply' AND m.delivery_status='sending'
                  AND m.delivery_route='discord_mcp' AND m.delivery_started_at IS NULL
                  AND m.request_key IS NOT NULL AND m.linked_ticket_id IS NULL AND m.source_event_id IS NULL
                  AND m.sent_at IS NULL AND m.provider_message_id IS NULL
                  AND q.sender_type='customer' AND q.message_type='inquiry'
                  AND s.source_channel_type='discord' AND s.message_kind='customer_inquiry'
                  AND (f.company_id,f.guild_id,f.parent_id,f.thread_id)=(%s,%s,%s,%s)
                  AND NOT f.deleted AND f.pending_root IS NULL
                  AND (f.root_message_id,f.requester_id,s.source_message_id)=(%s,%s,%s)
                  AND s.sender_ref=f.requester_id AND s.source_conversation_id=f.thread_id
                  AND (origin.source_company_id,origin.source_channel_type,origin.source_connection_id,
                       origin.source_message_id)=(f.company_id,'discord',f.guild_id,f.root_message_id)
                  AND origin.context_json->>'channel_id'=f.thread_id
                  AND origin.context_json->>'form_requester'=f.requester_id
                  AND origin.context_json->>'form_root'=f.root_message_id
                  AND origin.context_json->>'form_parent'=f.parent_id
                  AND (b.source_company_id,b.source_channel_type,b.source_connection_id,b.source_message_id)
                      =(f.company_id,'discord',f.guild_id,s.source_message_id)
                  AND b.context_json->>'channel_id'=f.thread_id AND b.context_json->>'form_parent'=f.parent_id
                  AND b.context_json->>'form_root'=f.root_message_id
                  AND b.context_json->>'form_requester'=f.requester_id
                  AND NOT EXISTS (SELECT FROM voc.capture_outbox d WHERE d.company_id=f.company_id
                      AND d.channel='discord' AND d.connection_id=f.guild_id
                      AND d.source_message_id='thread-delete-'||f.thread_id)
            """, (ticket_message_id, company_id, *scope, root, requester, message_id)).fetchone()
            if not row:
                return None
            # Consume the handoff once, before the Discord write. A repeated tools/call
            # must not send another message or take over an in-flight direct API call.
            if not db.execute("""
                UPDATE public.ticket_message SET delivery_started_at=clock_timestamp()
                WHERE ticket_message_id=%s AND delivery_route='discord_mcp'
                  AND delivery_status='sending' AND delivery_started_at IS NULL
            """, (ticket_message_id,)).rowcount:
                return None
            files = db.execute("""SELECT filename,content_type,content FROM public.ticket_message_attachment
                                  WHERE ticket_message_id=%s ORDER BY attachment_id""", (ticket_message_id,)).fetchall()
            return row[0], files

    def contains(self, ident):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM voc.capture_outbox WHERE event_id=%s", (ident,)).fetchone() is not None

    @contextmanager
    def claim(self):
        """Hold the row through Kafka ACK; rollback makes it available for replay."""
        with self.connect() as db:
            row = db.execute("""
                SELECT event_id,envelope FROM voc.capture_outbox WHERE published_at IS NULL
                ORDER BY captured_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
            """).fetchone()
            yield json.loads(row[1]) if row else None
            if row:
                db.execute("""
                    UPDATE voc.capture_outbox SET published_at=clock_timestamp(), envelope=NULL WHERE event_id=%s
                """, (row[0],))

    @staticmethod
    def _read(db, scope, *, lock=False):
        query = "SELECT position,phase FROM voc.collector_checkpoint WHERE " + _SCOPE
        if lock:
            query += " FOR UPDATE"
        row = db.execute(query, scope).fetchone()
        return Checkpoint(*row) if row else None

    def checkpoint(self, scope):
        with self.connect() as db:
            return self._read(db, scope)

    def initialize(self, scope, initial):
        with self.connect() as db:
            db.execute("INSERT INTO voc.collector_checkpoint VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                       (*scope, *initial))
            return self._read(db, scope)

    def existing_gmail_events(self, company, mailbox, ids):
        if not ids:
            return set()
        with self.connect() as db:
            rows = db.execute("""
                SELECT event_id FROM voc.capture_outbox
                WHERE company_id=%s AND channel='gmail' AND connection_id=%s AND event_id=ANY(%s::text[])
                UNION
                SELECT event_id::text FROM voc.bronze_message
                WHERE source_company_id=%s AND source_channel_type='gmail'
                  AND source_connection_id=%s AND event_id=ANY(%s::uuid[])
            """, (company, mailbox, ids, company, mailbox, ids))
            return {row[0] for row in rows}

    def existing_form_events(self, scope, ids):
        with self.connect() as db:
            return {row[0] for row in db.execute("""
                SELECT event_id FROM voc.capture_outbox
                WHERE company_id=%s AND channel='discord' AND connection_id=%s AND event_id=ANY(%s::text[])
            """, (scope.company, scope.connection, ids))}

    def save_repair(self, scope, events):
        # A live page may have committed during a slow historical read. Serialize
        # only the short DB write and never replace or rewind its checkpoint.
        with self.connect() as db:
            if self._read(db, scope, lock=True) is None:
                raise ValueError("Missing live checkpoint")
            return sum(self._insert(db, event) for event in events)

    def audit_progress(self, scope, lane):
        with self.connect() as db:
            row = db.execute("SELECT progress FROM voc.collection_audit WHERE " + _SCOPE +
                             " AND lane=%s", (*scope, lane)).fetchone()
            return row[0] if row else {}

    def save_audit(self, scope, lane, progress, status, issue=None):
        # Only after outbox commit. A crash in between replays an idempotent lookup.
        with self.connect() as db:
            db.execute("""
                INSERT INTO voc.collection_audit AS a
                    (company_id, channel, connection_id, scope_id, lane, progress, status, last_success_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() END)
                ON CONFLICT (company_id,channel,connection_id,scope_id,lane) DO UPDATE SET
                    progress=excluded.progress, status=excluded.status, updated_at=clock_timestamp(),
                    last_success_at=coalesce(excluded.last_success_at,a.last_success_at)
            """, (*scope, lane, Jsonb(progress), status, status == "complete"))
            if issue:
                db.execute("INSERT INTO voc.capture_issue VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (*scope, *issue, now()))

    def notion_gmail_threads(self, company, mailbox):
        with self.connect() as db:
            rows = db.execute("""
                SELECT provider_thread_id FROM voc.notion_gmail_thread
                WHERE source_company_id=%s AND delivery_mailbox=%s
            """, (company, mailbox))
            return {row[0] for row in rows}

    def existing_mcp_events(self, scope, ids):
        if not ids:
            return set()
        with self.connect() as db:
            rows = db.execute("""
                SELECT event_id FROM voc.capture_outbox
                WHERE company_id=%s AND channel='mcp' AND connection_id=%s
                  AND event_id=ANY(%s::text[])
            """, (scope.company, scope.connection, list(ids)))
            return {row[0] for row in rows}

    @staticmethod
    def _save_notion_contacts(db, scope, contacts):
        # Filter before ON CONFLICT: even a rejected UPDATE otherwise locks the row.
        # Recheck the timestamp after a conflict with a concurrent writer.
        for start in range(0, len(contacts), 10000):
            ids, times, emails = map(list, zip(*contacts[start:start + 10000]))
            db.execute("""
                INSERT INTO voc.notion_form_contact AS c (event_id, edited_at, submitted_email)
                SELECT x.id::uuid, x.edited::timestamptz, x.email
                FROM unnest(%s::text[], %s::text[], %s::text[]) AS x(id,edited,email)
                LEFT JOIN voc.notion_form_contact AS old ON old.event_id=x.id::uuid
                WHERE (old.event_id IS NULL OR old.edited_at < x.edited::timestamptz
                       OR (old.edited_at=x.edited::timestamptz AND old.submitted_email IS DISTINCT FROM x.email))
                  AND EXISTS (SELECT FROM voc.capture_outbox o WHERE o.event_id=x.id
                              AND o.company_id=%s AND o.channel='mcp' AND o.connection_id=%s)
                ON CONFLICT (event_id) DO UPDATE
                SET edited_at=excluded.edited_at, submitted_email=excluded.submitted_email
                WHERE c.edited_at <= excluded.edited_at
                  AND (c.edited_at,c.submitted_email) IS DISTINCT FROM (excluded.edited_at,excluded.submitted_email)
            """, (ids, times, emails, scope.company, scope.connection))

    def save_page(self, scope, expected, events=(), *, advance=None, issues=(), form_parent=None,
                  notion_contacts=()):
        """Only the reader of this exact cursor may commit its page and move it."""
        with self.connect() as db:
            if (scope.channel == "gmail" and not getattr(self, "lease", None)
                    and self._native_enabled(db, scope.company, "gmail", scope.connection, "") is not None):
                return False
            if (scope.channel == "discord" and form_parent and not getattr(self, "lease", None)
                    and not self.manages_mcp_stream
                    and self._native_enabled(db, scope.company, "discord", scope.connection, form_parent) is not None):
                return False
            if form_parent and not db.execute(
                    "SELECT 1 FROM voc.discord_form_intake WHERE NOT deleted AND " + _FORM + " FOR UPDATE",
                    (scope.company, scope.connection, form_parent, scope.source)).fetchone():
                return False
            current = self._read(db, scope, lock=True)
            if current is None or current != expected:
                return False
            for event in events:
                self._insert(db, event)
            if notion_contacts:
                self._save_notion_contacts(db, scope, notion_contacts)
            db.cursor().executemany("INSERT INTO voc.capture_issue VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           ((*scope, reason, ref, now()) for reason, ref in issues))
            if advance is not None and advance != current:
                db.execute("UPDATE voc.collector_checkpoint SET position=%s, phase=%s WHERE " + _SCOPE,
                           (*advance, *scope))
        return True
