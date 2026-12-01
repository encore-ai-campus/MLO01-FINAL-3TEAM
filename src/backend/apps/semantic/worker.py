"""Durable document encoding and replayable delivery of chunk vectors."""
import hashlib
import json
import tempfile
from itertools import batched

from django.conf import settings
from django.db import connection, transaction
from psycopg2.extras import execute_values

from . import client

# Character offsets refer to the original body, including newlines. A long table
# row may span chunks but keeps its original line/locator for citations.
CHUNK_CHARS = 1100


def chunks(title, body):
    prefix = title[:250].strip()
    if not body:
        if prefix:
            yield (1, 1, 0, 0), prefix
        return
    start = 0
    line = 1
    while start < len(body):
        end = min(start + CHUNK_CHARS, len(body))
        if end < len(body):
            boundary = body.rfind("\n", start, end)
            if boundary >= start:
                end = boundary + 1
        piece = body[start:end]
        if piece.strip():
            yield (line, line + piece[:-1].count("\n"), start, end), (prefix + "\n" + piece).strip()
        line += piece.count("\n")
        start = end


def claim_item():
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("""
            WITH next AS (
                SELECT item_id FROM voc.embedding_item WHERE state='pending' AND available_at<=now()
                ORDER BY available_at,item_id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE voc.embedding_item i SET lease_id=gen_random_uuid(),available_at=now()+interval '3 minutes'
            FROM next WHERE i.item_id=next.item_id
            RETURNING i.item_id,i.lease_id,i.ticket_id,i.section_id,i.input_hash,i.model_revision
        """)
        return cur.fetchone()


def source_text(ticket, section):
    with connection.cursor() as cur:
        if ticket:
            cur.execute("""
                SELECT t.company_id::text, t.title, coalesce((
                    SELECT m.body FROM public.ticket_message m
                    WHERE m.ticket_id=t.ticket_id AND (m.sender_type,m.message_type)=('customer','inquiry')
                    ORDER BY m.created_at,m.ticket_message_id LIMIT 1
                ),'')
                FROM public.visible_ticket t WHERE t.ticket_id=%s
            """, (ticket,))
        else:
            cur.execute("""
                SELECT v.version_id::text,s.heading_path,s.body_text
                FROM knowledge.section s JOIN knowledge.document_version v USING(version_id) WHERE s.section_id=%s
            """, (section,))
        return cur.fetchone()


def encode_next():
    claim = claim_item()
    if claim is None:
        return False
    item, lease, ticket, section, old_hash, old_revision = claim
    source = source_text(ticket, section)
    digest = hashlib.sha256(json.dumps(["v1", source], ensure_ascii=False).encode()).hexdigest()
    changed = (old_hash, old_revision) != (digest, settings.KURE_REVISION)
    try:
        # Do not hold DB locks across inference. Spool batches to bound memory for large uploads.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as spool:
            if changed and source:
                for batch in batched(chunks(source[1], source[2]), client.BATCH_SIZE):
                    with connection.cursor() as cur:
                        cur.execute("""UPDATE voc.embedding_item SET available_at=now()+interval '3 minutes'
                                       WHERE item_id=%s AND lease_id=%s""", (item, lease))
                        if not cur.rowcount:
                            return True
                    matrices = client.encode("document", [text for _, text in batch])
                    for (bounds, _), vectors in zip(batch, matrices, strict=True):
                        spool.write(json.dumps([bounds, vectors], separators=(",", ":")) + "\n")
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute("""UPDATE voc.embedding_item SET state='ready',input_hash=%s,model_revision=%s,
                               encoded_generation=generation,lease_id=NULL,last_error=NULL,attempts=0
                               WHERE item_id=%s AND lease_id=%s""",
                            (digest, settings.KURE_REVISION, item, lease))
                if not cur.rowcount or not changed:
                    return True
                # Keep vectors of other revisions for an explicit query-revision cutover.
                # Source edits invalidate all revisions derived from the previous input.
                cur.execute("""DELETE FROM voc.embedding_chunk WHERE item_id=%s
                               AND (model_revision=%s OR input_hash<>%s)""", (item, settings.KURE_REVISION, digest))
                spool.seek(0)
                for number, encoded in enumerate(spool):
                    bounds, vectors = json.loads(encoded)
                    cur.execute("""INSERT INTO voc.embedding_chunk
                        (item_id,model_revision,input_hash,chunk_no,start_line,end_line,start_char,end_char)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING chunk_id""",
                                (item, settings.KURE_REVISION, digest, number, *bounds))
                    chunk = cur.fetchone()[0]
                    execute_values(cur, """INSERT INTO voc.embedding_token(chunk_id,token_no,embedding) VALUES %s""",
                                   ((chunk, i, json.dumps(vector)) for i, vector in enumerate(vectors)),
                                   template="(%s,%s,%s::vector)", page_size=128)
    except client.Unavailable as error:
        with connection.cursor() as cur:
            cur.execute("""UPDATE voc.embedding_item SET lease_id=NULL,attempts=attempts+1,last_error=%s,
                           available_at=now()+make_interval(secs=>least(600,5*(1<<least(attempts,7))))
                           WHERE item_id=%s AND lease_id=%s""", (str(error), item, lease))
    return True


