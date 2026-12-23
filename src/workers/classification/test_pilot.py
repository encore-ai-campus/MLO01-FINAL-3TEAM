import unittest
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import worker
from rollout import SentimentRollout


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.mac = SentimentRollout(
            "voc-live-ml", "voc-live-classification-sentiment", "http://traefik"
        )
        self.intel = SentimentRollout(
            "voc-live-ml",
            "vip-intel-identity-preview",
            "http://traefik/vip-intel-identity-preview",
        )
        self.c = worker.Config(
            uuid4(),
            0,
            worker.Release("v1", "http://stable"),
            worker.Release("ax", "http://ax"),
            rollout=self.mac,
            intel_rollout=self.intel,
            intel_percent=5,
        )

    def test_fixed_klue_rejects_a_mismatched_baseline_or_canary(self):
        settings = dict(DEMO_COMPANY_UUID=str(uuid4()), VIP_FIXED_KLUE="1",
                        STABLE_MODEL_VERSION="klue-v1", STABLE_URL="http://klue",
                        CANARY_MODEL_VERSION="ax-v1", CANARY_URL="http://ax")
        with patch.dict("os.environ", settings, clear=True):
            self.assertTrue(worker.Config.load().fixed_klue)
            for invalid in ({"STABLE_MODEL_VERSION": "ax-v1"}, {"SENTIMENT_CANARY_PERCENT": "1"}):
                with patch.dict("os.environ", invalid), self.assertRaises(ValueError):
                    worker.Config.load()

    def test_bucket_selected(self):
        with patch("worker.bucket", return_value=4):
            self.assertEqual(self.c.sentiment_dispatch_target(uuid4()), self.intel)
        with patch("worker.bucket", return_value=5):
            self.assertEqual(self.c.sentiment_dispatch_target(uuid4()), self.mac)

    def test_zero_percent(self):
        with patch("worker.bucket", return_value=0):
            self.assertEqual(
                replace(self.c, intel_percent=0).sentiment_dispatch_target(uuid4()),
                self.mac,
            )

    def test_first_attempt(self):
        self.assertEqual(
            self.c.managed_target({"model_url": self.intel.url, "attempt_count": 1}),
            self.intel,
        )

    def test_retry_fallback(self):
        self.assertEqual(
            self.c.managed_target({"model_url": self.intel.url, "attempt_count": 2}),
            self.mac,
        )

    def test_disabled_drains_to_mac(self):
        self.assertEqual(
            replace(self.c, intel_percent=0).managed_target(
                {"model_url": self.intel.url, "attempt_count": 1}
            ),
            self.mac,
        )

    def test_old_job_unchanged(self):
        self.assertEqual(
            self.c.managed_target({"model_url": self.mac.url, "attempt_count": 1}),
            self.mac,
        )

    def test_unknown_url_fails_closed(self):
        with self.assertRaisesRegex(worker.PredictionError, "unknown_rollout_endpoint"):
            self.c.managed_target({"model_url": "http://other", "attempt_count": 1})

    def test_existing_default_unchanged(self):
        c = replace(self.c, intel_rollout=None, intel_percent=0)
        self.assertEqual(
            c.managed_target({"model_url": self.mac.url, "attempt_count": 1}), self.mac
        )

    def test_actual_process_uses_fallback(self):
        j = {
            "request_id": uuid4(),
            "route": "traefik",
            "model_url": self.intel.url,
            "attempt_count": 2,
        }
        from unittest.mock import MagicMock

        cn = MagicMock()
        cn.execute.return_value.fetchone.return_value = {"resolved": False}
        with (
            patch.object(worker, "dispatch", return_value=False),
            patch.object(worker, "claim", return_value=(True, j)),
            patch.object(worker, "predict", return_value="중립") as predict,
            patch.object(worker, "finish") as finish,
        ):
            self.assertTrue(worker.process_one(cn, self.c))
            self.assertEqual(predict.call_args.args[1], self.mac)
            self.assertEqual(predict.call_args.args[0]["model_url"], self.mac.url)
            finish.assert_called_once()


if __name__ == "__main__":
    unittest.main()
