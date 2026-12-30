from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from server import HandoffCalls, create_app
from voc_models.tickets import read_domain_map

DOMAIN_ID = "f7adfece-886c-4e9d-8aa6-427a875bbf69"
REQUEST = {
    "request_id": "62A02C0C-9F13-4610-A99E-7A665AD5B02F",
    "analysis_kind": "category",
    "domain_id": DOMAIN_ID,
    "model_text": "주문한 상품이 사흘째 도착하지 않았어요.",
}


class HandoffCallTests(unittest.TestCase):
    def test_overlap_shares_one_call_and_failure_does_not_poison_next_attempt(self):
        for failed in (False, True):
            calls = HandoffCalls()
            started, joined = Event(), Event()
            observed = []

            class ObservedFuture(Future):
                def result(self, *args, **kwargs):
                    joined.set()
                    return super().result(*args, **kwargs)

            def compute():
                observed.append(1)
                started.set()
                self.assertTrue(joined.wait(3))
                if failed:
                    raise ValueError("test")
                return "ok"

            with patch("server.Future", ObservedFuture), ThreadPoolExecutor(2) as pool:
                first = pool.submit(calls.run, "job", compute)
                self.assertTrue(started.wait(3))
                self.assertEqual(calls.run("other", lambda: "independent"), "independent")
                other = pool.submit(calls.run, "job", compute)
                for item in (first, other):
                    if failed:
                        with self.assertRaises(ValueError):
                            item.result(timeout=4)
                    else:
                        self.assertEqual(item.result(timeout=4), "ok")
            self.assertEqual(observed, [1])
            self.assertEqual(calls.pending, {})
            self.assertEqual(calls.run("job", lambda: "fresh"), "fresh")


