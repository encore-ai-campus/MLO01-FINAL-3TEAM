from copy import deepcopy
import json
import subprocess
import unittest
from unittest.mock import patch

import release


class SupersededSyncTests(unittest.TestCase):
    def setUp(self):
        self.old = "b" * 40
        self.source = {"repoURL": release.GIT_URL, "path": release.CHART, "targetRevision": "c" * 40}
        prior = self.source | {"targetRevision": self.old}
        active = {"initiatedBy": {"automated": True}, "sync": {"revision": self.old, "source": prior}}
        resources = [{"group": "apps", "kind": "Deployment", "namespace": release.CLASSIFY,
                      "name": release.APP + "-worker", "status": "Synced", "hookPhase": "Succeeded"},
                     {"group": "argoproj.io", "kind": "Rollout", "namespace": release.CLASSIFY,
                      "name": release.SENTIMENT, "status": "Synced", "hookPhase": "Running"}]
        self.state = {"phase": "Running", "operation": deepcopy(active),
                      "syncResult": {"source": prior, "revision": self.old, "resources": resources}}
        self.app = {"metadata": {"resourceVersion": "12"}, "operation": active,
                    "spec": {"source": self.source, "syncPolicy": {"automated": {}}},
                    "status": {"health": {"status": "Suspended"}, "resources": deepcopy(resources),
                               "sync": {"status": "OutOfSync", "revision": self.source["targetRevision"],
                                        "comparedTo": {"source": self.source}},
                               "operationState": self.state}}
        self.pause = ("existing-rollout", 3)

    def test_waiter_terminates_old_sync_and_still_waits_for_new_worker(self):
        with (patch.object(release, "kube", return_value=self.app),
              patch.object(release, "classification_applied", side_effect=[False, True]) as gate,
              patch.object(release, "observed_pause", return_value=self.pause),
              patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as ancestor,
              patch.object(release, "run") as write, patch.object(release.time, "sleep") as sleep):
            release.wait_app(self.source, [], "new-worker", self.pause)
        ancestor.assert_called_once_with(["git", "merge-base", "--is-ancestor", self.old,
                                         self.source["targetRevision"]], cwd=release.ROOT)
        self.assertEqual(gate.call_count, 2)
        sleep.assert_called_once()
        write.assert_called_once()
        self.assertIn(release.APP, write.call_args.args)
        self.assertEqual(json.loads(write.call_args.kwargs["data"]), [
            {"op": "test", "path": "/metadata/resourceVersion", "value": "12"},
            {"op": "test", "path": "/operation/sync/revision", "value": self.old},
            {"op": "replace", "path": "/status/operationState/phase", "value": "Terminating"},
        ])

    def test_does_not_interrupt_manual_current_partial_or_uncertain_operations(self):
        changes = [
            (self.app["operation"], {"initiatedBy": {"username": "operator"}}),
            (self.app["spec"]["syncPolicy"], {"automated": {"enabled": False}}),
            (self.app["operation"]["sync"], {"revision": self.source["targetRevision"]}),
            (self.state, {"phase": "Terminating"}),
            (self.state["syncResult"], {"revision": "d" * 40}),
            (self.app["status"]["sync"], {"comparedTo": {}}),
            (self.app["status"], {"conditions": [{"type": "ComparisonError"}]}),
            (self.app["status"]["resources"][1], {"status": "OutOfSync"}),
            (self.app["status"]["resources"][1], {"requiresPruning": True}),
            (self.state["syncResult"]["resources"][0], {"hookPhase": "Running"}),
            (self.state["syncResult"]["resources"][0], {"hookType": "PostSync"}),
            (self.state["syncResult"]["resources"][1], {"name": "another-rollout"}),
        ]
        with (patch.object(release, "observed_pause", return_value=self.pause),
              patch.object(release, "run") as write):
            for obj, change in changes:
                with self.subTest(change=change), patch.dict(obj, change):
                    release.recover_stale_sync(self.app, self.source, self.pause)
            for field in ["resources", "manifests", "dryRun"]:
                with (patch.dict(self.app["operation"]["sync"], {field: True}),
                      patch.dict(self.state["operation"]["sync"], {field: True})):
                    release.recover_stale_sync(self.app, self.source, self.pause)
            release.recover_stale_sync(self.app, self.source, None)
            release.recover_stale_sync(self.app, self.source, ("another-rollout", 4))
            with patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
                release.recover_stale_sync(self.app, self.source, self.pause)
            write.assert_not_called()

    def test_conflict_requires_fresh_snapshot_and_write_errors_surface(self):
        error = subprocess.CalledProcessError(1, "kubectl")
        with (patch.object(release, "observed_pause", return_value=self.pause),
              patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
              patch.object(release, "run", side_effect=error) as write,
              patch.object(release, "kube", return_value={"metadata": {"resourceVersion": "13"}}) as fresh):
            release.recover_stale_sync(self.app, self.source, self.pause)
            write.assert_called_once()
            fresh.return_value = self.app
            with self.assertRaises(subprocess.CalledProcessError):
                release.recover_stale_sync(self.app, self.source, self.pause)
