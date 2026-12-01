import json
import unittest
from unittest.mock import call, patch

import release


class SentimentReleaseTests(unittest.TestCase):
    crds = ["rollouts.argoproj.io", "analysisruns.argoproj.io", "analysistemplates.argoproj.io",
            "ingressroutes.traefik.io", "traefikservices.traefik.io", "middlewares.traefik.io"]

    def test_controller_install_waits_for_every_crd_to_be_established(self):
        items = [{"metadata": {"name": name}, "status": {"conditions": [
            {"type": "Established", "status": "True"},
        ]}} for name in self.crds]
        pending_crd = {"metadata": {"name": self.crds[-2]}, "status": {"conditions": None}}
        responses = ["", json.dumps({"items": [*items[:-2], pending_crd]}), json.dumps({"items": items})]
        with (patch.object(release, "read", side_effect=responses) as read,
              patch.object(release, "run") as run,
              patch.object(release.time, "sleep") as sleep):
            release.install_sentiment_controllers()

        resources = [f"crd/{name}" for name in self.crds]
        lookup = call(*release.KUBE, "get", *resources, "--ignore-not-found", "-o", "json", "--request-timeout=5s")
        self.assertEqual(read.call_args_list, [lookup] * 3)
        self.assertEqual(sleep.call_args_list, [call(2), call(2)])
        self.assertEqual(run.call_args_list[1], call(
            *release.KUBE, "-n", "argo-rollouts", "wait", "--for=create", "--timeout=180s", "deployment/voc-argo-rollouts",
        ))
        self.assertEqual(run.call_args_list[-1], call(
            *release.KUBE, "-n", "voc-traffic", "rollout", "status", "--timeout=180s", f"deployment/{release.TRAFFIC}",
        ))

    def test_controller_install_reports_unready_crd_at_timeout(self):
        items = [{"metadata": {"name": name}, "status": {"conditions": [
            {"type": "Established", "status": "True"},
        ]}} for name in self.crds[:-1]]
        with (patch.object(release, "read", return_value=json.dumps({"items": items})),
              patch.object(release, "run") as run,
              patch.object(release.time, "monotonic", side_effect=[0, 270]),
              self.assertRaisesRegex(RuntimeError, r"Canary CRDs to be Established: middlewares\.traefik\.io$")):
            release.install_sentiment_controllers()

        run.assert_called_once()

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
