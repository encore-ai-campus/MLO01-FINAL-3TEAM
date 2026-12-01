import unittest
from unittest.mock import patch

import release


class SentimentReleaseTests(unittest.TestCase):
    def test_synced_progressing_rollout_can_finish_release(self):
        worker = {"metadata": {"generation": 2}, "status": {
            "observedGeneration": 2, "replicas": 1, "updatedReplicas": 1, "availableReplicas": 1,
        }}
        app = {"status": {"sync": {"status": "Synced", "revision": "expected"}, "health": {"status": "Progressing"}}}
        with (patch.object(release, "kube", side_effect=[app, worker]),
              patch.object(release, "service_ready", return_value=True) as endpoints,
              patch.object(release.time, "sleep") as sleep):
            release.wait_app("expected", [(release.CLASSIFY, release.SENTIMENT + "-stable")])
        endpoints.assert_called_once_with(release.CLASSIFY, release.SENTIMENT + "-stable")
        sleep.assert_not_called()

    def test_other_revision_does_not_finish_release(self):
        app = {"status": {"sync": {"status": "Synced", "revision": "other"}}}
        with (patch.object(release, "kube", return_value=app),
              patch.object(release.time, "monotonic", side_effect=[0, 1, 361]),
              patch.object(release.time, "sleep"),
              self.assertRaisesRegex(RuntimeError, "did not synchronize expected")):
            release.wait_app("expected", [])

    def test_candidate_requires_an_applied_worker_cutover(self):
        with self.assertRaisesRegex(RuntimeError, "enable worker traffic"):
            release.check_sentiment_transition(
                {"enabled": True}, {"enabled": True, "trafficEnabled": True, "model": "canary"}, "")
