"""Serve the Intel gateway and its PostgreSQL ticket indexer."""
import json
import logging
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from encoder import DIMENSION, Task
from intel_gateway import IntelGateway
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest


LOG = logging.getLogger("ticket-embeddings")
BATCH = 4
ROUTES = {"/query": Task.TICKET_QUERY, "/v1/query/policy": Task.POLICY_QUERY,
          "/v1/documents": Task.POLICY_DOCUMENT}
MODEL_IDS = {"qwen3": "Qwen/Qwen3-Embedding-0.6B", "kure-v1": "nlpai-lab/KURE-v1"}
QUEUE = """
    WITH queued AS (
        SELECT company_id,event_id,body_version,preprocess_version,queued_at FROM voc.ticket_analysis_outbox
        WHERE analysis_kind='embedding' AND published_at IS NULL
        ORDER BY queued_at,event_id LIMIT %s
    )
    SELECT q.*,t.ticket_id,t.embedding_model,t.embedding IS NOT NULL AS ready,
           EXTRACT(epoch FROM clock_timestamp()-q.queued_at)*1000 AS wait_ms FROM queued q
    LEFT JOIN public.ticket_message m ON m.source_event_id=q.event_id
    LEFT JOIN public.visible_ticket t ON t.ticket_id=m.ticket_id AND t.company_id=q.company_id
        AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
    ORDER BY q.queued_at,q.event_id
"""
BACKFILL = """
    (SELECT ticket_id FROM public.visible_ticket WHERE (agent_state IS NULL OR agent_state='HANDOFF')
        AND (embedding_model IS NULL OR embedding IS NULL)
     ORDER BY created_at DESC,ticket_id LIMIT %(limit)s)
    UNION ALL
    (SELECT ticket_id FROM public.visible_ticket WHERE (agent_state IS NULL OR agent_state='HANDOFF') AND embedding_model < %(model)s AND embedding IS NOT NULL
     LIMIT %(limit)s)
    UNION ALL
    (SELECT ticket_id FROM public.visible_ticket WHERE (agent_state IS NULL OR agent_state='HANDOFF') AND embedding_model > %(model)s AND embedding IS NOT NULL
     LIMIT %(limit)s)
    LIMIT %(limit)s
"""


def next_batch(db, key):
    jobs = db.execute(QUEUE, (BATCH,)).fetchall()
    if jobs:
        ids = list(dict.fromkeys(r["ticket_id"] for r in jobs
                                 if r["ticket_id"] and (not r["ready"] or r["embedding_model"] != key)))
    else:
        ids = [r["ticket_id"] for r in db.execute(BACKFILL, {"model": key, "limit": BATCH})]
    if ids:
        rows = db.execute("""SELECT t.ticket_id,t.company_id,t.embedding_revision,t.agent_state,voc.ticket_embedding_text(t.ticket_id) AS body
                             FROM unnest(%s::uuid[]) WITH ORDINALITY AS wanted(id,pos)
                             JOIN public.visible_ticket t ON t.ticket_id=wanted.id
                             WHERE t.agent_state IS NULL OR t.agent_state='HANDOFF' ORDER BY wanted.pos""",
                          (ids,)).fetchall()
    else:
        rows = []
    return jobs, rows


def ticket_vectors(encoder, key, rows, *, traces=None):
    """Preserve tenant scopes and order across bounded batches of long handoffs."""
    import math
    if not any(r.get("agent_state") == "HANDOFF" and len(r["body"]) > 512 for r in rows):
        return encoder.encode(key, [r["body"] for r in rows], task=Task.TICKET,
                              scopes=[(str(r["company_id"]), str(r["ticket_id"])) for r in rows],
                              **({"traces": traces} if traces else {})) if rows else []
    result = []
    for index, row in enumerate(rows):
        text = row["body"]
        scope = (str(row["company_id"]), str(row["ticket_id"]))
        width = 512 if row.get("agent_state") == "HANDOFF" else max(1,len(text))
        total = None
        for offset in range(0, len(text), BATCH * width):
            parts = [text[i:i+width] for i in range(offset, min(offset+BATCH*width, len(text)), width)]
            vectors = encoder.encode(key, parts, task=Task.TICKET, scopes=[scope]*len(parts),
                                     **({"traces": [traces[index]] * len(parts)} if traces else {}))
            for part, vector in zip(parts, vectors, strict=True):
                if len(text) <= width:
                    total = vector
                    break
                if total is None:
                    total = [0.] * len(vector)
                total = [a + len(part)*v for a,v in zip(total, vector, strict=True)]
        if len(text) > width:
            norm = math.hypot(*total)
            if not norm:
                raise ValueError("zero aggregate embedding")
            total = [v/norm for v in total]
        result.append(total)
    return result


