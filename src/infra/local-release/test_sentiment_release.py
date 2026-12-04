import json
from copy import deepcopy
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

import release


class SentimentReleaseTests(unittest.TestCase):
    crds = ["rollouts.argoproj.io", "analysisruns.argoproj.io", "analysistemplates.argoproj.io",
            "ingressroutes.traefik.io", "traefikservices.traefik.io", "middlewares.traefik.io"]

    def test_can_s09_scheduled_release_preserves_model_and_policy_overrides(self):
        policy = {"httpP95Ratio": 1.25, "modelP95Ratio": 2.75, "requestId": "b" * 32}
        model = {"modelUri": "models:/voc-trained/2", "customerFeatures": True, "deploymentRequest": "a" * 32}
        before = {"models": {"stable": {"version": "s", "customerFeatures": True},
                             "canary": {"version": "c", "customerFeatures": True}},
                  "sentimentRollout": {"model": "canary"}}
        after = {"models": {"stable": {"version": "s", "customerFeatures": False},
                            "canary": {"version": "c", "customerFeatures": False}},
                 "sentimentRollout": {"model": "stable", "policy": {"httpP95Ratio": 3}}}
        source = {"repoURL": release.GIT_URL, "helm": {"valuesObject": {
            "models": {"canary": model, "stable": model},
            "modelInit": {"servingImage": {"tag": "old"}, "image": {"tag": "old"}},
            "sentimentRollout": {"model": "canary", "policy": policy},
        }}}
        with (patch.object(release, "kube", return_value={"spec": {"source": source}}),
              patch.object(release.Path, "read_text", return_value=json.dumps(after)),
              patch.object(release, "read", return_value=json.dumps(before)),
              patch.object(release, "app_source") as update,
              patch.object(release, "wait_app"), ExitStack() as undo):
            release.release_models("prior", "next", lambda *_: False, undo)
            undo.pop_all()
        updated = update.call_args.args[0]["helm"]["valuesObject"]
        self.assertEqual(updated["models"]["canary"], model)
        self.assertEqual(updated["models"]["stable"], model)
        self.assertEqual(updated["sentimentRollout"]["model"], "canary")
        self.assertEqual(updated["sentimentRollout"]["policy"], policy)
        self.assertEqual(update.call_args.kwargs["expected"], source)

    def test_can_s09_application_patch_is_fenced_by_its_resource_version(self):
        source = {"repoURL": "https://example.test/current"}
        updated = {"repoURL": "https://example.test/next"}
        live = {"metadata": {"resourceVersion": "84"}, "spec": {"source": source}}
        with (patch.object(release, "kube", return_value=live),
              patch.object(release, "read", return_value=json.dumps({"spec": {"source": updated}})) as call_api):
            with self.assertRaisesRegex(RuntimeError, "source changed"):
                release.app_source(updated, expected={"repoURL": "https://example.test/stale"})
            call_api.assert_not_called()
            self.assertEqual(release.app_source(updated, expected=source), updated)
        args = call_api.call_args.args
        patch_ops = json.loads(args[args.index("-p") + 1])
        self.assertEqual(patch_ops[0], {"op": "test", "path": "/metadata/resourceVersion", "value": "84"})

    def test_can_s09_successful_release_records_settings_without_running_rollback(self):
        application = {"source": {"helm": {"valuesObject": {
            "models": {"canary": {"modelUri": "models:/voc-trained/2"}},
            "sentimentRollout": {"policy": {"minSamples": 35}},
        }}}, "ignoreDifferences": [], "syncPolicy": {}}
        rollback = Mock()

        def release_models(previous, sha, changed, undo):
            undo.callback(rollback)

        with TemporaryDirectory() as directory:
            live = Path(directory)
            (live / "klue").mkdir()
            profile = live / "web.json"
            profile.write_text('{"services":{"web":{"environment":{}},"retraining-scheduler":{}}}')
            (live / "klue/web-current.json").write_text("{}")
            saved = live / "klue/application.json"
            saved.write_text('{"spec":{}}')
            with (patch.multiple(release, LIVE=live, PROFILE=profile, STATE=live),
                  patch.object(release, "read", side_effect=["next", "", "next"]),
                  patch.object(release, "kube", side_effect=[{"items": []}, {"spec": application}]),
                  patch.object(release, "release_models", side_effect=release_models),
                  patch.object(release, "release_training"), patch.object(release, "pipeline"),
                  patch.object(release, "build"), patch.object(release, "compose"), patch.object(release, "verify"),
                  patch.object(release, "configure_training_services"), patch.object(release, "configure_discord_replies"),
                  patch.object(release.lan, "configure_web"), patch.object(release, "run")):
                release.main("prior", "next")
            self.assertEqual(json.loads(saved.read_text())["spec"], application)
        rollback.assert_not_called()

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
        source = {"targetRevision": "expected"}
        app = {"spec": {"source": source}, "status": {"health": {"status": "Progressing"}, "sync": {
            "status": "Synced", "revision": "expected", "comparedTo": {"source": source}}}}
        with (patch.object(release, "kube", side_effect=[app, worker]),
              patch.object(release, "service_ready", return_value=True) as endpoints,
              patch.object(release.time, "sleep") as sleep):
            release.wait_app(source, [(release.CLASSIFY, release.SENTIMENT + "-stable")], None)
        endpoints.assert_called_once_with(release.CLASSIFY, release.SENTIMENT + "-stable")
        sleep.assert_not_called()

    def test_other_revision_does_not_finish_release(self):
        source = {"targetRevision": "expected"}
        app = {"spec": {"source": source}, "status": {"sync": {
            "status": "Synced", "revision": "other", "comparedTo": {"source": source}}}}
        with (patch.object(release, "kube", return_value=app),
              patch.object(release.time, "monotonic", side_effect=[0, 1, 361]),
              patch.object(release.time, "sleep"),
              self.assertRaisesRegex(RuntimeError, "did not synchronize expected")):
            release.wait_app(source, [], None)

    def test_web_release_preserves_paused_canary_and_checks_routes_with_traffic(self):
        before = {"models": {"stable": {"version": "s"}, "canary": {"version": "c"}},
                  "sentimentRollout": {"enabled": True, "trafficEnabled": True, "prometheusAddress": "http://metrics"}}
        pin, target = "1" * 40, "2" * 40
        source = {"repoURL": release.GIT_URL, "targetRevision": pin, "path": release.CHART,
                  "helm": {"valueFiles": ["values-klue.json"], "valuesObject": {
                      "worker": {"schemaMode": "verify-schema", "companyUUID": "tenant"},
                      "sentimentRollout": before["sentimentRollout"], "models": {"stable": {}, "canary": {}}}}}
        resource = {"namespace": release.CLASSIFY, "kind": "Rollout", "name": release.SENTIMENT, "status": "Synced"}
        stale = {"namespace": release.CLASSIFY, "kind": "Service", "name": release.APP + "-old",
                 "status": "OutOfSync", "requiresPruning": True}
        app = {"spec": {"source": source}, "status": {"health": {"status": "Suspended"},
               "sync": {"status": "OutOfSync", "revision": pin, "comparedTo": {"source": source}}, "resources": [resource, stale]}}
        routes = [{"name": release.SENTIMENT + "-stable", "weight": 90},
                  {"name": release.SENTIMENT + "-canary", "weight": 10}]
        weighted = {"spec": {"weighted": {"services": routes}}}
        old_model = {"items": [{"kind": "Service", "metadata": {"name": stale["name"],
                     "labels": {"voc.model/version": "old"}, "annotations": {"argocd.argoproj.io/sync-options": "PruneLast=true"}}}]}
        with (patch.object(release, "kube", side_effect=[app, old_model, weighted, app, old_model, weighted]),
              patch.object(release.Path, "read_text", return_value=json.dumps(before)),
              patch.object(release, "read", return_value=json.dumps(before)),
              patch.object(release.subprocess, "run", return_value=Mock(returncode=0)) as diff,
              patch.object(release, "classification_ready", side_effect=[True, False]) as health,
              patch.object(release, "app_source") as update, ExitStack() as undo):
            release.release_models("web-last", target, lambda *_: False, undo)
            diff.assert_called_once_with(["git", "diff", "--quiet", "--no-ext-diff", pin, target, "--",
                                          *release.CLASSIFICATION_INPUTS], cwd=release.ROOT)
            self.assertIn((release.CLASSIFY, release.SENTIMENT + "-canary"), health.call_args.args[0])
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                release.release_models("web-last", target, lambda *_: False, undo)
            update.assert_not_called()

        desired = {**source, "targetRevision": target}
        for mutation in ("chart", "drift", "worker", "unobserved", "unknown", "error", "no-rollout", "value"):
            case, wanted = deepcopy(app), deepcopy(desired)
            status = case["status"]
            if mutation == "drift":
                status["resources"][1]["requiresPruning"] = False
            elif mutation == "worker":
                status["resources"][1]["name"] = release.APP + "-worker"
            elif mutation == "unobserved":
                status["sync"]["revision"] = "3" * 40
            elif mutation == "unknown":
                status["sync"]["status"] = "Unknown"
            elif mutation == "error":
                status["conditions"] = [{"type": "ComparisonError"}]
            elif mutation == "no-rollout":
                status["resources"] = [stale]
            elif mutation == "value":
                wanted["helm"]["valuesObject"]["worker"]["image"] = {"tag": "new"}
            with self.subTest(mutation=mutation), patch.object(release, "kube", return_value=old_model), patch.object(release.subprocess, "run",
                    return_value=Mock(returncode=int(mutation == "chart"))):
                self.assertFalse(release.unchanged_paused_rollout(case, wanted, target, []))

    def test_candidate_requires_an_applied_worker_cutover(self):
        with self.assertRaisesRegex(RuntimeError, "enable worker traffic"):
            release.check_sentiment_transition(
                {"enabled": True}, {"enabled": True, "trafficEnabled": True, "model": "canary"}, "")
