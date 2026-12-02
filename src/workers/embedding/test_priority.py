import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from encoder import DIMENSION, POLICY_QUERY_PROMPT, QUERY_PROMPT, Encoder, Task
from worker import ROUTES, encode_request


class RecordingModel:
    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()

    def encode(self, texts, *, prompt, **options):
        text, = texts
        self.calls.append((text, prompt))
        if text == "A":
            self.started.set()
            if not self.release.wait(5):
                raise TimeoutError("Test did not release document A")
        if text == "failed":
            raise RuntimeError("inference failed")
        return np.eye(1, DIMENSION, dtype=np.float32)


class PriorityTest(unittest.TestCase):
    def setUp(self):
        self.encoder = Encoder(".")
        self.encoder.key = "qwen3:test"
        self.model = self.encoder.model = RecordingModel()

    def request(self, path, texts, **extra):
        body = {"model": "Qwen/Qwen3-Embedding-0.6B", "revision": self.encoder.key,
                "mode": "document" if path == "/v1/documents" else "query",
                "items": [{"id": str(i), "text": text} for i, text in enumerate(texts)], **extra}
        return encode_request(self.encoder, ROUTES[path], body)

    def wait_for_lane(self, priority, count):
        queue = self.encoder.queue
        until = time.monotonic() + 4
        while time.monotonic() < until:
            with queue._changed:
                if len(queue._lanes[priority]) == count:
                    return
            time.sleep(.001)
        self.fail(f"Priority {priority} did not receive {count} requests")

    def test_queued_requests_preempt_only_between_pieces_and_keep_fifo(self):
        with ThreadPoolExecutor(6) as pool:
            documents = pool.submit(self.request, "/v1/documents", ["A", "A2"], document_type="policy")
            try:
                self.assertTrue(self.model.started.wait(3))
                other = pool.submit(self.request, "/v1/documents", ["B"], document_type="policy")
                self.wait_for_lane(2, 2)
                ticket = pool.submit(self.request, "/v1/documents", ["T", "T2"], document_type="ticket")
                self.wait_for_lane(1, 1)
                manual = pool.submit(self.request, "/query", ["Q"])
                self.wait_for_lane(0, 1)
                policy = pool.submit(self.request, "/v1/query/policy", ["P"])
                self.wait_for_lane(0, 2)
            finally:
                self.model.release.set()
            self.assertEqual([r["id"] for r in documents.result()["items"]], ["0", "1"])
            for result in (other, ticket, manual, policy):
                self.assertEqual(len(result.result()["items"][0]["vector"]), DIMENSION)
        self.assertEqual(self.model.calls, [("A", ""), ("Q", QUERY_PROMPT), ("P", POLICY_QUERY_PROMPT),
                                            ("T", ""), ("T2", ""), ("A2", ""), ("B", "")])

    def test_failed_request_releases_queue_and_legacy_query_still_returns_array(self):
        with self.assertRaises(RuntimeError):
            self.request("/v1/documents", ["failed", "must not run"], document_type="policy")
        vector = encode_request(self.encoder, Task.TICKET_QUERY, {"model": self.encoder.key, "text": "Q"})
        self.assertEqual(len(vector), DIMENSION)
        self.assertEqual(self.model.calls, [("failed", ""), ("Q", QUERY_PROMPT)])

    def test_ticket_refill_keeps_queued_document_behind_committed_tickets(self):
        with ThreadPoolExecutor(2) as pool:
            with self.encoder.queue.ticket_backlog():
                doc = pool.submit(self.request, "/v1/documents", ["B"], document_type="policy")
                self.wait_for_lane(2, 1)
                self.request("/query", ["Q"])
                self.request("/v1/documents", ["T1"], document_type="ticket")
                self.request("/v1/documents", ["T2"], document_type="ticket")
            doc.result(timeout=3)
        self.assertEqual([t for t, _ in self.model.calls], ["Q", "T1", "T2", "B"])

    def test_batch_validation_precedes_inference_and_revision_is_pinned(self):
        for args in ({"mode": "query"}, {"mode": "documnet"}, {"items": []},
                     {"items": [{"id": "0", "text": "ok"}, {"id": "0", "text": "bad"}]}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.request("/v1/documents", ["doc"], document_type="policy", **args)
        with self.assertRaises(ValueError):
            self.request("/v1/query/policy", ["a", "b"])
        with self.assertRaises(ValueError):
            self.request("/v1/documents", ["a"] * 5, document_type="ticket")
        for args in ({"revision": "qwen3:stale"}, {"model": "nlpai-lab/KURE-v1"}):
            with self.subTest(args=args), self.assertRaises(LookupError):
                self.request("/v1/query/policy", ["q"], **args)
        self.assertEqual(self.model.calls, [])

    def test_document_type_is_required_and_only_valid_on_the_document_route(self):
        for fields in ({}, {"document_type": None}, {"document_type": "other"}, {"document_type": ""}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "document_type"):
                self.request("/v1/documents", ["doc"], **fields)
        for path in ("/query", "/v1/query/policy"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "document_type"):
                self.request(path, ["question"], document_type="ticket")
        with self.assertRaisesRegex(ValueError, "document_type"):
            encode_request(self.encoder, Task.POLICY_DOCUMENT, {"model": self.encoder.key, "text": "doc"})
        self.assertEqual(self.model.calls, [])

    def test_kure_keeps_unprefixed_queries(self):
        self.encoder.key = "kure-v1:test"
        for task in (Task.TICKET_QUERY, Task.POLICY_QUERY, Task.TICKET, Task.POLICY_DOCUMENT):
            self.encoder.encode(self.encoder.key, ["text"], task=task)
        self.assertEqual(self.model.calls, [("text", "")] * 4)

    def test_revision_rechecked_when_a_waiting_request_starts(self):
        with ThreadPoolExecutor(1) as pool:
            with self.encoder.queue.ticket_backlog():
                pending = pool.submit(self.request, "/v1/documents", ["old"], document_type="policy")
                self.wait_for_lane(2, 1)
                with self.encoder.lock:
                    self.encoder.key = "qwen3:updated"
            with self.assertRaises(LookupError):
                pending.result(timeout=3)
        self.request("/v1/documents", ["new"], document_type="policy")
        self.assertEqual(self.model.calls, [("new", "")])


if __name__ == "__main__":
    unittest.main()