def store_batch(db, encoder, key, jobs, rows):
    # An edit invalidates the vector and increments the revision during inference.
    # Only take row locks to persist a result that still matches its input.
    started = time.monotonic()
    # Several message events may invalidate one ticket. Keep the IDs aligned
    # with each row when TicketBatches merges it with unrelated chunk calls.
    by_ticket = {}
    for job in jobs:
        if job.get("ticket_id") and job.get("event_id"):
            try:
                event = str(UUID(str(job["event_id"])))
            except ValueError:
                continue
            by_ticket.setdefault(job["ticket_id"], []).append(event)
    metadata = {"traces": [by_ticket.get(row["ticket_id"], ()) for row in rows]} if by_ticket else {}
    vectors = ticket_vectors(encoder, key, rows, **metadata)
    encoded = time.monotonic()
    with db.transaction():
        for row, vector in zip(rows, vectors, strict=True):
            db.execute("""UPDATE public.ticket SET embedding=%s::vector,embedding_model=%s
                          WHERE ticket_id=%s AND embedding_revision=%s""",
                       (json.dumps(vector), key, row["ticket_id"], row["embedding_revision"]))
        for job in jobs:
            db.execute("""UPDATE voc.ticket_analysis_outbox SET published_at=clock_timestamp()
                          WHERE company_id=%(company_id)s AND event_id=%(event_id)s AND body_version=%(body_version)s
                            AND preprocess_version=%(preprocess_version)s AND analysis_kind='embedding'
                            AND published_at IS NULL""", job)
    for row in rows:
        for event in dict.fromkeys(by_ticket.get(row["ticket_id"], ())):
            LOG.info("trace_id=%s stage=embedding_worker kind=embedding batch_encode_ms=%.2f",
                     event, (encoded-started)*1000)
    LOG.info("ticket_store rows=%d oldest_wait_ms=%.2f encode_ms=%.2f pg_ms=%.2f",
             len(rows), max((job["wait_ms"] for job in jobs), default=0),
             (encoded-started)*1000, (time.monotonic()-encoded)*1000)


def drain_tickets(db, encoder):
    while key := encoder.key:
        jobs, rows = next_batch(db, key)
        if not jobs and not rows:
            return
        store_batch(db, encoder, key, jobs, rows)


def connect():
    dsn = os.environ.get("DATABASE_URL", "dbname=voc")
    secret = Path("/run/secrets/postgres_password")
    options = {}
    if not psycopg.conninfo.conninfo_to_dict(dsn).get("password") and not os.getenv("PGPASSWORD") and secret.is_file():
        options["password"] = secret.read_text().strip()
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row, **options)


def watch_checkpoint(encoder):
    last_key = None
    while True:
        try:
            key = encoder.refresh()
            if key and key != last_key:
                LOG.info("Active embedding revision: %s", key)
            last_key = key
        except Exception:
            LOG.exception("Embedding checkpoint refresh will retry")
        time.sleep(2)


def index_loop(encoder):
    # Keep checking Intel readiness even when the DB connection is unavailable.
    threading.Thread(target=watch_checkpoint, args=(encoder,), daemon=True, name="embedding-checkpoint").start()
    while True:
        try:
            with connect() as db:
                # One indexer per database; HTTP replicas can still serve queries.
                if not db.execute("SELECT pg_try_advisory_lock(129731, 19487) AS acquired").fetchone()["acquired"]:
                    time.sleep(2)
                    continue
                db.execute("LISTEN voc_ticket_embedding_pending")
                while True:
                    drain_tickets(db, encoder)
                    # The timeout also picks up old rows and recovers missed notifications.
                    for _ in db.notifies(timeout=2, stop_after=1):
                        pass
        except Exception:
            LOG.exception("Ticket embedding indexer will retry")
            time.sleep(5)


