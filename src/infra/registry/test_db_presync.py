import json
import unittest

import db_presync as hooks
import promote_runtime
from runtime_delivery import bootstrap, FAMILIES

DIGEST = "sha256:" + "1" * 64


class HookTests(unittest.TestCase):
    def test_hook_is_pinned_and_isolated(self):
        job = hooks.attach({}, "web", DIGEST)["items"][-1]
        self.assertEqual(job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "PreSync")
        self.assertEqual(job["metadata"]["namespace"], "vip-db-release")
        pod = job["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["containers"][0]["image"], hooks.IMAGE + "@" + DIGEST)
        self.assertEqual(pod["containers"][0]["command"][-2:], ["apply", "platform"])
        self.assertNotIn("env", pod["containers"][0])
        check, = pod["initContainers"]
        self.assertEqual(check["name"], "preflight")
        self.assertEqual(check["image"], pod["containers"][0]["image"])
        self.assertEqual(check["command"], ["python", "-m", "config.db_release.runner", "preflight", "platform"])
        self.assertEqual(check["env"], [{"name": "PGOPTIONS", "value": "-c default_transaction_read_only=on"}])
        self.assertEqual(check["securityContext"], pod["containers"][0]["securityContext"])
        self.assertTrue(check["volumeMounts"][0]["readOnly"])
        self.assertEqual(job["spec"]["backoffLimit"], 1)
        self.assertEqual(pod["restartPolicy"], "Never")
        with self.assertRaises(ValueError):
            hooks.attach({}, "web", "latest")

    def test_independent_gitops_consumers(self):
        files = promote_runtime.tree({key: {"digest": DIGEST} for key in FAMILIES}, DIGEST, presync=True)
        chosen = set()
        for file in files:
            key = file["path"].split("/")[1]
            doc = json.loads(file["content"])
            if hooks.active(doc):
                chosen.add(key)
                deployment, job = doc["items"]
                self.assertEqual(deployment["kind"], "Deployment")
                self.assertNotIn("initContainers", job["spec"]["template"]["spec"])
                mode = job["spec"]["template"]["spec"]["containers"][0]["command"][-2:]
                self.assertEqual(mode, ["check", "feature_store"] if key == "feature-store"
                                 else ["wait", "platform"])
                project = bootstrap(key)["items"][2]
                updated = hooks.project_overlay(project)
                self.assertEqual(hooks.project_overlay(updated), updated)
                self.assertEqual(updated, project)
                self.assertEqual(project["spec"]["namespaceResourceWhitelist"],
                                 [{"group": "apps", "kind": "Deployment"}, {"group": "batch", "kind": "Job"}])
                self.assertEqual(project["spec"]["destinations"][1],
                                 {"namespace": hooks.NAMESPACE, "server": "https://kubernetes.default.svc"})
            elif key in promote_runtime.SERVICES:
                spec = bootstrap(key)["items"][2]["spec"]
                self.assertEqual(len(spec["destinations"]), 1)
                self.assertEqual(spec["namespaceResourceWhitelist"], [{"group": "apps", "kind": "Deployment"}])
        self.assertEqual(chosen, (hooks.PLATFORM - {"web"}) | {"feature-store"})
        with self.assertRaises(ValueError):
            hooks.project_overlay(bootstrap("grafana")["items"][2])

    def test_unknown_rollout_mode_stops(self):
        with self.assertRaises(ValueError):
            hooks.mode({"VIP_DB_PRESYNC": "yes"})
