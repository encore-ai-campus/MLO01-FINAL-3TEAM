import json
import unittest
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import worker
from rollout import SentimentRollout


class DualIdentityTests(unittest.TestCase):
    def setUp(self):
        self.ro = SentimentRollout("voc", "test-rollout", "http://preview")
        self.state = {
            "metadata": {"uid": "test-owner"},
            "status": {
                "stableRS": "stable-gateway",
                "currentPodHash": "canary-gateway",
            },
        }
        self.rs = {
            "metadata": {
                "ownerReferences": [{"controller": True, "uid": "test-owner"}]
            },
            "status": {"readyReplicas": 1},
            "spec": {
                "template": {
                    "metadata": {
                        "labels": {"voc.model/version": "v2"},
                        "annotations": {
                            "vip.inference/backend-cluster": "intel",
                            "vip.inference/backend-replica-set": "real-backend",
                        },
                    },
                    "spec": {
                        "containers": [
                            {
                                "name": "gateway",
                                "env": [
                                    {"name": "EXPECTED_MODEL_VERSION", "value": "v2"},
                                    {
                                        "name": "EXPECTED_INTEL_REPLICA_SET",
                                        "value": "real-backend",
                                    },
                                ],
                            }
                        ]
                    },
                }
            },
        }
        self.service = {
            "spec": {"selector": {"rollouts-pod-template-hash": "canary-gateway"}}
        }
        self.headers = {
            "X-Voc-Model-Version": "v2",
            "X-Voc-Replica-Set": "real-backend",
            "X-Voc-Proxy-Replica-Set": "canary-gateway",
            "X-Voc-Backend-Cluster": "intel",
        }

    def api(self, path):
        if "/rollouts/" in path:
            return self.state
        if "/replicasets/" in path:
            return self.rs
        if "/services/" in path:
            return self.service
        raise AssertionError(path)

    def identify(
        self,
        version="v2",
        backend="real-backend",
        gateway="canary-gateway",
        cluster="intel",
    ):
        with patch.object(SentimentRollout, "get", side_effect=self.api):
            return self.ro.identify_intel(version, backend, gateway, cluster)

    def test_valid(self):
        self.assertEqual(self.identify(), "canary")

    def test_stable(self):
        self.service["spec"]["selector"]["rollouts-pod-template-hash"] = (
            "stable-gateway"
        )
        self.assertEqual(self.identify(gateway="stable-gateway"), "stable")

    def test_wrong_backend(self):
        self.assertIsNone(self.identify(backend="wrong-backend"))

    def test_wrong_gateway(self):
        self.assertIsNone(self.identify(gateway="unknown-gateway"))

    def test_wrong_version(self):
        self.assertIsNone(self.identify(version="v3"))

    def test_wrong_cluster(self):
        self.assertIsNone(self.identify(cluster="other"))

    def test_missing_gateway(self):
        self.assertIsNone(self.identify(gateway=""))

    def test_invalid_hash(self):
        self.assertIsNone(self.identify(backend="../bad"))

    def test_wrong_owner(self):
        self.rs["metadata"]["ownerReferences"][0]["uid"] = "other"
        self.assertIsNone(self.identify())

    def test_not_ready(self):
        self.rs["status"]["readyReplicas"] = 0
        self.assertIsNone(self.identify())

    def test_wrong_service(self):
        self.service["spec"]["selector"]["rollouts-pod-template-hash"] = "other"
        self.assertIsNone(self.identify())

    def test_wrong_pin(self):
        self.rs["spec"]["template"]["spec"]["containers"][0]["env"][1]["value"] = (
            "other"
        )
        self.assertIsNone(self.identify())

    def test_abort(self):
        self.state["status"]["abort"] = True
        self.assertIsNone(self.identify())

    def test_missing_dual_identity(self):
        with patch.object(SentimentRollout, "get", side_effect=self.api):
            self.assertIsNone(self.ro.identify("v2", "canary-gateway"))

    def test_legacy(self):
        self.rs["spec"]["template"]["metadata"]["annotations"] = {}
        with patch.object(SentimentRollout, "get", side_effect=self.api):
            self.assertEqual(self.ro.identify("v2", "canary-gateway"), "canary")

    def test_worker_valid_and_persists_actual_backend(self):
        job = {
            "request_id": uuid4(),
            "domain_id": str(uuid4()),
            "analysis_kind": "sentiment",
            "model_text": "synthetic",
            "model_url": self.ro.url,
            "attempt_count": 1,
        }
        r = BytesIO(
            json.dumps(
                {
                    "request_id": str(job["request_id"]),
                    "analysis_kind": "sentiment",
                    "model_version": "v2",
                    "label": "중립",
                }
            ).encode()
        )
        r.headers = self.headers
        with (
            patch.object(SentimentRollout, "get", side_effect=self.api),
            patch.object(worker, "urlopen", return_value=r),
        ):
            self.assertEqual(worker.predict(job, self.ro), "중립")
        self.assertEqual(
            (job["served_route"], job["served_version"], job["served_replica_set"]),
            ("canary", "v2", "real-backend"),
        )

    def test_worker_rejects_wrong_backend(self):
        job = {
            "request_id": uuid4(),
            "domain_id": str(uuid4()),
            "analysis_kind": "sentiment",
            "model_text": "synthetic",
            "model_url": self.ro.url,
            "attempt_count": 1,
        }
        r = BytesIO(
            json.dumps(
                {
                    "request_id": str(job["request_id"]),
                    "analysis_kind": "sentiment",
                    "model_version": "v2",
                    "label": "중립",
                }
            ).encode()
        )
        r.headers = {**self.headers, "X-Voc-Replica-Set": "wrong"}
        with (
            patch.object(SentimentRollout, "get", side_effect=self.api),
            patch.object(worker, "urlopen", return_value=r),
        ):
            with self.assertRaisesRegex(
                worker.PredictionError, "unverified_model_identity"
            ):
                worker.predict(job, self.ro)

    def test_stale_route_cleared(self):
        job = {
            "request_id": uuid4(),
            "served_route": "stable",
            "served_version": "old",
            "served_replica_set": "old",
        }
        worker.record_identity(job, self.ro, {})
        self.assertNotIn("served_route", job)
        self.assertNotIn("served_version", job)


if __name__ == "__main__":
    unittest.main(verbosity=2)
