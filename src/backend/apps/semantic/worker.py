"""Durable document encoding and replayable delivery of chunk vectors."""
import hashlib
import json
import logging
import tempfile
import time
from itertools import batched

from django.conf import settings
from django.db import connection, transaction

from . import client
from .chunking import chunks
from .ticket_text import CUSTOMER_INQUIRIES, TICKET_SCOPE_COLUMNS, TICKET_SCOPE_FIELDS


log = logging.getLogger("embedding.storage")


# These fixed predicates also support an unscoped, one-off worker.
DOCUMENT_FILTER = {None: "TRUE", "ticket": "ticket_id IS NOT NULL", "policy": "section_id IS NOT NULL"}
TICKET_LAYOUT = "customer-turns-v1:"
POLICY_LAYOUT = "policy-passages-v2:"


def claim_item(document_type=None):
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute(f"""
            WITH next AS (
                SELECT item_id, EXTRACT(epoch FROM clock_timestamp()-available_at)*1000 AS wait_ms FROM voc.embedding_item
                WHERE state='pending' AND available_at<=now() AND {DOCUMENT_FILTER[document_type]}
                ORDER BY available_at,item_id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE voc.embedding_item i SET lease_id=gen_random_uuid(),available_at=now()+interval '3 minutes'
            FROM next WHERE i.item_id=next.item_id
            RETURNING i.item_id,i.lease_id,i.ticket_id,i.section_id,i.input_hash,i.model_revision,next.wait_ms,
                (SELECT t.source_event_id FROM public.ticket t
                 WHERE t.ticket_id=i.ticket_id AND EXISTS (
                     SELECT 1 FROM voc.ticket_analysis_outbox q
                     WHERE q.company_id=t.company_id AND q.event_id=t.source_event_id
                       AND q.analysis_kind='embedding' AND q.published_at IS NULL
                 ))
        """)
        return cur.fetchone()


def source_text(ticket, section):
    with connection.cursor() as cur:
        if ticket:
            cur.execute(f"""
                SELECT t.company_id::text, t.title, coalesce({CUSTOMER_INQUIRIES},'')
                FROM public.visible_ticket t WHERE t.ticket_id=%s AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
            """, (ticket,))
        else:
            cur.execute("""
                SELECT v.version_id::text,s.heading_path,s.body_text
                FROM knowledge.section s JOIN knowledge.document_version v USING(version_id) WHERE s.section_id=%s
            """, (section,))
        return cur.fetchone()


def changed_windows(item, windows, keep, digest, *, company, reuse):
    """Keep previously published chunks only for the same position, text, tenant and revision."""
    previous = {}
    if reuse:
        with connection.cursor() as cur:
            cur.execute("""
                SELECT chunk_no, chunk_id, input_hash, start_line, end_line, start_char, end_char
                FROM voc.embedding_chunk WHERE item_id=%s AND model_name=%s AND model_revision=%s
            """, (item, client.MODEL, settings.EMBEDDING_REVISION))
            previous = {n: (chunk_id, key, tuple(bounds)) for n, chunk_id, key, *bounds in cur}
    for number, (bounds, text) in enumerate(windows):
        key = digest
        if company:
            key = hashlib.sha256((company + ":" + text).encode()).hexdigest()
            old = previous.get(number)
            if old and old[1:] == (key, tuple(bounds)):
                keep.append(str(old[0]))
                continue
        yield number, bounds, text, key


