from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ml/serving"))
import gpu_route as route
from ticket_gpu import Handler, VERSIONS, supported
from render import render


class TestTicketGPU(unittest.TestCase):
    def test_schedule(self):
        for day, hour, minute, expected in [
            (21, 8, 59, False), (21, 9, 0, True), (25, 17, 59, True), (25, 18, 0, False),
            (26, 9, 0, True), (27, 17, 59, True), (27, 18, 0, False),
        ]:
            when = datetime(2026, 12, day, hour, minute, tzinfo=route.KST)
            self.assertEqual(route.active(when), expected)
            self.assertEqual(route.active(when.astimezone(timezone.utc)), expected)

    def test_versions_and_shapes(self):
        sentiment = dict(kind="sentiment", version="klue-v1", texts=["문의"])
        embedding = dict(kind="embedding", version=VERSIONS["embedding"], texts=["문의"], task="TICKET")
        self.assertTrue(supported(sentiment))
        self.assertTrue(supported(embedding))
        for invalid in (None, {}, dict(sentiment, version="ax-v1"), dict(sentiment, texts=["1", "2"]),
                        dict(embedding, task="unknown"), dict(embedding, texts=["x" * 16001])):
            self.assertFalse(supported(invalid))
        self.assertFalse(route.valid("embedding", [[0] * 1024], 1))
        self.assertFalse(route.valid("sentiment", {"label": "긍정", "score": float("nan")}, 1))

    @patch.dict(os.environ, VIP_CLIENT_TOKEN="x" * 40, VIP_GPU_ENABLED="1")
    def test_local_fallback(self):
        with patch.object(route, "active", return_value=False), patch.object(route, "_post") as post:
            self.assertIsNone(route.attempt("sentiment", "klue-v1", ["문의"]))
            post.assert_not_called()
        with patch.object(route, "active", return_value=True), patch.object(route, "_post", side_effect=TimeoutError):
            self.assertIsNone(route.attempt("sentiment", "klue-v1", ["문의"]))

    def test_no_external_ip(self):
        with patch.dict(os.environ, VIP_TICKET_GPU_IP="203.0.113.8"), self.assertRaises(ValueError):
            route._post({}, "")

    def test_trace_validation_and_batch_limit(self):
        a, b = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", str(uuid4())
        for raw in (None, "private", a.upper(), a + "," + b, a + "\n", a.replace("-", "")):
            self.assertFalse(route.InferenceTrace(raw).ids)
        self.assertEqual(route.InferenceTrace(",".join([a, b, a]), 16).ids, (a, b))
        self.assertFalse(route.InferenceTrace(",".join([a] * 17), 16).ids)
        self.assertFalse(route.InferenceTrace(a + ",private", 16).ids)

    @patch.dict(os.environ, VIP_TICKET_GPU_IP="100.64.0.1", VIP_TICKET_GPU_CA="test",
                VIP_CLIENT_TOKEN="x" * 40, VIP_GPU_ENABLED="1")
    def test_trace_is_sent_to_t4_outside_payload(self):
        event = str(uuid4())
        with patch.object(route, "active", return_value=True), patch.object(route.ssl, "create_default_context"), \
                patch.object(route.http.client, "HTTPSConnection") as connection:
            conn = connection.return_value
            conn.getresponse.return_value.status = 503
            self.assertIsNone(route.attempt("sentiment", "klue-v1", ["private"], trace_ids=(event,)))
            method, path, body, headers = conn.request.call_args.args
            self.assertEqual((method, path, headers["X-VIP-Trace-ID"]), ("POST", "/try", event))
            self.assertNotIn(event.encode(), body)

    def test_t4_logs_only_validated_trace_ids(self):
        event = str(uuid4())
        payload = b'{"kind":"sentiment","version":"klue-v1","texts":["private"]}'
        for value in (event, "private", event + ",invalid"):
            req = MagicMock(path="/try")
            req.rfile = BytesIO(payload)
            req.headers = {"X-VIP-Trace-ID": value, "Authorization": "test-key", "Content-Length": str(len(payload))}
            req.server.auth = b"test-key"
            req.server.models.infer.return_value = {"label": "중립", "score": .99}
            with patch("builtins.print") as log:
                Handler.do_POST(req)
            req.send_response.assert_called_once_with(200)
            self.assertEqual("trace_id=" + event in str(log.call_args_list), event == value)
            for secret in ("private", "test-key", "중립"):
                self.assertNotIn(secret, str(log.call_args_list))

    def test_busy_and_failed_inference_send_fixed_empty_503s(self):
        payload = b'{"kind":"sentiment","version":"klue-v1","texts":["private"]}'
        for acquired, reason in ((False, "slot_busy"), (True, "model_error")):
            req = object.__new__(Handler)
            req.path, req.rfile, req.server = "/try", BytesIO(payload), MagicMock()
            req.headers = {"Authorization": "test-key", "Content-Length": str(len(payload))}
            req.server.auth = b"test-key"
            slot = req.server.slots["sentiment"]
            slot.acquire.return_value = acquired
            req.server.models.infer.side_effect = RuntimeError("private")
            req.send_response, req.send_header, req.end_headers = MagicMock(), MagicMock(), MagicMock()
            req.do_POST()
            req.send_response.assert_called_once_with(503)
            req.send_header.assert_any_call("X-VIP-GPU-Reason", reason)
            req.send_header.assert_any_call("Content-Length", "0")
            req.end_headers.assert_called_once_with()
            self.assertEqual(slot.release.call_count, int(acquired))
            self.assertEqual(req.server.models.infer.call_count, int(acquired))
            self.assertNotIn("private", str(req.send_header.call_args_list))

    def test_klue_overlay(self):
        env = {"MODEL_VERSION": "klue-v1", "MODEL_BACKEND": "category_gemma:load", "VIP_CATEGORY_ENABLED": "1"}
        spec = {"nodeSelector": {"kubernetes.io/hostname": "vip-k3s-02"},
                "containers": [{"name": "klue", "env": [{"name": k, "value": v} for k, v in env.items()]}]}
        spec["volumes"] = [{"name": "category-code", "configMap": {"name": "old"}}]
        spec["containers"][0]["volumeMounts"] = [{"name": "category-code", "mountPath": "/app/category_gemma.py"}]
        obj = {"metadata": {"name": "voc-live-classification-klue-v1", "namespace": "voc-live-ml"},
               "spec": {"template": {"spec": spec}}}
        cm, template = render("klue", obj)
        obj["spec"]["template"] = template
        self.assertEqual((cm, template), render("klue", obj))
        self.assertIn("category_gemma.py", cm["data"])
        self.assertNotIn("category-code", [v["name"] for v in template["spec"]["volumes"]])
        mounts = template["spec"]["containers"][0]["volumeMounts"]
        self.assertEqual([m["name"] for m in mounts if m["mountPath"] == "/app/category_gemma.py"], ["ticket-code"])
        actual = {item["name"]: item for item in template["spec"]["containers"][0]["env"]}
        self.assertEqual(actual["VIP_CATEGORY_ENABLED"]["value"], "1")
        self.assertIn("valueFrom", actual["VIP_CLIENT_TOKEN"])
        self.assertEqual(actual["MODEL_ANALYSIS_KINDS"]["value"], "sentiment,category")