class ModelServerTests(unittest.TestCase):
    def wait_ready(self, client):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            if client.get("/readyz").status_code == 200:
                return
            sleep(0.01)
        self.fail("The model did not become ready")

    def test_trace_follows_accepted_result_without_exposing_inputs(self):
        from category_gemma import CategoryRoute, MODEL
        event = "11111111-1111-4111-8111-111111111111"
        def cpu(kind, domain, text):
            return {"label": "배송" if kind == "category" else "부정"}
        router = CategoryRoute(cpu, {DOMAIN_ID: ["배송"]})
        self.addCleanup(router.pool.shutdown)
        answer = {"model": MODEL, "choices": [{"finish_reason": "stop",
                  "message": {"content": json.dumps({"label": "배송"})}}]}
        with (
            patch.dict(os.environ, MODEL_VERSION="klue-v1", VIP_GPU_ENABLED="1", VIP_CATEGORY_ENABLED="1",
                       MODEL_ANALYSIS_KINDS="sentiment,category"),
            patch("server._load_predictor", return_value=router),
            patch("category_gemma.window", return_value=True),
            patch("category_gemma.request", side_effect=[answer, answer, TimeoutError]) as gemma,
            patch("gpu_route.attempt", side_effect=[{"label": "긍정", "score": .99}, None, None]) as gpu,
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            deadline = monotonic() + 3
            while router.ready_day is None and monotonic() < deadline:
                sleep(.01)
            self.assertIsNotNone(router.ready_day)
            self.assertEqual(gemma.call_args_list[0].kwargs, {"warmup": True})
            for kind in ("sentiment", "category"):
                for backend in ("aws_gpu", "intel"):
                    with self.assertLogs("uvicorn.error", level="INFO") as logs:
                        response = client.post("/v1/predict", json={**REQUEST, "analysis_kind": kind},
                                               headers={"X-VIP-Trace-ID": event})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f"trace_id={event} kind={kind} backend={backend}", logs.output[-1])
                    self.assertNotIn(REQUEST["model_text"], str(logs.output))
            self.assertEqual(gpu.call_args.kwargs, {"trace_ids": (event,)})
            metrics = client.get("/metrics").text
            for operation, reason in (("warmup", "success"), ("route", "timeout"), ("route", "success")):
                self.assertIn('voc_category_route_seconds_count{operation="%s",reason="%s"} 1.0'
                              % (operation, reason), metrics)
            self.assertNotIn(event, metrics)
            self.assertEqual(gemma.call_args.args[1], event)
            self.assertNotIn(event, str(gemma.call_args.args[0]))
            with self.assertNoLogs("uvicorn.error", level="INFO"):
                self.assertEqual(client.post("/v1/predict", json={**REQUEST, "analysis_kind": "sentiment"},
                                             headers={"X-VIP-Trace-ID": "private"}).status_code, 200)
            self.assertEqual(gpu.call_args.kwargs, {})

    def test_legacy_category_does_not_report_unverified_cpu(self):
        def legacy(kind, domain, text):
            return {"label": "delivery"}
        with (
            patch.dict(os.environ, MODEL_VERSION="klue-v1", VIP_CATEGORY_ENABLED="1", MODEL_ANALYSIS_KINDS="category"),
            patch("server._load_predictor", return_value=legacy),
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            with self.assertNoLogs("uvicorn.error", level="INFO"):
                reply = client.post("/v1/predict", json=REQUEST, headers={"X-VIP-Trace-ID": DOMAIN_ID})
            self.assertEqual(reply.status_code, 200)

    def test_optional_gpu_only_for_sentiment(self):
        def predictor(kind, domain_id, body):
            return {"label": "부정" if kind == "sentiment" else "delivery"}

        with (
            patch.dict(os.environ, {"MODEL_VERSION": "voc-test-v1", "VIP_GPU_ENABLED": "1",
                                    "MODEL_ANALYSIS_KINDS": "sentiment,category"}),
            patch("server._load_predictor", return_value=predictor),
            patch("gpu_route.attempt", side_effect=[{"label": "긍정", "score": .99}, None]) as gpu,
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            self.assertEqual(client.post("/v1/predict", json=REQUEST).json()["label"], "delivery")
            gpu.assert_not_called()
            for expected in ("긍정", "부정"):
                reply = client.post("/v1/predict", json={**REQUEST, "analysis_kind": "sentiment"})
                self.assertEqual(reply.json()["label"], expected)
                gpu.assert_called_with("sentiment", "voc-test-v1", [REQUEST["model_text"]])

    def test_stable_returns_one_label_and_preserves_request_identity(self):
        def predictor(kind, domain_id, body):
            self.assertEqual(domain_id, DOMAIN_ID)
            self.assertEqual(body, REQUEST["model_text"])
            return {"label": "delivery", "score": 0.94} if kind == "category" else {"label": "부정"}

        with (
            patch.dict(os.environ, {"MODEL_VERSION": "voc-test-v1", "MODEL_ANALYSIS_KINDS": "sentiment,category"}),
            patch("server._load_predictor", return_value=predictor) as load,
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            first = client.post("/v1/predict", json=REQUEST)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json(), {
                "request_id": REQUEST["request_id"],
                "analysis_kind": "category",
                "model_version": "voc-test-v1",
                "label": "delivery",
                "score": 0.94,
            })
            self.assertEqual(client.post("/v1/predict", json=REQUEST).json(), first.json())
            sentiment = client.post("/v1/predict", json={**REQUEST, "analysis_kind": "sentiment"})
            self.assertEqual(sentiment.status_code, 200)
            self.assertEqual(sentiment.json()["label"], "부정")
            self.assertNotIn("score", sentiment.json())
            self.assertIn('analysis_kind="category",outcome="success"', client.get("/metrics").text)
            load.assert_called_once()

    def test_sentiment_can_read_the_feature_body_by_key(self):
        def predictor(_kind, _domain, body):
            self.assertEqual(body, "저장된 피처 본문")
            return {"label": "부정"}

        payload = {key: value for key, value in REQUEST.items() if key != "model_text"}
        payload.update(analysis_kind="sentiment", feature_key=REQUEST["request_id"], feature_release="body-v1")
        with (
            patch.dict(os.environ, {"MODEL_VERSION": "voc-test-v1", "MODEL_ANALYSIS_KINDS": "sentiment",
                                    "FEATURE_STORE_RELEASE_ID": "body-v1"}),
            patch("server._load_predictor", return_value=predictor),
            patch("server.read_body", return_value="저장된 피처 본문") as read,
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            self.assertEqual(client.post("/v1/predict", json=payload).json()["label"], "부정")
            self.assertEqual(client.post("/v1/predict", json={**payload, "feature_release": "other"}).status_code, 422)
            self.assertEqual(client.post("/v1/predict", json={**payload, "model_text": "다른 본문"}).status_code, 422)
            read.assert_called_once_with(REQUEST["request_id"], "body-v1")

    def test_health_loading_and_category_hold(self):
        started, available = Event(), Event()

        def load():
            started.set()
            available.wait(3)
            return lambda *_args: {"label": None}

        with (
            patch.dict(os.environ, {"MODEL_VERSION": "voc-test-v1", "MODEL_ANALYSIS_KINDS": "sentiment,category"}),
            patch("server._load_predictor", side_effect=load),
            TestClient(create_app()) as client,
        ):
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(client.get("/livez").status_code, 200)
                self.assertEqual(client.get("/readyz").status_code, 503)
                self.assertEqual(client.post("/v1/predict", json=REQUEST).status_code, 503)
            finally:
                available.set()
            self.wait_ready(client)
            response = client.post("/v1/predict", json=REQUEST)
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.json()["label"])
            self.assertNotIn("score", response.json())

    def test_canary_only_accepts_sentiment_and_validates_input(self):
        with (
            patch.dict(os.environ, {"MODEL_VERSION": "voc-canary-v2", "MODEL_ANALYSIS_KINDS": "sentiment"}),
            patch("server._load_predictor", return_value=lambda *_args: {"label": "매우 부정"}),
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            self.assertEqual(client.post("/v1/predict", json=REQUEST).status_code, 422)
            self.assertEqual(client.post("/v1/predict", json={**REQUEST, "model_text": ""}).status_code, 422)
            response = client.post("/v1/predict", json={**REQUEST, "analysis_kind": "sentiment"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["model_version"], "voc-canary-v2")

    def test_bad_backend_score_returns_generic_error(self):
        with (
            patch.dict(os.environ, {"MODEL_VERSION": "voc-test-v1", "MODEL_ANALYSIS_KINDS": "category"}),
            patch("server._load_predictor", return_value=lambda *_args: {"label": "delivery", "score": float("nan")}),
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            response = client.post("/v1/predict", json=REQUEST)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json(), {"detail": "Prediction failed"})

    def test_canary_metrics_count_only_marked_sentiment_computations(self):
        def predictor(kind, domain, text):
            if text == "실패":
                raise RuntimeError("backend failure")
            return {"label": "중립" if kind == "sentiment" else "delivery"}

        with (
            patch.dict(os.environ, {"MODEL_VERSION": "klue-v2", "MODEL_REPLICA_SET": "6bb999"}),
            patch("server._load_predictor", return_value=predictor),
            TestClient(create_app()) as client,
        ):
            self.wait_ready(client)
            marker = {"X-Voc-Analysis": "first-sentiment"}
            sentiment = {**REQUEST, "analysis_kind": "sentiment"}
            self.assertEqual(client.post("/v1/predict", json=sentiment).status_code, 200)
            self.assertEqual(client.post("/v1/predict", json=REQUEST, headers=marker).status_code, 200)
            self.assertEqual(client.post("/v1/predict", json=sentiment, headers=marker).status_code, 200)
            failure = client.post("/v1/predict", json={**sentiment, "model_text": "실패"}, headers=marker)
            self.assertEqual(failure.status_code, 500)
            self.assertEqual(failure.headers["X-Voc-Model-Version"], "klue-v2")
            self.assertEqual(failure.headers["X-Voc-Replica-Set"], "6bb999")
            metrics = client.get("/metrics").text
            self.assertIn('voc_model_canary_prediction_seconds_count{model_version="klue-v2",replica_set="6bb999"} 2.0', metrics)
            self.assertIn('voc_model_canary_predictions_total{model_version="klue-v2",outcome="error",replica_set="6bb999"} 1.0', metrics)

    def test_domain_map_requires_an_explicit_code_or_hold_for_each_label(self):
        task_labels = {"commerce": {"delivery_delay": 0, "wrong_delivery": 1}}
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "domains.json"
            path.write_text(json.dumps({
                DOMAIN_ID: {
                    "task": "commerce",
                    "labels": {"delivery_delay": "delivery", "wrong_delivery": None},
                },
            }), encoding="utf-8")
            self.assertEqual(read_domain_map(path, task_labels)[DOMAIN_ID], (
                "commerce", {"delivery_delay": "delivery", "wrong_delivery": None}, 0.0
            ))
            with self.assertRaises(ValueError):
                read_domain_map(path, {"commerce": {"delivery_delay": 0, "other": 1}})


if __name__ == "__main__":
    unittest.main()

