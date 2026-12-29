import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from server import BaseEncoder, Encoder, Task, TicketQueries


class QueryTest(unittest.TestCase):
    def test_shared_work(self):
        cache = TicketQueries()
        flag = threading.Event()
        def compute():
            self.assertTrue(flag.wait(3))
            return [[1, 2]]
        with ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(cache.get, 'r', 'private', compute) for _ in range(4)]
            for _ in range(100):
                if cache.joined == 3:
                    break
                time.sleep(.005)
            flag.set()
            self.assertEqual([j.result() for j in jobs], [[[1, 2]]] * 4)
        self.assertEqual((cache.misses, cache.joined), (1, 3))
        self.assertFalse(cache.pending)
        self.assertNotIn('private', repr(cache.ready))
        cache.get('r', 'private', None)[0][0] = 4
        self.assertEqual(cache.get('r', 'private', None), [[1, 2]])

    def test_expiry_capacity_revision_and_failure(self):
        cache = TicketQueries(ttl=120, capacity=2)
        with patch('server.time.monotonic', return_value=0) as clock:
            cache.get('r', 'x', lambda: [[1]])
            self.assertEqual(cache.get('s', 'x', lambda: [[2]]), [[2]])
            cache.get('r', 'y', lambda: [[3]])
            self.assertEqual(len(cache.ready), 2)
            clock.return_value = 119
            self.assertEqual(cache.get('r', 'y', None), [[3]])
            clock.return_value = 120
            with self.assertRaises(RuntimeError):
                cache.get('r', 'y', lambda: self.fail_engine())
            self.assertFalse(cache.pending or cache.ready)
            self.assertEqual(cache.get('r', 'y', lambda: [[4]]), [[4]])

    @staticmethod
    def fail_engine():
        raise RuntimeError('test')

    @patch.dict("os.environ", VIP_GPU_ENABLED="1")
    def test_aws_gpu_preferred_and_cpu_fallback(self):
        e = Encoder('/unused')
        e.key = 'r'
        with patch("gpu_route.attempt", side_effect=[[[1]], None]) as gpu, \
                patch.object(BaseEncoder, "encode", return_value=[[2]]) as cpu:
            for _ in range(2):
                self.assertEqual(e.encode('r', ['x'], task=Task.TICKET_QUERY), [[1]])
            gpu.assert_called_once_with("embedding", "r", ["x"], "TICKET_QUERY")
            cpu.assert_not_called()
            self.assertEqual(e.encode('r', ['x'], task=Task.TICKET), [[2]])
            cpu.assert_called_once_with("r", ["x"], task=Task.TICKET)

    @patch.dict("os.environ", VIP_GPU_ENABLED="1", VIP_CLIENT_TOKEN="private" * 6)
    def test_traced_query_fallback_reasons_are_distinct_and_redacted(self):
        import gpu_route
        e = Encoder('/unused')
        e.key = 'qwen3:test'
        for reason, active, capacity, failure in [
            ("outside_schedule", False, True, None), ("capacity", True, False, None),
            ("timeout", True, True, TimeoutError("private")),
            ("transport", True, True, OSError("private")),
            ("invalid_response", True, True, None),
        ]:
            event = str(uuid4())
            trace = gpu_route.InferenceTrace(event)
            with (self.subTest(reason=reason), patch.object(gpu_route, "active", return_value=active),
                  patch.object(gpu_route, "CAPACITY") as slot,
                  patch.object(gpu_route, "_post", side_effect=failure, return_value=[[0.0]]),
                  patch.object(e.policy, "encode", return_value=[[1.0]]) as cpu,
                  self.assertLogs("vip.gpu", level="INFO") as logs):
                slot.acquire.return_value = capacity
                self.assertEqual(e.encode(e.key, ["private"], task=Task.POLICY_QUERY, trace=trace), [[1.0]])
                self.assertEqual(cpu.call_args.kwargs["query_trace"], event)
                self.assertEqual(trace.backend, "intel")
                self.assertIn("trace_id=" + event, logs.output[0])
                self.assertIn("reason=" + reason, logs.output[0])
                self.assertNotIn("private", str(logs.output))

    def test_scope(self):
        e = Encoder('/unused')
        e.key = 'r'
        with patch.object(BaseEncoder, 'encode', return_value=[[1]]) as f:
            for task in (Task.TICKET_QUERY, Task.POLICY_QUERY, Task.TICKET, Task.POLICY_DOCUMENT):
                for _ in range(2):
                    self.assertEqual(e.encode('r', ['x'], task=task), [[1]])
            self.assertEqual(f.call_count, 7)
            self.assertEqual(e.queries.hits, 1)
            self.assertIn('voc_embedding_ticket_query_cache_hits_total 1', e.metrics.render() + e.queries.metrics())