def index_next():
    # wait=true then acknowledge in PostgreSQL. Network loss after an applied
    # request simply replays an idempotent operation on the same immutable chunk ID.
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("""SELECT chunk_id,operation FROM voc.embedding_index_outbox WHERE available_at<=now()
                       ORDER BY available_at,chunk_id LIMIT 1 FOR UPDATE SKIP LOCKED""")
        row = cur.fetchone()
        if not row:
            return False
        chunk, operation = row
        try:
            meta = None
            if operation == "upsert":
                cur.execute("""SELECT coalesce(t.company_id,v.company_id), i.ticket_id,i.section_id,v.version_id,
                                      c.model_revision FROM voc.embedding_chunk c JOIN voc.embedding_item i USING(item_id)
                               LEFT JOIN public.ticket t USING(ticket_id)
                               LEFT JOIN knowledge.section s USING(section_id)
                               LEFT JOIN knowledge.document_version v USING(version_id) WHERE c.chunk_id=%s""", (chunk,))
                meta = cur.fetchone()
            if meta:
                company, ticket, section, version, revision = meta
                payload = {"company": str(company), "kind": "ticket" if ticket else "policy",
                           "source": str(ticket or section), "revision": revision}
                if version:
                    payload["version"] = str(version)
                cur.execute("""SELECT embedding::text FROM voc.embedding_token WHERE chunk_id=%s ORDER BY token_no""", (chunk,))
                vectors = [json.loads(value) for value, in cur]
                client.index_request("PUT", "/points?wait=true", {
                    "points": [{"id": str(chunk), "payload": payload, "vector": vectors}],
                })
            else:
                client.index_request("POST", "/points/delete?wait=true", {"points": [str(chunk)]})
            cur.execute("DELETE FROM voc.embedding_index_outbox WHERE chunk_id=%s", (chunk,))
        except client.Unavailable as error:
            cur.execute("""UPDATE voc.embedding_index_outbox SET attempts=attempts+1,last_error=%s,
                           available_at=now()+make_interval(secs=>least(600,5*(1<<least(attempts,7))))
                           WHERE chunk_id=%s""", (str(error), chunk))
            if str(error) == "http_404":
                # Reinitialize a lost collection on the next worker cycle.
                return "missing"
        return True


def queue_revision():
    with connection.cursor() as cur:
        cur.execute("""UPDATE voc.embedding_item SET state='pending',available_at=now(),
                       lease_id=NULL,attempts=0,last_error=NULL
                       WHERE state='ready' AND model_revision IS DISTINCT FROM %s""", (settings.KURE_REVISION,))


def queue_rebuild():
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO voc.embedding_index_outbox(chunk_id,operation)
                       SELECT chunk_id,'upsert' FROM voc.embedding_chunk
                       ON CONFLICT(chunk_id) DO NOTHING""")
        return cur.rowcount
