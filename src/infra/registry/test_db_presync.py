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

    def test_only_platform_jobs_stop_on_revision_exit(self):
        for key in hooks.PLATFORM | {"feature-store"}:
            spec = hooks.attach({}, key, DIGEST)["items"][-1]["spec"]
            if key == "feature-store":
                self.assertNotIn("podFailurePolicy", spec)
                continue
            self.assertEqual(spec["podFailurePolicy"]["rules"], [
                {"action": "FailJob", "onExitCodes": {"operator": "In", "values": [42]}}])
            self.assertEqual(spec["backoffLimit"], 1)
            self.assertEqual(spec["activeDeadlineSeconds"], 180)

    def test_only_platform_applications_refresh_on_retry(self):
        import retry_refresh
        targets = dict(retry_refresh.targets())
        self.assertEqual(len(targets), len(hooks.PLATFORM))
        self.assertEqual(targets.pop("vip-web"), "web")
        for key in promote_runtime.SERVICES:
            application = bootstrap(key)["items"][-1]
            name = application["metadata"]["name"]
            policy = application["spec"]["syncPolicy"]["retry"]
            if key not in hooks.PLATFORM:
                self.assertNotIn("refresh", policy)
                self.assertNotIn(name, targets)
                continue
            path = targets.pop(name)
            self.assertEqual(policy, {"limit": 2, "refresh": True})
            self.assertEqual(retry_refresh.patch_for(application, name, path), [])
            del policy["refresh"]
            application["metadata"]["resourceVersion"] = "123"
            self.assertEqual(retry_refresh.patch_for(application, name, path), [
                {"op": "test", "path": "/metadata/resourceVersion", "value": "123"},
                {"op": "add", "path": "/spec/syncPolicy/retry/refresh", "value": True}])
            application["spec"]["source"]["targetRevision"] = "develop"
            with self.assertRaises(ValueError):
                retry_refresh.patch_for(application, name, path)
        self.assertEqual(targets, {})
