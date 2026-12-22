from contextlib import ExitStack
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import release


class PausedClassifierSyncTests(unittest.TestCase):
    def setUp(self):
        self.source = {"targetRevision": "a" * 40, "helm": {"valuesObject": {"worker": {}}}}
        self.image = "voc-classification-worker:develop-aaaaaaaaaaaa"
        self.services = [(release.CLASSIFY, release.APP + "-stable-model"), ("voc-traffic", release.TRAFFIC),
                         (release.CLASSIFY, release.SENTIMENT + "-stable")]
        ml, worker, legacy = release.CLASSIFY, release.APP + "-worker", release.APP + "-old"
        rollout = dict(group="argoproj.io", kind="Rollout", namespace=ml, name=release.SENTIMENT, status="Synced")
        applied_worker = dict(group="apps", kind="Deployment", namespace=ml, name=worker, status="Synced")
        self.tasks = [dict(rollout, hookPhase="Running"), dict(applied_worker, hookPhase="Succeeded")]
        self.resources = [rollout, applied_worker]
        self.old_models = []
        for group, kind in [("", "Service"), ("apps", "Deployment")]:
            self.resources.append(dict(group=group, kind=kind, namespace=ml, name=legacy,
                                       status="OutOfSync", requiresPruning=True))
            self.old_models.append({"kind": kind, "metadata": {"name": legacy, "labels": {"voc.model/version": "old"},
                                    "annotations": {"argocd.argoproj.io/sync-options": "PruneLast=true"}}})
        result = {"revision": self.source["targetRevision"], "source": deepcopy(self.source), "resources": self.tasks}
        self.status = {"sync": {"status": "OutOfSync", "revision": self.source["targetRevision"],
                                "comparedTo": {"source": deepcopy(self.source)}},
                       "health": {"status": "Suspended"}, "resources": self.resources,
                       "operationState": {"phase": "Running", "syncResult": result}}
        self.app = {"spec": {"source": deepcopy(self.source)}, "status": self.status}
        self.pause = ("existing-rollout", 3)
        self.rollout = {"metadata": {"generation": 3, "uid": "existing-rollout"}, "status": {"observedGeneration": "3", "phase": "Paused"}}
        self.worker = {"metadata": {"generation": 2}, "status": {"observedGeneration": 2, "replicas": 1,
                       "updatedReplicas": 1, "availableReplicas": 1},
                       "spec": {"template": {"spec": {"containers": [{"name": "worker", "image": self.image}]}}}}
        self.routes = [{"name": release.SENTIMENT + "-stable", "weight": 90},
                       {"name": release.SENTIMENT + "-canary", "weight": 10}]
        self.unready = set()
        mock = patch.object(release, "kube", side_effect=self.get)
        self.api = mock.start()
        self.addCleanup(mock.stop)

    def get(self, namespace, kind, *args):
        if kind == "endpointslices":
            name = args[1].removeprefix("kubernetes.io/service-name=")
            return {"items": [{"endpoints": [{"conditions": {"ready": name not in self.unready}}]}]}
        if kind == "deployments,services":
            self.assertEqual(args, ("-l", f"app.kubernetes.io/instance={release.APP},app.kubernetes.io/component=model"))
            return {"items": self.old_models}
        return {"application": self.app, "rollout": self.rollout, "deployment": self.worker,
                "traefikservice": {"spec": {"weighted": {"services": self.routes}}}}[kind]

    def accepted(self):
        return release.classification_applied(self.app, self.source, self.services, self.image, self.pause)

    def test_applied_worker_releases_web_while_argo_keeps_old_objects_for_pruning(self):
        before = deepcopy((self.app, self.routes, self.old_models))
        with patch.object(release.time, "sleep", side_effect=AssertionError("release kept waiting")):
            release.wait_app(self.source, self.services, self.image, self.pause)
        self.assertEqual(before, (self.app, self.routes, self.old_models))
        for name in [release.SENTIMENT + "-canary", release.SENTIMENT + "-stable", release.APP + "-stable-model"]:
            self.api.assert_any_call(release.CLASSIFY, "endpointslices", "-l", "kubernetes.io/service-name=" + name)

    def test_retry_completes_once_active_canary_has_an_endpoint(self):
        self.unready.add(release.SENTIMENT + "-canary")
        with patch.object(release.time, "sleep", side_effect=lambda _: self.unready.clear()) as sleep:
            release.wait_app(self.source, self.services, self.image, self.pause)
        sleep.assert_called_once_with(4)

    def test_parallel_workers_must_both_be_available(self):
        self.worker["spec"]["replicas"] = 2
        self.assertFalse(self.accepted())
        self.worker["status"].update(replicas=2, updatedReplicas=2, availableReplicas=1)
        self.assertFalse(self.accepted())
        self.worker["status"]["availableReplicas"] = 2
        self.assertTrue(self.accepted())
        self.worker["spec"]["replicas"] = 0
        self.worker["status"].update(replicas=0, updatedReplicas=0, availableReplicas=0)
        self.assertFalse(self.accepted())

    def test_each_active_route_and_current_worker_must_be_ready(self):
        for name in [release.SENTIMENT + "-canary", *(name for _, name in self.services)]:
            with self.subTest(name=name):
                self.unready = {name}
                self.assertFalse(self.accepted())
        self.unready = {release.SENTIMENT + "-canary"}
        self.routes[1]["weight"] = 0
        self.assertTrue(self.accepted())
        self.worker["spec"]["template"]["spec"]["containers"][0]["image"] = "voc-classification-worker:old"
        self.assertFalse(self.accepted())

    def test_drift_is_limited_to_confirmed_obsolete_model_resources(self):
        service = self.resources[2]
        for change in ({"name": release.SENTIMENT + "-canary"}, {"kind": "ConfigMap"},
                       {"group": "other.example"}, {"namespace": "other"}, {"requiresPruning": False}):
            with self.subTest(change=change), patch.dict(service, change):
                self.assertFalse(self.accepted())
        self.old_models[0]["metadata"]["annotations"].clear()
        self.assertFalse(self.accepted())
        self.old_models.clear()
        self.assertFalse(self.accepted())
        del self.resources[2:]
        self.assertFalse(self.accepted())

    def test_stale_or_failed_sync_and_rollout_transitions_keep_gate_closed(self):
        result = self.status["operationState"]["syncResult"]
        invalid = [
            (self.app["spec"], {"source": {**self.source, "helm": {}}}),
            (self.status["sync"], {"revision": "previous"}),
            (self.status["sync"]["comparedTo"], {"source": {**self.source, "helm": {}}}),
            (self.status, {"conditions": [{"type": "ComparisonError"}]}),
            (self.status["operationState"], {"phase": "Failed"}),
            (result, {"revision": "previous"}), (result, {"source": {**self.source, "helm": {}}}),
            (self.tasks[0], {"name": "another-rollout"}), (self.tasks[1], {"hookPhase": "Running"}),
            (self.tasks[1], {"status": "SyncFailed"}), (self.resources[1], {"status": "Unknown"}),
            (self.rollout["metadata"], {"uid": "replacement-rollout"}),
            (self.rollout["status"], {"observedGeneration": "2"}), (self.rollout["status"], {"phase": "Degraded"}),
            (self.worker["status"], {"updatedReplicas": 0}), (self.worker["status"], {"observedGeneration": 1}),
            (self.routes[1], {"name": release.APP + "-old"}),
        ]
        for target, change in invalid:
            with self.subTest(change=change), patch.dict(target, change):
                self.assertFalse(self.accepted())

    def test_newly_paused_or_updated_rollout_cannot_use_old_model_cleanup(self):
        for previous in (None, ("existing-rollout", 2)):
            with self.subTest(previous=previous):
                self.assertFalse(release.classification_applied(self.app, self.source, self.services, self.image, previous))

    def test_worker_update_passes_applied_source_image_and_preexisting_pause_to_gate(self):
        settings = {"enabled": True, "trafficEnabled": True, "prometheusAddress": "http://metrics"}
        values = {"models": {"stable": {"version": "s"}, "canary": {"version": "c"}},
                  "sentimentRollout": settings}
        previous = {"repoURL": release.GIT_URL, "path": release.CHART, "targetRevision": "b" * 40,
                    "helm": {"valueFiles": ["values-klue.json"], "valuesObject": {
                        "models": {"canary": {"modelUri": "models:/candidate/1"}},
                        "modelInit": {"servingImage": {"tag": "serving"}, "image": {"tag": "init"}},
                        "worker": {"companyUUID": "tenant", "image": {"repository": "worker", "tag": "old"}}}}}
        self.app["spec"]["source"] = previous
        sha = self.source["targetRevision"]
        with (patch.object(release.Path, "read_text", return_value=json.dumps(values)),
              patch.object(release, "read", return_value=json.dumps(values)),
              patch.object(release, "build"), patch.object(release, "import_image"), patch.object(release, "migrate"),
              patch.object(release, "app_source", side_effect=lambda new, *, expected: deepcopy(new)) as apply,
              patch.object(release, "wait_app") as wait, ExitStack() as undo):
            release.release_models(previous["targetRevision"], sha, lambda *paths: "src/workers/classification" in paths, undo)
            undo.pop_all()
        applied_source, services, worker_image, previous_pause = wait.call_args.args
        self.assertEqual(apply.call_args.kwargs["expected"], previous)
        self.assertEqual(applied_source, apply.call_args.args[0])
        self.assertEqual(applied_source["targetRevision"], sha)
        self.assertIn(("voc-traffic", release.TRAFFIC), services)
        self.assertEqual((worker_image, previous_pause), (self.image, self.pause))