class QueueIsolationTests(unittest.TestCase):
    def setUp(self):
        self.engine = Encoder("/unused")
        self.engine.key = self.engine.policy.key = "qwen3:test"
        self.entered = threading.Event()
        self.release = threading.Event()

    def test_policy_finishes_during_ticket_and_ticket_followers_share_result(self):
        from unittest.mock import Mock
        import numpy as np
        from embedding_metrics import queue_metrics

        def long_ticket(texts, **options):
            self.entered.set()
            if not self.release.wait(5):
                raise RuntimeError("Test ticket was not released")
            return np.eye(1, 1024)

        e = self.engine
        e.model = Mock()
        e.model.encode.side_effect = long_ticket
        e.policy.model = Mock()
        e.policy.model.encode.return_value = np.eye(1, 1024, k=1)
        with ThreadPoolExecutor(3) as pool:
            try:
                first = pool.submit(e.encode, e.key, ["same"], task=Task.TICKET_QUERY)
                self.assertTrue(self.entered.wait(2))
                duplicate = pool.submit(e.encode, e.key, ["same"], task=Task.TICKET_QUERY)
                policy = pool.submit(e.encode, e.key, ["same"], task=Task.POLICY_QUERY)
                self.assertEqual(policy.result(timeout=2)[0][:2], [0.0, 1.0])
                self.assertFalse(first.done())
                self.assertFalse(duplicate.done())
                lines = queue_metrics(e.queue, "intel", e.policy.queue)
                self.assertIn('voc_embedding_engine_queue_requests{backend="intel",priority="p0_query"} 1', lines)
                self.assertIn('voc_embedding_engine_queue_requests{backend="intel",priority="p0_policy_query"} 0', lines)
            finally:
                self.release.set()
            self.assertEqual(first.result(), duplicate.result())
        self.assertEqual(e.model.encode.call_count, 1)
        self.assertEqual(e.model.encode.call_args.kwargs["prompt"], Task.TICKET_QUERY.prompt)
        self.assertEqual(e.policy.model.encode.call_args.kwargs["prompt"], Task.POLICY_QUERY.prompt)

    def test_policy_failure_and_stale_revision_do_not_change_ticket_path(self):
        from unittest.mock import Mock
        import numpy as np
        e = self.engine
        e.policy.model = Mock()
        e.policy.model.encode.side_effect = RuntimeError("unavailable")
        e.model = Mock()
        e.model.encode.return_value = np.eye(1, 1024)
        with self.assertRaises(RuntimeError):
            e.encode(e.key, ["question"], task=Task.POLICY_QUERY)
        with self.assertRaises(LookupError):
            e.encode("stale", ["question"], task=Task.POLICY_QUERY)
        self.assertEqual(e.encode(e.key, ["question"], task=Task.TICKET_QUERY)[0][0], 1.0)
        self.assertFalse(e.policy.queue._running)
        self.assertFalse(e.queue._running)

    def test_startup_refuses_mismatched_revisions(self):
        with patch.object(BaseEncoder, 'refresh', side_effect=['qwen3:a', 'qwen3:b']):
            with self.assertRaisesRegex(RuntimeError, 'checkpoints must match'):
                self.engine.refresh()


class DrainTest(unittest.TestCase):
    def test_termination_waits_for_accepted_request(self):
        from http.server import BaseHTTPRequestHandler
        from urllib.request import urlopen
        from server import InferenceServer

        entered, resume = threading.Event(), threading.Event()

        class Request(BaseHTTPRequestHandler):
            def do_GET(self):
                entered.set()
                resume.wait(5)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"done")

        srv = InferenceServer(("127.0.0.1", 0), Request)

        def serve():
            with srv:
                srv.serve_forever(poll_interval=0.01)

        def get():
            with urlopen(f"http://127.0.0.1:{srv.server_port}/", timeout=5) as response:
                return response.read()

        with ThreadPoolExecutor(2) as pool:
            serving = pool.submit(serve)
            reply = pool.submit(get)
            try:
                self.assertTrue(entered.wait(2))
                srv.terminate(None, None)
                srv.shutdown()
                self.assertFalse(serving.done())
            finally:
                resume.set()
                srv.shutdown()
            self.assertEqual(reply.result(timeout=2), b"done")
            serving.result(timeout=2)