def encode_next(document_type=None):
    claim = claim_item(document_type)
    if claim is None:
        return False
    item, lease, ticket, section, old_hash, old_revision, wait_ms, trace_id = claim
    started = time.monotonic()
    remote_ms = 0.
    source_kind = "ticket" if ticket is not None else "policy"
    source = source_text(ticket, section)
    digest = hashlib.sha256(json.dumps(["qwen-dense-v1", source], ensure_ascii=False).encode()).hexdigest()
    # The item hash covers the entire source. Ticket chunks also have per-window keys.
    multiline_policy = section and source and "\n" in source[2]
    item_hash = POLICY_LAYOUT + digest if multiline_policy else digest
    if ticket and source:
        item_hash = TICKET_LAYOUT + digest
    keep = []
    changed = (old_hash, old_revision) != (item_hash, settings.EMBEDDING_REVISION)
    try:
        # Do not hold DB locks across inference. Spool batches to bound memory for large uploads.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as spool:
            if changed and source:
                windows = chunks(source[1], source[2], policy=bool(multiline_policy))
                pending = changed_windows(
                    item, windows, keep, digest, company=source[0] if ticket else None,
                    reuse=bool(ticket and old_hash and old_hash.startswith(TICKET_LAYOUT)
                               and old_revision == settings.EMBEDDING_REVISION),
                )
                for batch in batched(pending, settings.EMBEDDING_DOCUMENT_BATCH):
                    with connection.cursor() as cur:
                        cur.execute("""UPDATE voc.embedding_item SET available_at=now()+interval '3 minutes'
                                       WHERE item_id=%s AND lease_id=%s""", (item, lease))
                        if not cur.rowcount:
                            return True
                    sending = time.monotonic()
                    embeddings = client.encode("document", [text for _, _, text, _ in batch], kind=source_kind,
                                               ticket_scope=(source[0], ticket) if ticket else None,
                                               trace_id=trace_id)
                    remote_ms += (time.monotonic()-sending)*1000
                    for (number, bounds, _, key), vector in zip(batch, embeddings, strict=True):
                        spool.write(json.dumps([number, bounds, vector, key], separators=(",", ":")) + "\n")
            storing = time.monotonic()
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute("""UPDATE voc.embedding_item SET state='ready',input_hash=%s,model_revision=%s,
                               encoded_generation=generation,lease_id=NULL,last_error=NULL,attempts=0
                               WHERE item_id=%s AND lease_id=%s""",
                            (item_hash, settings.EMBEDDING_REVISION, item, lease))
                if not cur.rowcount or not changed:
                    return True
                # Keep vectors of other revisions for an explicit query-revision cutover.
                # Source edits invalidate all revisions derived from the previous input.
                cur.execute("""DELETE FROM voc.embedding_chunk WHERE item_id=%s
                               AND NOT (chunk_id=ANY(%s::uuid[]))
                               AND ((model_name=%s AND model_revision=%s) OR
                                    CASE WHEN %s THEN %s ELSE input_hash<>%s END)""",
                            (item, keep, client.MODEL, settings.EMBEDDING_REVISION,
                             bool(ticket), old_hash not in (digest, item_hash), digest))
                spool.seek(0)
                for encoded in spool:
                    number, bounds, vector, key = json.loads(encoded)
                    cur.execute("""INSERT INTO voc.embedding_chunk
                        (item_id,model_name,model_revision,embedding,input_hash,chunk_no,start_line,end_line,start_char,end_char)
                        VALUES (%s,%s,%s,%s::vector,%s,%s,%s,%s,%s,%s)""",
                                (item, client.MODEL, settings.EMBEDDING_REVISION, json.dumps(vector), key, number, *bounds))
            log.info("chunk_store kind=%s wait_ms=%.2f remote_ms=%.2f prepare_ms=%.2f pg_ms=%.2f",
                     source_kind, wait_ms, remote_ms, (storing-started)*1000-remote_ms,
                     (time.monotonic()-storing)*1000)
    except client.Unavailable as error:
        with connection.cursor() as cur:
            cur.execute("""UPDATE voc.embedding_item SET lease_id=NULL,attempts=attempts+1,last_error=%s,
                           available_at=now()+make_interval(secs=>least(600,5*(1<<least(attempts,7))))
                           WHERE item_id=%s AND lease_id=%s""", (str(error), item, lease))
    return True


def reconcile_ticket_scope(after=None, limit=256):
    """Repair one page of missing or stale ticket metadata using saved vectors."""
    with connection.cursor() as cur:
        cur.execute(f"""SELECT c.chunk_id::text, {TICKET_SCOPE_COLUMNS}
                        FROM voc.embedding_chunk c JOIN voc.embedding_item i USING(item_id)
                        JOIN public.ticket t ON t.ticket_id=i.ticket_id
                        WHERE (%s::uuid IS NULL OR c.chunk_id>%s::uuid)
                        ORDER BY c.chunk_id LIMIT %s""", (after, after, limit))
        expected = {chunk: dict(zip(TICKET_SCOPE_FIELDS, scope, strict=True))
                    for chunk, *scope in cur.fetchall()}
    if not expected:
        return None

    response = client.index_request("POST", "/points", {
        "ids": list(expected), "with_payload": list(TICKET_SCOPE_FIELDS), "with_vector": False,
    })
    try:
        actual = {point["id"]: point.get("payload") for point in response["result"]}
    except (KeyError, TypeError, AttributeError):
        raise client.Unavailable("invalid_ticket_metadata") from None
    stale = [key for key, fields in expected.items() if actual.get(key) != fields]
    if stale:
        # Recheck live chunks after the network round trip. Do not supersede
        # pending deletes or reset the retry delay of an outstanding upsert.
        with connection.cursor() as cur:
            cur.execute("""INSERT INTO voc.embedding_index_outbox(chunk_id,operation)
                           SELECT c.chunk_id,'upsert' FROM voc.embedding_chunk c
                           JOIN voc.embedding_item i USING(item_id)
                           WHERE i.ticket_id IS NOT NULL AND c.chunk_id=ANY(%s::uuid[])
                           ON CONFLICT (chunk_id) DO NOTHING""", (stale,))
            log.info("ticket index metadata repair queued=%d", cur.rowcount)
    return next(reversed(expected)) if len(expected) == limit else None


