import unittest
from copy import deepcopy
from unittest.mock import patch

import candidate


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.source = {
            "metadata": {"name": candidate.SOURCE_APP, "generation": 1},
            "spec": {
                "source": {
                    "repoURL": candidate.REPO,
                    "path": "src/infra/helm/voc-classification",
                    "helm": {
                        "valuesObject": {
                            "sentimentRollout": {"model": "canary"},
                            "models": {
                                "canary": {
                                    "deploymentRequest": "a" * 32,
                                    "modelUri": "models:/fixture/2",
                                    "customerFeatures": True,
                                }
                            },
                        }
                    },
                },
                "destination": {
                    "server": "https://kubernetes.default.svc",
                    "namespace": "voc-live-ml",
                },
            },
        }
        self.target = candidate.application(
            "a" * 40,
            {"canary": {"modelUri": "models:/fixture/1", "customerFeatures": False}},
        )
        self.target["metadata"]["resourceVersion"] = "7"

    def test_only_candidate_is_patched_and_update_is_fenced(self):
        sent = candidate.approved_change(self.source, self.target)
        self.assertEqual(
            sent[0], {"op": "test", "path": "/metadata/resourceVersion", "value": "7"}
        )
        self.assertEqual(
            {op["path"] for op in sent[1:]},
            {
                "/spec/source/helm/valuesObject/canary/modelUri",
                "/spec/source/helm/valuesObject/canary/customerFeatures",
            },
        )

    def test_same_contract_is_noop(self):
        self.target["spec"]["source"]["helm"]["valuesObject"]["canary"].update(
            modelUri="models:/fixture/2", customerFeatures=True
        )
        self.assertEqual(candidate.approved_change(self.source, self.target), [])

    def test_foreign_application_or_mutable_model_is_rejected(self):
        for field in ["scope", "model"]:
            source = deepcopy(self.source)
            if field == "scope":
                source["spec"]["source"]["repoURL"] = "https://example.invalid"
            else:
                source["spec"]["source"]["helm"]["valuesObject"]["models"]["canary"][
                    "modelUri"
                ] = "models:/fixture/latest"
            with self.assertRaises(ValueError):
                candidate.approved_change(source, self.target)

    def test_no_change_while_worker_routes_live_traffic(self):
        worker = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "worker",
                                "env": [
                                    {
                                        "name": "VOC_INTEL_SENTIMENT_PERCENT",
                                        "value": "5",
                                    }
                                ],
                            }
                        ]
                    }
                }
            }
        }
        with (
            patch.object(
                candidate,
                "read_resource",
                side_effect=[self.source, self.target, worker],
            ),
            patch.object(candidate.subprocess, "run") as write,
        ):
            self.assertIn("queued", candidate.sync(True))
            write.assert_not_called()

    def test_sync_after_worker_converged(self):
        worker = {
            "metadata": {"generation": 2},
            "status": {
                "observedGeneration": 2,
                "replicas": 1,
                "updatedReplicas": 1,
                "readyReplicas": 1,
            },
            "spec": {
                "replicas": 1,
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "worker",
                                "env": [
                                    {
                                        "name": "VOC_INTEL_SENTIMENT_PERCENT",
                                        "value": "0",
                                    }
                                ],
                            }
                        ]
                    }
                },
            },
        }
        with (
            patch.object(
                candidate,
                "read_resource",
                side_effect=[self.source, self.target, worker, self.source],
            ),
            patch.object(candidate, "worker_drained", return_value=True) as drained,
            patch.object(candidate.subprocess, "run") as write,
        ):
            drained.return_value = False
            self.assertIn("drained", candidate.sync(True))
            write.assert_not_called()
            candidate.read_resource.side_effect = [
                self.source,
                self.target,
                worker,
                self.source,
            ]
            drained.return_value = True
            self.assertIn("Submitted", candidate.sync(True))
            write.assert_called_once()
