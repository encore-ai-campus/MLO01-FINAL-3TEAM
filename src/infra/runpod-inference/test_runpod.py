import datetime as dt
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import broker
import create
import render
import schedule

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ml/serving"))
import gpu_route

IMAGE = "example.invalid/private/model@sha256:" + "f" * 64
ENV = {"RUNPOD_ENDPOINT_ID": "unit123", "RUNPOD_INFERENCE_KEY": "fake",
       "RUNPOD_MANAGEMENT_KEY": "manage", "PRIVATE_IMAGE": IMAGE, "GPU_ENABLED": "1",
       "VIP_GATEWAY": "vip-inference.example.ts.net", "RUNPOD_REGISTRY_AUTH_ID": "private"}
OPEN = dt.datetime(2026, 12, 22, 13, tzinfo=schedule.KST)
DATA = {"kind": "sentiment", "version": "s", "texts": ["test-content"]}
EMBED = {"kind": "embedding", "version": "e", "texts": ["test-content"], "task": "TICKET"}
GOOD = {"label": "부정", "score": .99}


@patch.dict(os.environ, ENV, clear=True)
class Management(unittest.TestCase):
    def test_kst(self):
        for minutes, expected in ((-1, False), (0, True), (299, True), (300, False),
                                  (4 * 1440, False), (5 * 1440, False)):
            now = (OPEN + dt.timedelta(minutes=minutes)).astimezone(dt.timezone.utc)
            self.assertEqual(schedule.window(now), expected)

    def test_create(self):
        del os.environ["RUNPOD_ENDPOINT_ID"]
        req = Mock(side_effect=[[], dict(create.spec(), id="unit123")])
        self.assertEqual(create.provision(req), "unit123")
        body = req.call_args.args[2]
        self.assertEqual(body["workers"], {"min": 0, "max": 0, "idleTimeout": 60})
        self.assertTrue(body["env"]["TS_AUTHKEY"].startswith("{{ RUNPOD_SECRET_"))
        with self.assertRaises(ValueError):
            create.provision(Mock(return_value=[{"name": schedule.NAME}]))

    def test_single_gpu_pool(self):
        import gpu_worker
        spec = create.spec()
        self.assertEqual(spec["gpu"]["pools"], ["AMPERE_24"])
        self.assertEqual(spec["gpu"]["count"], 1)
        self.assertEqual(spec["dataCenterIds"], [])
        cuda = Mock()
        cuda.is_available.return_value = True
        cuda.device_count.return_value = 1
        for name in ("NVIDIA GeForce RTX 3090", "NVIDIA L4", "NVIDIA RTX A5000"):
            cuda.get_device_name.return_value = name
            gpu_worker.check_device(cuda)
        for name in ("NVIDIA GeForce RTX 4090", "NVIDIA L40", schedule.EXCLUDED_GPU, "NVIDIA RTX A5000 Laptop GPU"):
            cuda.get_device_name.return_value = name
            with self.assertRaises(RuntimeError):
                gpu_worker.check_device(cuda)
        cuda.get_device_name.return_value = "NVIDIA L4"
        cuda.device_count.return_value = 3
        with self.assertRaises(RuntimeError):
            gpu_worker.check_device(cuda)

    def test_reject_pool_drift(self):
        for delta in ({"pools": ["ADA_24"]}, {"count": 3}, {"excludedTypes": []}):
            state = dict(create.spec(), id="unit123")
            state["gpu"].update(delta)
            req = Mock(return_value=state)
            with self.assertRaisesRegex(ValueError, "Unapproved"):
                schedule.reconcile(OPEN, req)
            self.assertEqual(req.call_count, 1)

    def test_reconcile(self):
        state = dict(create.spec(), id="unit123")
        writes = []

        def request(url, key, data=None, method=None):
            if url.endswith("/health"):
                return {"workers": {"initializing": 0, "ready": 0, "running": 0}}
            if method:
                self.assertEqual(method, "PATCH")
                writes.append(data["workers"]["max"])
                state.update(data)
            return state

        for offset in (0, 60, 300, 360):
            schedule.reconcile(OPEN + dt.timedelta(minutes=offset), request)
        self.assertEqual(writes, [1, 0])
        state["gpu"]["pools"] = ["OTHER"]
        with self.assertRaises(ValueError):
            schedule.reconcile(OPEN, request)
        state["name"] = "other"
        with self.assertRaises(ValueError):
            schedule.reconcile(OPEN, request)
        self.assertEqual(writes, [1, 0])

    @patch("schedule.time.sleep")
    def test_delayed_shutdown(self, sleep):
        state = dict(create.spec(), id="unit123")
        wait = {"workers": {"running": 0, "initializing": 1, "ready": 0}}
        end = {"workers": {"running": 0, "initializing": 0, "ready": 0}}
        req = Mock(side_effect=[state, wait, wait, end])
        schedule.reconcile(OPEN.replace(hour=18), req)
        self.assertEqual(req.call_count, 4)
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(all(len(c.args) == 2 for c in req.call_args_list))

    @patch("schedule.time.sleep")
    def test_failed_shutdown(self, sleep):
        state = dict(create.spec(), id="unit123")
        busy = {"workers": {"running": 1, "initializing": 0, "ready": 0}}
        with self.assertRaisesRegex(RuntimeError, "Waiting"):
            schedule.reconcile(OPEN.replace(hour=18), Mock(side_effect=[state] + [busy]*8))
        self.assertEqual(sleep.call_count, 7)
        for bad in ({}, dict(busy["workers"], running=None)):
            with self.assertRaisesRegex(RuntimeError, "Unknown"):
                schedule.reconcile(OPEN.replace(hour=18), Mock(side_effect=[state, {"workers": bad}]))

    def test_render(self):
        policy, service, gateway, cron = render.render(IMAGE, False)["items"]
        self.assertNotIn("RUNPOD_MANAGEMENT_KEY", json.dumps(gateway))
        self.assertNotIn("TS_GATEWAY_AUTHKEY", json.dumps(cron))
        self.assertEqual(len(policy["spec"]["ingress"][0]["from"]), 2)
        self.assertEqual(service["spec"]["ports"], [{"port": 8080}])
        self.assertEqual(cron["spec"]["timeZone"], "Asia/Seoul")
        for client, (ns, name, container, labels) in render.CLIENTS.items():
            obj = {"metadata": {"name": name, "namespace": ns, "resourceVersion": "1"},
                   "spec": {"template": {"metadata": {"labels": labels}, "spec": {"containers": [
                       {"name": container, "env": [{"name": "store", "value": "private-value"}]}]}}}}
            ops = json.dumps(render.patch(obj, client, True))
            self.assertNotIn("private-value", ops)
            self.assertIn("VIP_CLIENT_TOKEN", ops)
            obj["metadata"]["name"] = "category"
            with self.assertRaises(ValueError):
                render.patch(obj, client, True)