def encode_request(encoder, task, data, *, trace_id=None):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    document = task is Task.POLICY_DOCUMENT
    if document:
        document_type = data.get("document_type")
        if document_type not in ("ticket", "policy"):
            raise ValueError("document_type must be ticket or policy")
        if document_type == "ticket":
            task = Task.TICKET
    elif "document_type" in data:
        raise ValueError("document_type is only valid for documents")

    options = {}
    if task is Task.POLICY_QUERY and trace_id:
        try:
            if str(UUID(trace_id)) == trace_id:
                options["query_trace"] = trace_id
        except ValueError:
            pass  # Untrusted metadata cannot change routing or enter the logs.
    if not any(field in data for field in ("items", "revision", "mode")):
        text = data.get("text")
        if not isinstance(text, str) or len(text) > 16000:
            raise ValueError("Invalid text")
        return encoder.encode(data.get("model"), [text], task=task, **options)[0]

    mode = "document" if document else "query"
    items = data.get("items")
    if ("text" in data or data.get("mode", mode) != mode or not isinstance(items, list)
            or not 1 <= len(items) <= (4 if document else 1)):
        raise ValueError("Invalid mode or batch size")
    ids = []
    texts = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid item")
        ident, text = item.get("id"), item.get("text")
        if (type(ident) not in (int, str) or ident == "" or ident in ids
                or not isinstance(text, str) or not text.strip() or len(text) > 16000):
            raise ValueError("Invalid item id or text")
        ids.append(ident)
        texts.append(text)
    revision, model = data.get("revision"), data.get("model")
    if not isinstance(revision, str) or not isinstance(model, str):
        raise ValueError("Expected model and revision")
    if MODEL_IDS.get(revision.partition(":")[0]) != model:
        raise LookupError("Model and revision do not match")
    scope = data.get("ticket_scope")
    if scope is not None:
        if (task is not Task.TICKET or not isinstance(scope, list) or len(scope) != 2
                or not all(isinstance(part, str) for part in scope)):
            raise ValueError("Invalid ticket scope")
        options["scopes"] = [tuple(str(UUID(part)) for part in scope)] * len(texts)
        # Either the chunk worker or the outbox worker can win the single-flight race.
        if trace_id is not None:
            options["traces"] = [(str(UUID(trace_id)),)] * len(texts)
    vectors = encoder.encode(revision, texts, task=task, **options)
    return {"model": model, "revision": revision,
            "items": [{"id": ident, "vector": vec} for ident, vec in zip(ids, vectors, strict=True)]}


def query_handler(encoder):
    class Query(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                body, mime, status = generate_latest(), CONTENT_TYPE_LATEST, 200
            elif self.path == "/healthz":
                body = json.dumps({"status": "ready" if encoder.key else "not_ready",
                                   "revision": encoder.key, "dimension": DIMENSION,
                                   "backend": "intel" if encoder.key else "none"}).encode()
                mime, status = "application/json", 200 if encoder.key else 503
            else:
                return self.send_error(404)
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            task = ROUTES.get(self.path)
            if task is None:
                return self.send_error(404)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= (800000 if task is Task.POLICY_DOCUMENT else 120000):
                    return self.send_error(400)
                data = json.loads(self.rfile.read(size))
                result = encode_request(encoder, task, data, trace_id=self.headers.get("X-VIP-Trace-ID"))
            except LookupError:
                return self.send_error(409)
            except (ValueError, TypeError):
                return self.send_error(400)
            except RuntimeError:
                if task is Task.POLICY_QUERY:
                    LOG.error("Policy embedding inference failed")
                else:
                    LOG.exception("Embedding inference failed")
                return self.send_error(503)
            body = json.dumps(result, allow_nan=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Query


class GatewayServer(ThreadingHTTPServer):
    # server_close waits for in-flight requests after serve_forever exits.
    daemon_threads = False

    def terminate(self, signum, frame):
        # BaseServer.shutdown must run outside the serve_forever thread.
        threading.Thread(target=self.shutdown, daemon=True).start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    encoder = IntelGateway(os.getenv("REMOTE_EMBEDDING_BASE_URL", ""), os.getenv("VOC_EMBEDDING_REVISION", ""))
    if not encoder.base or not encoder.expected:
        LOG.warning("Intel URL or revision missing, leaving ticket jobs pending")
    threading.Thread(target=index_loop, args=(encoder,), daemon=True).start()
    with GatewayServer(("0.0.0.0", 8080), query_handler(encoder)) as server:
        signal.signal(signal.SIGTERM, server.terminate)
        server.serve_forever()
