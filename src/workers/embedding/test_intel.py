import sys
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import numpy as np

from encoder import DIMENSION, Task
from intel_gateway import IntelGateway, MODEL
from ticket_batches import TicketBatches
from worker import encode_request, store_batch


REVISION = "qwen3:test"


class BatchTest(unittest.TestCase):
    def test_gateway_shutdown_waits_for_inflight_request(self):
        from http.client import HTTPConnection
        from http.server import BaseHTTPRequestHandler
        from worker import GatewayServer

        started, release, closed = threading.Event(), threading.Event(), threading.Event()

        class SlowRequest(BaseHTTPRequestHandler):
            def do_GET(self):
                started.set()
                release.wait(5)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"finished")

        server = GatewayServer(("127.0.0.1", 0), SlowRequest)

        def serve():
            with server:
                server.serve_forever(poll_interval=0.01)
            closed.set()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = HTTPConnection(*server.server_address, timeout=5)
        try:
            client.request("GET", "/")
            self.assertTrue(started.wait(3))
            server.terminate(None, None)
            self.assertFalse(closed.wait(0.2))
            release.set()
            self.assertEqual(client.getresponse().read(), b"finished")
            self.assertTrue(closed.wait(3))
        finally:
            release.set()
            client.close()
            server.shutdown()
            thread.join(3)

    def test_long_handoff_includes_the_last_chunk(self):
        from worker import ticket_vectors
        encoder = Mock()
        parts = []

        def encode(key, texts, task, scopes):
            self.assertLessEqual(len(texts), 4)
            self.assertEqual(scopes, [("company", "ticket")] * len(texts))
            parts.extend(texts)
            return [[0, 1] if "끝" in t else [1, 0] for t in texts]

        encoder.encode.side_effect = encode
        text = "가" * 17000 + "끝"
        vector, = ticket_vectors(encoder, "model", [dict(body=text, company_id="company",
                                                       ticket_id="ticket", agent_state="HANDOFF")])
        self.assertEqual("".join(parts), text)
        self.assertGreater(vector[1], 0)
        self.assertAlmostEqual(sum(x*x for x in vector), 1)


    def batcher(self, send, **kwargs):
        batch = TicketBatches(send, **kwargs)
        self.addCleanup(batch.close)
        return batch

    def test_inflight_scope_and_exact_input(self):
        entered, release = threading.Event(), threading.Event()

        def send(texts):
            entered.set()
            self.assertTrue(release.wait(3))
            return texts

        batch = self.batcher(Mock(side_effect=send))
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(batch.encode, REVISION, ["one"], [("tenant", "ticket")])
            self.assertTrue(entered.wait(3))
            # The second caller joins work in progress, before a vector exists.
            same = batch._submit(REVISION, "one", ("tenant", "ticket"))
            release.set()
            self.assertEqual(first.result(), [same.result()])
        self.assertEqual(batch.reused, 1)
        for key, text, scope in [(REVISION, "one ", ("tenant", "ticket")),
                                 (REVISION, "one", ("other", "ticket")),
                                 (REVISION, "one", ("tenant", "other")),
                                 ("qwen3:new", "one", ("tenant", "ticket"))]:
            self.assertEqual(batch.encode(key, [text], [scope]), [text])
        self.assertEqual(batch.send.call_count, 5)

    def test_expiration_capacity_and_unscoped_requests(self):
        for options in (dict(ttl=0), dict(capacity=1)):
            batch = self.batcher(Mock(side_effect=lambda x: x), **options)
            for scope in ("a", "b", "a", None, None):
                batch.encode(REVISION, ["text"], [scope])
            self.assertEqual(batch.reused, 0)
            self.assertLessEqual(len(batch.recent), batch.capacity)

    def test_failure_retries_and_batch_cap(self):
        batch = self.batcher(Mock(side_effect=[RuntimeError(), [], list("abcd"), ["e"]]))
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                batch.encode(REVISION, ["a"], ["id"])
        self.assertEqual(batch.encode(REVISION, list("abcde"), ["id"]*5), list("abcde"))
        self.assertEqual([len(c.args[0]) for c in batch.send.call_args_list], [1, 1, 4, 1])


