from datetime import datetime
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ml/serving"))
import gpu_route as route
from ticket_gpu import VERSIONS, supported
from render import render


class TestTicketGPU(unittest.TestCase):
    def test_schedule(self):
        for day, hour, expected in ((21, 12, False), (21, 13, True), (25, 17, True),
                                    (25, 18, False), (26, 14, False), (27, 15, False)):
            self.assertEqual(route.active(datetime(2026, 12, day, hour, tzinfo=route.KST)), expected)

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

    def test_klue_overlay(self):
        env = {"MODEL_VERSION": "klue-v1", "MODEL_BACKEND": "category_gemma:load", "VIP_CATEGORY_ENABLED": "1"}
        spec = {"nodeSelector": {"kubernetes.io/hostname": "vip-k3s-02"},
                "containers": [{"name": "klue", "env": [{"name": k, "value": v} for k, v in env.items()]}]}
        obj = {"metadata": {"name": "voc-live-classification-klue-v1", "namespace": "voc-live-ml"},
               "spec": {"template": {"spec": spec}}}
        cm, template = render("klue", obj)
        obj["spec"]["template"] = template
        self.assertEqual((cm, template), render("klue", obj))
        actual = {item["name"]: item for item in template["spec"]["containers"][0]["env"]}
        self.assertEqual(actual["VIP_CATEGORY_ENABLED"]["value"], "1")
        self.assertIn("valueFrom", actual["VIP_CLIENT_TOKEN"])
        self.assertEqual(actual["MODEL_ANALYSIS_KINDS"]["value"], "sentiment,category")