def index_next():
    # wait=true then acknowledge in PostgreSQL. Network loss after an applied
    # request simply replays an idempotent operation on the same immutable chunk ID.
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("""SELECT chunk_id,operation, EXTRACT(epoch FROM clock_timestamp()-available_at)*1000
                       FROM voc.embedding_index_outbox WHERE available_at<=now()
                       ORDER BY available_at,chunk_id LIMIT 1 FOR UPDATE SKIP LOCKED""")
        row = cur.fetchone()
        if not row:
            return False
        chunk, operation, wait_ms = row
        try:
            meta = None
            if operation == "upsert":
                cur.execute(f"""SELECT coalesce(t.company_id,v.company_id), i.ticket_id,i.section_id,v.version_id,
                                      c.model_name,c.model_revision,c.embedding::text,{TICKET_SCOPE_COLUMNS}
                               FROM voc.embedding_chunk c JOIN voc.embedding_item i USING(item_id)
                               LEFT JOIN public.ticket t USING(ticket_id)
                               LEFT JOIN knowledge.section s USING(section_id)
                               LEFT JOIN knowledge.document_version v USING(version_id) WHERE c.chunk_id=%s""", (chunk,))
                meta = cur.fetchone()
            sending = time.monotonic()
            if meta:
                company, ticket, section, version, model, revision, vector, *scope = meta
                payload = {"company": str(company), "kind": "ticket" if ticket else "policy",
                           "source": str(ticket or section), "model": model, "revision": revision}
                if ticket:
                    payload.update(zip(TICKET_SCOPE_FIELDS, scope, strict=True))
                if version:
                    payload["version"] = str(version)
                client.index_request("PUT", "/points?wait=true", {
                    "points": [{"id": str(chunk), "payload": payload, "vector": json.loads(vector)}],
                })
            else:
                client.index_request("POST", "/points/delete?wait=true", {"points": [str(chunk)]})
            log.info("index op=%s wait_ms=%.2f qdrant_ms=%.2f", operation, wait_ms,
                     (time.monotonic()-sending)*1000)
            cur.execute("DELETE FROM voc.embedding_index_outbox WHERE chunk_id=%s", (chunk,))
        except client.Unavailable as error:
            cur.execute("""UPDATE voc.embedding_index_outbox SET attempts=attempts+1,last_error=%s,
                           available_at=now()+make_interval(secs=>least(600,5*(1<<least(attempts,7))))
                           WHERE chunk_id=%s""", (str(error), chunk))
            if str(error) == "http_404":
                # Reinitialize a lost collection on the next worker cycle.
                return "missing"
        return True


def queue_revision(document_type=None):
    with connection.cursor() as cur:
        cur.execute(f"""UPDATE voc.embedding_item SET state='pending',available_at=now(),
                       lease_id=NULL,attempts=0,last_error=NULL
                       WHERE state='ready' AND (model_revision IS DISTINCT FROM %s OR
                           (ticket_id IS NOT NULL AND NOT starts_with(input_hash, %s) AND EXISTS (
                               SELECT FROM public.visible_ticket t JOIN public.ticket_message m USING(ticket_id)
                               WHERE t.ticket_id=voc.embedding_item.ticket_id
                                 AND (m.sender_type,m.message_type)=('customer','inquiry') OFFSET 1)) OR
                           (section_id IS NOT NULL AND NOT starts_with(input_hash, %s) AND EXISTS (
                               SELECT 1 FROM knowledge.section s WHERE s.section_id=voc.embedding_item.section_id
                                   AND strpos(s.body_text, chr(10))>0)))
                         AND {DOCUMENT_FILTER[document_type]}""", (settings.EMBEDDING_REVISION, TICKET_LAYOUT, POLICY_LAYOUT))


def queue_rebuild():
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO voc.embedding_index_outbox(chunk_id,operation)
                       SELECT chunk_id,'upsert' FROM voc.embedding_chunk
                       ON CONFLICT(chunk_id) DO NOTHING""")
        return cur.rowcount