class IntelTest(unittest.TestCase):
    def setUp(self):
        self.gateway = IntelGateway("http://intel:8080", REVISION)
        self.addCleanup(self.gateway.tickets.close)
        self.scope = (str(uuid4()), str(uuid4()))
        self.row = dict(company_id=self.scope[0], ticket_id=self.scope[1], embedding_revision=1, body="배송")
        self.body = dict(model=MODEL, revision=REVISION, mode="document", document_type="ticket",
                         ticket_scope=list(self.scope), items=[dict(id="item", text="배송")])

    def test_chunk_starts_first_and_indexer_joins_the_same_traced_call(self):
        self.gateway.key = REVISION
        event = str(uuid4())
        started, joined = threading.Event(), threading.Event()

        def send(texts, *, trace_ids):
            started.set()
            self.assertTrue(joined.wait(3))
            return [[1.] + [0.] * (DIMENSION-1)]

        jobs = [dict(ticket_id=self.scope[1], event_id=event, wait_ms=1)]
        submit = self.gateway.tickets._submit

        def observe(*args):
            future = submit(*args)
            if self.gateway.tickets.reused:
                joined.set()
            return future

        with (patch.object(self.gateway.tickets, "send", side_effect=send) as remote,
              patch.object(self.gateway.tickets, "_submit", side_effect=observe),
              ThreadPoolExecutor(1) as pool):
            first = pool.submit(encode_request, self.gateway, Task.POLICY_DOCUMENT, self.body, trace_id=event)
            self.assertTrue(started.wait(3))
            store_batch(MagicMock(), self.gateway, REVISION, jobs, [self.row])
            self.assertEqual(first.result()["items"][0]["vector"][0], 1)
            remote.assert_called_once_with(["배송"], trace_ids=(event,))
        self.assertEqual(self.gateway.tickets.reused, 1)
        with self.assertRaises(ValueError):
            encode_request(self.gateway, Task.POLICY_DOCUMENT, self.body, trace_id="bad")

    def test_invalid_metadata_is_not_forwarded_for_policy_queries(self):
        self.gateway.key = REVISION
        with patch.object(self.gateway, "_request", return_value=[1.] + [0.] * (DIMENSION-1)) as request:
            for invalid in (None, "private", str(uuid4()) + "," + str(uuid4())):
                encode_request(self.gateway, Task.POLICY_QUERY, {"model": REVISION, "text": "쇼핑"},
                               trace_id=invalid)
                self.assertFalse(request.call_args.kwargs["trace_ids"])

    @patch.dict("os.environ", VIP_GPU_ENABLED="1", VIP_TICKET_GPU_IP="100.64.0.1",
                VIP_TICKET_GPU_CA="fixture", VIP_CLIENT_TOKEN="secret" * 8)
    def test_policy_timing_survives_http_gpu_failure_and_local_fallback(self):
        ml = Path(__file__).resolve().parents[2] / "ml"
        with patch.object(sys, "path", [str(ml / "embedding-inference"), str(ml / "serving"), *sys.path]):
            import server as inference
            import gpu_route
        engine = inference.Encoder(".")
        engine.key = engine.policy.key = self.gateway.key = REVISION
        engine.policy.model = Mock()
        engine.policy.model.encode.return_value = np.eye(1, DIMENSION, k=1)
        server = ThreadingHTTPServer(("127.0.0.1", 0), inference.query_handler(engine))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.gateway.base = f"http://127.0.0.1:{server.server_port}"
        body = dict(model=MODEL, revision=REVISION, mode="query", items=[dict(id="0", text="private")])
        with patch.object(gpu_route, "active", return_value=True), \
                patch.object(gpu_route.ssl, "create_default_context"), \
                patch.object(gpu_route.http.client, "HTTPSConnection") as connection:
            conn = connection.return_value
            reply = conn.getresponse.return_value
            reply.read.return_value = json.dumps(dict(kind="embedding", version=REVISION, infer_ms=4.5,
                                                       result=np.eye(1, DIMENSION).tolist())).encode()
            for status, detail, reason in (
                (200, None, None), (503, None, "http_503"),
                (503, "slot_busy", "http_503_slot_busy"), (503, "model_error", "http_503_model_error"),
                (503, "private", "http_503"), (500, "slot_busy", "http_500"),
            ):
                event = str(uuid4())
                reply.status = status
                reply.getheader.return_value = detail
                with self.assertLogs(level="INFO") as logs:
                    result = encode_request(self.gateway, Task.POLICY_QUERY, body, trace_id=event)
                self.assertEqual(result["items"][0]["vector"][int(status != 200)], 1)
                self.assertEqual(conn.request.call_args.args[-1]["X-VIP-Trace-ID"], event)
                self.assertNotIn(event, str(result))
                self.assertNotIn("private", str(logs.output))
                self.assertNotIn("secret", str(logs.output))
                trace = " ".join(line for line in logs.output if event in line)
                for key in ("stage=policy_gateway", "stage=policy_engine", "wait_ms=", "upstream_ms="):
                    self.assertIn(key, trace)
                if status == 200:
                    self.assertIn("backend=aws_gpu", trace)
                    self.assertIn("infer_ms=4.5", trace)
                    self.assertNotIn("stage=policy_cpu", trace)
                else:
                    for key in (f"reason={reason} ", "backend=intel", "stage=policy_cpu", "queue_ms="):
                        self.assertIn(key, trace)

            # An attempted CPU fallback is not proof of a successful result.
            event = str(uuid4())
            engine.policy.model.encode.side_effect = RuntimeError("private backend error")
            with self.assertLogs(level="INFO") as logs, self.assertRaises(RuntimeError):
                encode_request(self.gateway, Task.POLICY_QUERY, body, trace_id=event)
            trace = " ".join(line for line in logs.output if event in line)
            self.assertIn("stage=policy_engine outcome=error", trace)
            self.assertIn("backend=none", trace)
            self.assertNotIn("private", str(logs.output))

    def test_policy_cpu_deadline_is_below_web_limit_and_ticket_is_unchanged(self):
        with patch.object(self.gateway, "_request", return_value=[1.] + [0.] * (DIMENSION-1)) as request:
            for task in (Task.TICKET_QUERY, Task.POLICY_QUERY):
                self.gateway._remote(task, ["배송"])
            ticket, policy = (c.args[-1] for c in request.call_args_list)
            self.assertEqual((ticket, policy), (40, 5))
            self.assertLess(policy + self.gateway.policy_gate._max_wait, 6)

    @patch.dict("os.environ", VIP_GPU_ENABLED="1")
    def test_batched_trace_survives_gateway_http_and_cpu_fallback(self):
        ml = Path(__file__).resolve().parents[2] / "ml"
        with patch.object(sys, "path", [str(ml / "embedding-inference"), str(ml / "serving"), *sys.path]):
            import server as inference
            import gpu_route
        engine = inference.Encoder(".")
        engine.key = engine.policy.key = REVISION
        server = ThreadingHTTPServer(("127.0.0.1", 0), inference.query_handler(engine))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.gateway.base = f"http://127.0.0.1:{server.server_port}"
        self.gateway.key = REVISION
        rows = [self.row, dict(self.row, ticket_id=str(uuid4()), body="private")]
        jobs = [dict(ticket_id=rows[i]["ticket_id"], event_id=uuid4(), wait_ms=1) for i in (0, 0, 1)]
        ids = tuple(str(job["event_id"]) for job in jobs)
        vectors = np.eye(2, DIMENSION).tolist()
        with patch.object(gpu_route, "attempt", side_effect=[vectors, None]) as gpu, \
                patch.object(inference.BaseEncoder, "encode", return_value=vectors) as cpu:
            for backend in ("aws_gpu", "intel"):
                with self.assertLogs("embedding-inference", level="INFO") as logs:
                    store_batch(MagicMock(), self.gateway, REVISION, jobs, rows)
                self.assertEqual(gpu.call_args.kwargs, {"trace_ids": ids})
                self.assertEqual([r.getMessage() for r in logs.records],
                                 [f"trace_id={event} kind=embedding backend={backend}" for event in ids])
                with self.assertLogs("embedding.batches", level="INFO") as cache:
                    store_batch(MagicMock(), self.gateway, REVISION, jobs, rows)
                self.assertEqual(sum("reuse=cache" in line for line in cache.output), len(ids))
                rows = [dict(row, body=row["body"] + "2") for row in rows]
            self.assertEqual(gpu.call_count, 2)
            cpu.assert_called_once()

    def test_gateway_engine_http_and_two_storage_paths(self):
        intel = Path(__file__).resolve().parents[2] / "ml" / "embedding-inference"
        with patch.object(sys, "path", [str(intel), *sys.path]):
            import server as inference
        engine = inference.Encoder(".")
        engine.key = engine.policy.key = REVISION
        engine.model = Mock()
        engine.policy.model = Mock()
        engine.policy.model.encode.return_value = np.eye(1, DIMENSION)
        engine.model.encode.side_effect = lambda texts, **kwargs: np.eye(len(texts), DIMENSION)
        server = ThreadingHTTPServer(("127.0.0.1", 0), inference.query_handler(engine))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.gateway.base = f"http://127.0.0.1:{server.server_port}"
        self.assertEqual(self.gateway.refresh(), REVISION)
        db = MagicMock()
        store_batch(db, self.gateway, REVISION, [{"wait_ms": 2}], [self.row])
        self.assertEqual(db.execute.call_count, 2)
        result = encode_request(self.gateway, Task.POLICY_DOCUMENT, self.body)
        self.assertEqual(result["items"][0]["vector"][0], 1)
        self.assertEqual(self.gateway.tickets.reused, 1)
        engine.model.encode.assert_called_once()
        self.gateway.encode(REVISION, ["배송", "교환", "반품"], task=Task.TICKET, scopes=[self.scope]*3)
        self.assertEqual(engine.model.encode.call_args.args[0], ["교환", "반품"])
        # Neither queries nor policy documents may hit the ticket cache.
        for task in (Task.TICKET_QUERY, Task.POLICY_QUERY, Task.POLICY_DOCUMENT):
            self.gateway.encode(REVISION, ["배송"], task=task)
            model = engine.policy.model if task is Task.POLICY_QUERY else engine.model
            self.assertEqual(model.encode.call_args.kwargs["prompt"], task.prompt)
        self.assertEqual(engine.model.encode.call_count, 4)
        engine.policy.model.encode.assert_called_once()

    def test_unavailable_or_malformed_does_not_ack(self):
        db = MagicMock()
        with patch.object(self.gateway, "_request", return_value={"status": "ready", "revision": "old",
                                                                "dimension": DIMENSION}):
            self.assertIsNone(self.gateway.refresh())
            with self.assertRaises(RuntimeError):
                store_batch(db, self.gateway, REVISION, [{"wait_ms": 2}], [self.row])
        self.gateway.key = REVISION
        bad = dict(model=MODEL, revision=REVISION, items=[dict(id="0", vector=[0.]*DIMENSION)])
        with patch.object(self.gateway, "_request", side_effect=[RuntimeError(), bad]):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    store_batch(db, self.gateway, REVISION, [{"wait_ms": 2}], [self.row])
        db.transaction.assert_not_called()
        db.execute.assert_not_called()
        self.assertFalse(self.gateway.tickets.recent)

    def test_response_identity_and_scope_boundaries(self):
        self.gateway.key = REVISION
        rows = [dict(id=str(i), vector=v.tolist()) for i, v in enumerate(np.eye(2, DIMENSION))]
        reply = dict(model=MODEL, revision=REVISION, items=rows[::-1])
        with patch.object(self.gateway, "_request", return_value=reply) as remote:
            vectors = self.gateway.encode(REVISION, ["가", "나"], task=Task.TICKET, scopes=[self.scope]*2)
            self.assertEqual(vectors[0][:2], [1, 0])
            self.assertNotIn("ticket_scope", remote.call_args.args[1])
            reply["items"] = rows[:1]*2
            with self.assertRaises(RuntimeError):
                self.gateway.encode(REVISION, ["다", "라"], task=Task.TICKET)
        for options in (dict(document_type="policy"), dict(ticket_scope=["bad", "id"])):
            with self.assertRaises(ValueError):
                encode_request(self.gateway, Task.POLICY_DOCUMENT, self.body | options)


class PolicyAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.gateway = IntelGateway("http://intel:8080", REVISION)
        self.gateway.key = REVISION
        self.addCleanup(self.gateway.tickets.close)

    def test_query_and_document_wait_budgets_are_independent(self):
        gate = self.gateway.policy_gate
        with patch.object(gate._changed, "wait_for", return_value=False) as wait:
            with gate.admit(query=True):
                with gate.admit(query=False):
                    self.assertEqual((gate._queries, gate._documents), (1, 1))
            self.assertEqual([call.args[1] for call in wait.call_args_list], [.80, .30])
        self.assertEqual((gate._queries, gate._running_queries, gate._documents), (0, 0, 0))

    def test_query_follows_running_document_before_next_batch(self):
        gate = self.gateway.policy_gate
        gate._max_wait = 2
        entered = threading.Event()
        order = []

        def run(task, texts, trace_ids):
            order.extend(texts)
            return [texts]

        def query():
            with gate._changed:
                entered.set()
                return self.gateway.encode(REVISION, ["question"], task=Task.POLICY_QUERY)

        with patch.object(self.gateway, "_remote", side_effect=run), ThreadPoolExecutor(2) as pool:
            with gate.admit(query=False):
                q = pool.submit(query)
                self.assertTrue(entered.wait(1))
                with gate._changed:
                    self.assertEqual(gate._queries, 1)
                d = pool.submit(self.gateway.encode, REVISION, ["next"], task=Task.POLICY_DOCUMENT)
                self.assertFalse(q.done())
            self.assertEqual(q.result(timeout=3), [["question"]])
            self.assertEqual(d.result(timeout=3), [["next"]])
        self.assertEqual(order, ["question", "next"])

    def test_second_query_waits_for_first_but_cannot_block_indefinitely(self):
        gate = self.gateway.policy_gate
        gate._max_wait = 2
        waiting = threading.Event()

        def follower():
            with gate._changed:
                waiting.set()
                with gate.admit(query=True):
                    return gate._running_queries

        with ThreadPoolExecutor(1) as pool:
            with gate.admit(query=True):
                f = pool.submit(follower)
                self.assertTrue(waiting.wait(1))
                with gate._changed:
                    self.assertEqual((gate._queries, gate._running_queries), (2, 1))
                    self.assertFalse(f.done())
            self.assertEqual(f.result(timeout=1), 1)
            gate._max_wait = 0
            with gate.admit(query=True):
                self.assertEqual(pool.submit(follower).result(timeout=1), 2)
            self.assertEqual((gate._queries, gate._running_queries), (0, 0))

    def test_interrupted_admission_does_not_hold_slot(self):
        gate = self.gateway.policy_gate
        with patch.object(gate._changed, "wait_for", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            with gate.admit(query=True):
                self.fail("interrupted query must not run")
        self.assertEqual((gate._queries, gate._running_queries), (0, 0))

    def test_deadline_and_error_release(self):
        gate = self.gateway.policy_gate
        gate._max_wait = gate._document_wait = 0
        with patch.object(self.gateway, "_remote", side_effect=RuntimeError("unavailable")):
            for task in (Task.POLICY_DOCUMENT, Task.POLICY_QUERY):
                with gate.admit(query=task is Task.POLICY_DOCUMENT):
                    with self.assertRaises(RuntimeError):
                        self.gateway.encode(REVISION, ["text"], task=task)
                self.assertEqual((gate._queries, gate._documents), (0, 0))

    def test_ticket_traffic_bypasses_policy_gate(self):
        with patch.object(self.gateway.policy_gate, "admit") as call, \
                patch.object(self.gateway, "_remote", return_value=[[1.]]):
            for task in (Task.TICKET, Task.TICKET_QUERY):
                self.gateway._send(task, ["ticket"])
            call.assert_not_called()