class Routing(unittest.TestCase):
    def setUp(self):
        self.jobs = queue.Queue()
        self.b = broker.Broker({"sentiment": "s", "embedding": "e"}, self.jobs.put, active=lambda: True)
        self.addCleanup(self.b.executor.shutdown)

    def warm(self):
        self.assertIsNone(self.b.attempt(DATA))
        ticket = self.jobs.get(timeout=1)
        self.assertRegex(ticket, "^[0-9a-f]{48}$")
        self.assertIsNone(self.b.attempt(DATA))
        self.assertTrue(self.jobs.empty())
        self.assertEqual(self.b.callback(ticket), (204, None))
        self.assertEqual(self.b.callback(ticket)[0], 410)

    def test_cold_worker_probe_retry(self):
        self.b.clock = Mock(return_value=100)
        self.assertIsNone(self.b.attempt(DATA))
        first = self.jobs.get(timeout=1)
        self.b.clock.return_value = 129
        self.assertIsNone(self.b.attempt(EMBED))
        self.assertTrue(self.jobs.empty())
        self.b.clock.return_value = 130
        self.assertIsNone(self.b.attempt(EMBED))
        second = self.jobs.get(timeout=1)
        self.assertEqual(self.b.callback(first)[0], 410)
        self.assertEqual(self.b.callback(second)[0], 204)

    def test_delayed_readiness_does_not_extend_inference_deadline(self):
        self.b.clock = Mock(return_value=100)
        self.assertIsNone(self.b.attempt(DATA))
        probe = self.jobs.get(timeout=1)
        self.b.clock.return_value = 220
        self.assertEqual(self.b.callback(probe), (204, None))
        self.assertEqual(self.b.callback(probe), (410, None))
        self.assertEqual(self.b.ready_until, 220 + broker.LEASE)
        self.b.clock.return_value = 270
        self.assertIsNone(self.b.attempt(DATA))
        expired = self.jobs.get(timeout=1)
        self.b.clock.return_value = 270 + broker.QUEUE_TTL
        self.assertEqual(self.b.callback(expired), (410, None))

    def test_rejected(self):
        for data in (dict(DATA, kind="category"), dict(DATA, version="other"), dict(EMBED, task="unknown")):
            self.assertIsNone(self.b.attempt(data))
        self.b.active = lambda: False
        self.assertIsNone(self.b.attempt(DATA))
        self.assertTrue(self.jobs.empty())

    def test_private_data(self):
        with patch.dict(os.environ, ENV), patch("broker.http.client.HTTPSConnection") as factory:
            with patch.object(broker, "_local", threading.local()):
                conn = factory.return_value
                conn.getresponse.return_value.status = 200
                conn.getresponse.return_value.read.return_value = b'{"id":"job"}'
                broker.enqueue("a"*48)
                broker.enqueue("b"*48)
                self.assertEqual(factory.call_count, 1)
                self.assertEqual(json.loads(conn.request.call_args.args[2])["input"], {"ticket": "b"*48})
                conn.getresponse.return_value.status = 503
                with self.assertRaises(RuntimeError):
                    broker.enqueue("c"*48)
                self.assertEqual(conn.request.call_count, 3)
                conn.close.assert_called_once()

    def test_callback_reuses_private_session_and_drops_cookies(self):
        import gpu_worker
        import types
        client = Mock(headers={})
        client.get.return_value.status_code = 204
        requests = types.SimpleNamespace(Session=Mock(return_value=client))
        with patch.dict(sys.modules, requests=requests), patch.dict(os.environ, VIP_GATEWAY="test.ts.net",
                VIP_CALLBACK_TOKEN="t"*40), patch.object(gpu_worker, "_connections", threading.local()):
            for word in ("a", "b"):
                self.assertEqual(gpu_worker.dispatch(word*48), {"status": "ready"})
            requests.Session.assert_called_once()
            self.assertEqual(client.cookies.clear.call_count, 2)
            client.get.side_effect = TimeoutError()
            self.assertEqual(gpu_worker.dispatch("c"*48), {"status": "unavailable"})
            client.close.assert_called_once()
            self.assertIsNone(gpu_worker._connections.session)

    def test_two_lanes(self):
        self.warm()
        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(self.b.attempt, DATA)
            f2 = pool.submit(self.b.attempt, EMBED)
            tickets = [self.jobs.get(timeout=1) for _ in range(2)]
            self.assertIsNone(self.b.attempt(DATA))
            for t in tickets:
                code, task = self.b.callback(t)
                self.assertEqual(code, 200)
                self.assertEqual(self.b.callback(t)[0], 409)
                self.assertEqual(self.b.callback(t, {"kind": "other"})[0], 409)
                self.assertEqual(self.b.callback(t, dict(task, result=task["version"]))[0], 204)
            self.assertEqual((f1.result(), f2.result()), ("s", "e"))
            self.assertFalse(self.b.pending)

    def pair(self, first=DATA, second=EMBED):
        self.assertIsNone(self.b.attempt(first))
        probe = self.jobs.get(timeout=1)
        self.assertEqual(self.b.callback(probe, supports_pair=True)[0], 204)
        pool = ThreadPoolExecutor(2)
        self.addCleanup(pool.shutdown)
        left = pool.submit(self.b.attempt, first)
        ticket = self.jobs.get(timeout=1)
        right = pool.submit(self.b.attempt, second)
        for _ in range(200):
            with self.b.lock:
                if len(self.b.pending[ticket]["kinds"]) == 2:
                    break
            time.sleep(.002)
        else:
            self.fail("second request did not join the first")
        self.assertTrue(self.jobs.empty())
        return ticket, left, right

    def test_pair_sentiment_first(self):
        ticket, sentiment, vector = self.pair()
        self.assertIsNone(self.b.attempt(DATA))
        self.assertIsNone(self.b.attempt(EMBED))
        code, task = self.b.callback(ticket, supports_pair=True)
        self.assertEqual(code, 200)
        self.assertEqual(task, {"kind": "ticket_pair", "version": self.b.versions, "texts": DATA["texts"]})
        self.assertEqual(self.b.callback(ticket, supports_pair=True)[0], 409)
        values = {"sentiment": GOOD, "embedding": [[1.] + [0.] * 1023]}
        reply = dict(kind=task["kind"], version=task["version"], result=values)
        for bad in (dict(reply, version={"embedding": "e"}), dict(reply, kind="embedding"),
                    dict(reply, result={"other": GOOD})):
            self.assertEqual(self.b.callback(ticket, bad)[0], 409)
        self.assertEqual(self.b.callback(ticket, reply)[0], 204)
        self.assertEqual(sentiment.result(), GOOD)
        self.assertEqual(vector.result(), values["embedding"])
        self.assertEqual(self.b.callback(ticket, reply)[0], 410)
        self.assertFalse(self.b.pending)
        self.assertFalse(self.b.blocked)
        self.assertTrue(self.jobs.empty())

    def test_pair_embedding_first_partial_failure(self):
        ticket, vector, sentiment = self.pair(EMBED, DATA)
        code, task = self.b.callback(ticket, supports_pair=True)
        self.assertEqual(code, 200)
        answer = dict(kind=task["kind"], version=task["version"],
                      result={"sentiment": GOOD, "embedding": None})
        self.assertEqual(self.b.callback(ticket, answer)[0], 204)
        self.assertEqual(sentiment.result(), GOOD)
        self.assertIsNone(vector.result())
        self.assertEqual(set(self.b.blocked), {"embedding"})

    def test_old_worker_never_receives_pair(self):
        ticket, left, right = self.pair()
        self.assertEqual(self.b.callback(ticket), (409, None))
        self.assertIsNone(left.result())
        self.assertIsNone(right.result())
        self.assertFalse(self.b.pending)

    def test_expired_pair(self):
        with patch("broker.WAIT", .18):
            ticket, left, right = self.pair()
            self.assertIsNone(left.result())
            self.assertIsNone(right.result())
            self.assertEqual(self.b.callback(ticket, supports_pair=True), (410, None))
            self.assertFalse(self.b.pending)

    def test_separate_inputs(self):
        self.warm()
        self.b.pair_supported = True
        for other in (dict(EMBED, texts=["unrelated"]), dict(EMBED, texts=["test-content", "batch"]),
                      dict(EMBED, task="TICKET_QUERY"), dict(EMBED, task="POLICY_DOCUMENT"),
                      dict(EMBED, task="POLICY_QUERY"), EMBED):
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(self.b.attempt, DATA)
                ticket = self.jobs.get(timeout=1)
                if other == EMBED:  # Same input arriving after the worker already fetched it.
                    self.assertEqual(self.b.callback(ticket, supports_pair=True), (200, DATA))
                second = pool.submit(self.b.attempt, other)
                separate = self.jobs.get(timeout=.3)
                if other != EMBED:
                    self.assertEqual(self.b.callback(ticket, supports_pair=True), (200, DATA))
                self.assertEqual(self.b.callback(separate, supports_pair=True), (200, other))
                self.assertEqual(self.b.callback(ticket, dict(DATA, result=GOOD))[0], 204)
                self.assertEqual(self.b.callback(separate, dict(other, result=[[1.]]))[0], 204)
                self.assertEqual(first.result(), GOOD)
                self.assertEqual(second.result(), [[1.]])

    def test_worker_pair_isolated_errors_and_version_check(self):
        import gpu_worker
        models = Mock(sentiment_version="s")
        models.encoder.key = "e"
        barrier = threading.Barrier(2, timeout=1)

        def infer(task):
            barrier.wait()
            if task == DATA:
                raise RuntimeError("isolated")
            return ["ok"] if task == EMBED else None

        models.infer.side_effect = infer
        task = {"kind": "ticket_pair", "version": self.b.versions, "texts": DATA["texts"]}
        self.assertIsNone(gpu_worker.infer_answer(models, dict(task, version={"sentiment": "wrong"})))
        self.assertIsNone(gpu_worker.infer_answer(models, dict(task, texts=["x", "y"])))
        models.infer.assert_not_called()
        self.assertEqual(gpu_worker.infer_answer(models, task), {"sentiment": None, "embedding": ["ok"]})
        self.assertEqual(models.infer.call_count, 2)

    def test_api_failure(self):
        self.warm()
        self.b.submit = Mock(side_effect=OSError())
        start = time.monotonic()
        self.assertIsNone(self.b.attempt(DATA))
        self.assertLess(time.monotonic() - start, .5)
        self.assertIsNone(self.b.attempt(DATA))
        self.assertEqual(self.b.submit.call_count, 1)

    def test_expiry(self):
        self.warm()
        start = time.monotonic()
        self.assertIsNone(self.b.attempt(DATA))
        elapsed = time.monotonic() - start
        print("no callback", round(elapsed, 3))
        self.assertTrue(1.45 < elapsed < 1.8)
        self.assertEqual(self.b.callback(self.jobs.get(timeout=1), dict(DATA, result=GOOD))[0], 410)
        self.assertFalse(self.b.pending)

    def test_validation(self):
        self.assertTrue(gpu_route.valid("sentiment", GOOD, 1))
        self.assertFalse(gpu_route.valid("sentiment", dict(GOOD, score=float("nan")), 1))
        self.assertTrue(gpu_route.valid("embedding", [[1.] + [0.] * 1023], 1))
        for sample in ([[0.] * 1024], [[1.]], [[float("inf")] * 1024]):
            self.assertFalse(gpu_route.valid("embedding", sample, 1))

    @patch.dict(os.environ, VIP_CLIENT_TOKEN="x"*48, VIP_GPU_ENABLED="1")
    def test_wall_clock(self):
        with patch.object(gpu_route, "_post", side_effect=lambda *a: time.sleep(2.3)):
            for kwargs, budget in ((DATA, 1.7), (EMBED, 1.7), (dict(EMBED, task="POLICY_QUERY"), .45)):
                start = time.monotonic()
                self.assertIsNone(gpu_route.attempt(**kwargs))
                elapsed = time.monotonic() - start
                print("stalled broker", kwargs["kind"], round(elapsed, 3))
                self.assertTrue(budget - .05 <= elapsed <= budget + .25)

    @patch.dict(os.environ, VIP_CLIENT_TOKEN="x"*48, VIP_GPU_ENABLED="1")
    def test_loopback_auth_and_dispatch(self):
        import http.client
        from http.server import ThreadingHTTPServer

        original = http.client.HTTPConnection
        client_key, callback_key = os.environ["VIP_CLIENT_TOKEN"], "y"*48

        def listen(key, private):
            server = ThreadingHTTPServer(("127.0.0.1", 0), broker.handler(self.b, key, private))
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
            return server.server_port

        internal = listen(client_key, False)
        external = listen(callback_key, True)

        def callback(ticket, key, answer=None):
            conn = original("127.0.0.1", external, timeout=1)
            try:
                conn.request("GET" if answer is None else "POST", "/" + ticket,
                             None if answer is None else json.dumps(answer),
                             {"Authorization": "Bearer " + key})
                r = conn.getresponse()
                return r.status, r.read()
            finally:
                conn.close()

        with patch("gpu_route.http.client.HTTPConnection",
                   side_effect=lambda *a, **kw: original("127.0.0.1", internal, **kw)):
            self.assertIsNone(gpu_route.attempt(**DATA))
            ticket = self.jobs.get(timeout=1)
            self.assertEqual(callback(ticket, client_key)[0], 403)
            self.assertEqual(callback(ticket, callback_key)[0], 204)
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(gpu_route.attempt, **DATA)
                ticket = self.jobs.get(timeout=1)
                conn = original("127.0.0.1", external, timeout=2)
                self.addCleanup(conn.close)
                headers = {"Authorization": "Bearer " + callback_key}
                conn.request("GET", "/" + ticket, headers=headers)
                sock = conn.sock
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["texts"], DATA["texts"])
                # Exercise the real HTTP socket beyond the former 1 s read timeout.
                time.sleep(1.15)
                answer = {"kind": "sentiment", "version": "s", "result": GOOD}
                conn.request("POST", "/" + ticket, json.dumps(answer), headers)
                self.assertIs(conn.sock, sock)
                response = conn.getresponse()
                self.assertEqual(response.status, 204)
                self.assertEqual(response.read(), b"")
                self.assertEqual(future.result(), GOOD)
                # A completed callback keeps the connection for another job.
                # Replaying an expired job is rejected and closes it.
                self.assertIs(conn.sock, sock)
                conn.request("POST", "/" + ticket, json.dumps(answer), headers)
                self.assertIs(conn.sock, sock)
                rejected = conn.getresponse()
                self.assertEqual(rejected.status, 410)
                rejected.read()
                self.assertIsNone(conn.sock)
