"""Regression tests for the real CD smoke script executed inside the worker."""
from dataclasses import dataclass
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import release


@dataclass(frozen=True)
class ModelRelease:
    version: str | None
    url: str
    uses_customer_features: bool = False


class ClassificationProbeTests(unittest.TestCase):
    def setUp(self):
        self.stable = ModelRelease("sentiment-only", "http://stable")
        self.category = ModelRelease("klue-v1", "http://category")
        self.canary = ModelRelease("ax-v1", "http://canary")
        self.domain = "test-domain"
        self.requests = []
        self.config = SimpleNamespace(stable=self.stable, category=self.category,
                                      canary=self.canary, rollout=None)
        self.worker = SimpleNamespace(Config=SimpleNamespace(load=lambda: self.config),
                                      Release=ModelRelease)

    def execute_probe(self, response_mutator=None):
        def urlopen(request, timeout):
            body = json.loads(request.data)
            self.requests.append((request.full_url, body, timeout))
            url = request.full_url.removesuffix("/v1/predict")
            target = next((r for r in (self.stable, self.category, self.canary)
                           if r.url == url), None)
            if (self.config.category is not None and url == self.stable.url
                    and body["analysis_kind"] == "category"):
                raise HTTPError(url, 422, "Analysis kind is disabled", {}, None)
            version = target.version if target else self.stable.version
            payload = dict(request_id=body["request_id"], analysis_kind=body["analysis_kind"],
                           model_version=version)
            if response_mutator:
                response_mutator(body, payload)
            response = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.read.return_value = json.dumps(payload).encode()
            response.headers = {"X-Voc-Model-Version": version,
                                "X-Voc-Replica-Set": "actual-replica"}
            return response

        # Execute the same generated Python code as the production kubectl exec,
        # with fake worker configuration and transport only.
        with patch.object(release, "run") as run:
            release.verify_classification(self.domain)
            command = run.call_args.args
        self.assertEqual(command[-1], self.domain)
        with (patch.dict(sys.modules, {"worker": self.worker}),
              patch.object(sys, "argv", ["probe", self.domain]),
              patch("urllib.request.urlopen", side_effect=urlopen),
              patch("builtins.print")):
            exec(compile(command[-2], "<classification-probe>", "exec"), {})

    def test_sentiment_only_stable_uses_separate_category(self):
        self.execute_probe()
        self.assertEqual([(url, body["analysis_kind"]) for url, body, _ in self.requests], [
            ("http://stable/v1/predict", "sentiment"),
            ("http://category/v1/predict", "category"),
            ("http://canary/v1/predict", "sentiment"),
        ])

    def test_legacy_multitask_stable_is_fallback_without_category(self):
        self.config.category = None
        self.execute_probe()
        self.assertEqual(self.requests[1][0], "http://stable/v1/predict")

    def test_category_features_and_rollout_identity_preserved(self):
        self.category = ModelRelease("klue-v1", "http://category", True)
        self.config.category = self.category
        self.config.rollout = SimpleNamespace(
            url="http://rollout", first_request_features=Mock(return_value=(None, False)),
            identify=Mock(return_value=True))
        self.execute_probe()
        category = self.requests[1][1]
        self.assertEqual(category["customer_features"],
                         {"unresolved_count": 0, "avg_first_reply_7d_seconds": None})
        self.assertEqual(self.requests[2][0], "http://rollout/v1/predict")
        self.config.rollout.identify.assert_called_once_with("sentiment-only", "actual-replica")
        self.assertTrue(all(timeout == 15 for _, _, timeout in self.requests))

    def test_wrong_category_model_version_still_fails(self):
        def mutate(body, payload):
            if body["analysis_kind"] == "category":
                payload["model_version"] = "unexpected"
        with self.assertRaises(AssertionError):
            self.execute_probe(mutate)

    def test_wrong_request_id_still_fails(self):
        def mutate(body, payload):
            if body["analysis_kind"] == "category":
                payload["request_id"] = "unexpected"
        with self.assertRaises(AssertionError):
            self.execute_probe(mutate)

    def test_rollout_identity_mismatch_still_fails(self):
        self.config.rollout = SimpleNamespace(
            url="http://rollout", first_request_features=Mock(return_value=(None, False)),
            identify=Mock(return_value=False))
        with self.assertRaises(AssertionError):
            self.execute_probe()


if __name__ == "__main__":
    unittest.main()
