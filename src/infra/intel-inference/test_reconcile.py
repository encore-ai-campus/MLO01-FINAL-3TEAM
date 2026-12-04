import copy
import unittest

from reconcile import PREVIEW, Blocked, Contract, discover, gate_steps, plan


def tpl(lane, version, h):
    return {
        "metadata": {
            "labels": {"voc.model/version": version},
            "annotations": {
                "vip.inference/backend-cluster": "intel",
                "vip.inference/backend-replica-set": h,
                "voc.model/customer-features": str(lane == "canary").lower(),
            },
        },
        "spec": {
            "containers": [
                {
                    "name": "gateway",
                    "env": [
                        {
                            "name": "INTEL_BACKEND_URL",
                            "value": "http://host.docker.internal:"
                            + ("18180" if lane == "stable" else "18181"),
                        },
                        {"name": "EXPECTED_MODEL_VERSION", "value": version},
                        {"name": "EXPECTED_INTEL_REPLICA_SET", "value": h},
                    ],
                }
            ]
        },
    }


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.st = Contract("stable", "fixture-v1", "111aaaa222", False)
        self.ca = Contract(
            "canary", "mlflow-v1", "222bbbb333", True, "models:/fixture-model/1"
        )
        self.ro = {
            "metadata": {
                "name": PREVIEW,
                "namespace": "voc-live-ml",
                "uid": "owner",
                "generation": 2,
                "resourceVersion": "123",
                "labels": {"app.kubernetes.io/managed-by": "vip-intel-migration"},
            },
            "status": {
                "phase": "Paused",
                "observedGeneration": "2",
                "stableRS": "gateway-stable",
                "currentPodHash": "gateway-canary",
            },
            "spec": {
                "template": tpl("canary", self.ca.version, self.ca.replica),
                "strategy": {"canary": {"steps": gate_steps(self.st, self.ca)}},
            },
        }
        self.rs = {
            "metadata": {
                "name": PREVIEW + "-gateway-stable",
                "ownerReferences": [
                    {"kind": "Rollout", "controller": True, "uid": "owner"}
                ],
            },
            "status": {"readyReplicas": 1},
            "spec": {"template": tpl("stable", self.st.version, self.st.replica)},
        }

    def call(self, st=None, ca=None):
        return plan(self.ro, self.rs, st or self.st, ca or self.ca)

    def test_noop(self):
        self.assertIsNone(self.call())

    def test_candidate_change(self):
        new = Contract(
            "canary", "mlflow-v2", "aabbccddee", True, "models:/fixture-model/2"
        )
        before = copy.deepcopy(self.ro)
        patch = self.call(ca=new)
        self.assertEqual(
            [p["path"] for p in patch],
            [
                "/metadata/resourceVersion",
                "/metadata/name",
                "/spec/template",
                "/spec/strategy/canary/steps",
            ],
        )
        self.assertEqual(patch[0]["value"], "123")
        self.assertEqual(
            patch[2]["value"]["metadata"]["labels"]["voc.model/version"], new.version
        )
        self.assertEqual(
            patch[2]["value"]["metadata"]["annotations"]["voc.model/uri"], new.uri
        )
        self.assertEqual(patch[3]["value"], gate_steps(self.st, new))
        self.assertEqual(self.ro, before)

    def test_same_version_new_hash(self):
        self.assertIsNotNone(
            self.call(
                ca=Contract("canary", self.ca.version, "aabbccddee", True, self.ca.uri)
            )
        )

    def test_stable_drift(self):
        with self.assertRaisesRegex(Blocked, "Stable backend drift"):
            self.call(st=Contract("stable", "fixture-v1", "aabbccddee", False))

    def test_production_forbidden(self):
        self.ro["metadata"]["name"] = "voc-live-classification-sentiment"
        with self.assertRaisesRegex(Blocked, "scope"):
            self.call()

    def test_gate_policy_drift(self):
        self.ro["spec"]["strategy"]["canary"]["steps"][2]["analysis"]["args"][0][
            "value"
        ] = "wrong"
        with self.assertRaisesRegex(Blocked, "analysis/pause policy"):
            self.call()

    def test_abort(self):
        self.ro["status"]["abort"] = True
        with self.assertRaisesRegex(Blocked, "aborted"):
            self.call()

    def test_generation(self):
        self.ro["status"]["observedGeneration"] = "1"
        with self.assertRaises(Blocked):
            self.call()

    def test_unready_stable(self):
        self.rs["status"]["readyReplicas"] = 0
        with self.assertRaises(Blocked):
            self.call()

    def test_owner_mismatch(self):
        self.rs["metadata"]["ownerReferences"][0]["uid"] = "wrong"
        with self.assertRaises(Blocked):
            self.call()

    def test_wrong_backend_url(self):
        self.ro["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = (
            "http://other"
        )
        with self.assertRaisesRegex(Blocked, "URL"):
            self.call()

    def test_no_remote_deployment(self):
        with self.assertRaises(Blocked):
            discover([], "stable")

    def test_unconverged(self):
        items = [
            {
                "kind": "Deployment",
                "metadata": {"name": "voc-model-canary", "generation": 2},
                "status": {"observedGeneration": 1},
                "spec": {"template": {}},
            }
        ]
        with self.assertRaisesRegex(Blocked, "unobserved"):
            discover(items, "canary")


if __name__ == "__main__":
    unittest.main(verbosity=2)
