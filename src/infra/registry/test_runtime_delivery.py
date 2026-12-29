import json
import unittest
from unittest.mock import patch

import promote_runtime as pr
from runtime_delivery import FAMILIES, SERVICES, bootstrap, render
from runtime_transition import transition

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64


class RuntimeTests(unittest.TestCase):
    def test_gateway_and_embedding_surge_and_wait_for_model(self):
        for key, (_, _, _, family) in SERVICES.items():
            spec = render(key, {family: DIGEST})["spec"]
            pod = spec["template"]["spec"]
            c, = pod["containers"]
            if key not in ("ticket-embeddings", "embedding-api"):
                self.assertNotIn("strategy", spec)
                self.assertNotIn("startupProbe", c)
                continue
            self.assertEqual(spec["strategy"], {"type": "RollingUpdate",
                                               "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}})
            self.assertGreaterEqual(spec["minReadySeconds"], 5)
            self.assertNotIn("readinessProbe", c)
            if key == "embedding-api":
                self.assertEqual(c["resources"], {"requests": {"cpu": "2", "memory": "3Gi"}})
                self.assertNotIn("startupProbe", c)
                self.assertNotIn("nodeSelector", pod)
                self.assertNotIn("env", c)
            else:
                self.assertEqual(c["startupProbe"]["httpGet"], {"path": "/healthz", "port": 8080})
            self.assertEqual(c["lifecycle"]["preStop"]["exec"]["command"], ["sleep", "10"])
            self.assertGreater(pod["terminationGracePeriodSeconds"], 10 + 40)

    def test_snapshot(self):
        self.assertEqual(set(FAMILIES), set(pr.INPUTS))
        state = {key: {"digest": DIGEST} for key in FAMILIES}
        files = {entry["path"]: json.loads(entry["content"]) for entry in pr.tree(state, DIGEST)}
        self.assertEqual(len(files), 20)
        for keys in (("agent", "agent-delivery", "agent-watch"), ("discord", "gmail", "db-worker"), ("jobmanager", "taskmanager"),
                     ("assign", "embed", "policy")):
            images = set()
            for key in keys:
                spec = files[f"runtime/{key}/deployment.json"]["spec"]["template"]["spec"]
                c, = spec["containers"]
                self.assertEqual(c["imagePullPolicy"], "IfNotPresent")
                self.assertTrue(c["image"].endswith("@" + DIGEST))
                images.add(c["image"])
            self.assertEqual(len(images), 1)
        with self.assertRaises(KeyError):
            pr.tree({}, DIGEST)
        with self.assertRaises(ValueError):
            pr.tree(state, "latest")

    def test_ownership(self):
        for key in SERVICES:
            role, _, project, app = bootstrap(key)["items"]
            self.assertEqual(app["spec"]["source"]["path"], "runtime/" + key)
            self.assertEqual(app["spec"]["destination"], project["spec"]["destinations"][0])
            self.assertTrue(app["spec"]["syncPolicy"]["automated"]["enabled"])
            for rule in role["rules"]:
                self.assertEqual(rule["verbs"], ["get", "patch"])
                self.assertNotIn("*", rule["resourceNames"])
        for key in ("assign", "classification", "inference", "db-worker"):
            expected = "vip-db-worker" if key == "db-worker" else "vip-worker-" + key
            self.assertEqual(bootstrap(key)["items"][-1]["metadata"]["name"], expected)

    def test_monitor(self):
        from worker_delivery import ROOT
        for key in ("grafana", "prometheus"):
            self.assertEqual(render(key, {key: DIGEST})["kind"], "Deployment")
            self.assertEqual(len(bootstrap(key)["items"][0]["rules"]), 1)
        for path in (ROOT / "monitoring/grafana/dashboards").glob("*.json"):
            json.loads(path.read_text(encoding="utf8"))
        grafana = (ROOT / "monitoring/Dockerfile.grafana").read_text()
        self.assertNotIn("datasources", grafana)

    def test_monitor_contexts_include_all_copy_inputs(self):
        from worker_delivery import ROOT
        for family in ("grafana", "prometheus"):
            dockerfile = ROOT / pr.INPUTS[family][0]
            ignore = dockerfile.name + ".dockerignore"
            self.assertIn("monitoring/" + ignore, pr.INPUTS[family])
            patterns = (dockerfile.parent / ignore).read_text().splitlines()
            inputs = {path for line in dockerfile.read_text().splitlines() if line.startswith("COPY ")
                      for path in line.split()[1:-1] if not path.startswith("--")}
            self.assertEqual(set(patterns), {"**", *("!" + path for path in inputs)})
            for path in inputs:
                self.assertTrue(list(dockerfile.parent.glob(path)), path)

    def test_transition(self):
        obj = render("db-worker", {"collector": DIGEST})
        obj["metadata"].update(uid="id", generation=2)
        c = obj["spec"]["template"]["spec"]["containers"][0]
        c["volumeMounts"] = [{"name": "pass", "mountPath": "/run/secrets"},
                             {"name": "queue-source", "mountPath": "/app/src/collector/postgres_queue.py"}]
        desired = render("db-worker", {"collector": DIGEST})
        ops = transition("db-worker", obj, desired)
        self.assertEqual([o["op"] for o in ops[:2]], ["test", "test"])
        self.assertEqual([o["path"] for o in ops if o["op"] == "remove"],
                         ["/spec/template/spec/containers/0/volumeMounts/1"])
        c["volumeMounts"][1]["name"] = "unknown"
        with self.assertRaises(ValueError):
            transition("db-worker", obj, desired)

    def test_reuse_verified_digest(self):
        old = dict(source="source", revision=SHA, digest=DIGEST)
        with patch.object(pr, "fingerprint", return_value="source"), patch.object(pr, "private"), \
                patch.object(pr.gh, "check_child", return_value=DIGEST) as verify, patch.object(pr, "build") as build:
            self.assertEqual(pr.release("collector", "c"*40, old), old)
            build.assert_not_called()
            verify.return_value = "wrong"
            with self.assertRaises(ValueError):
                pr.release("collector", SHA, old)

    def test_same_web_commit(self):
        from promote_web import render as web
        doc = json.loads(web(SHA, "sha256:" + "c"*64, DIGEST, "1", "2", "3"))
        with patch.object(pr, "read_file", return_value=doc), patch.object(pr.time, "sleep"):
            self.assertEqual(pr.web_digest(SHA), DIGEST)
            with self.assertRaises(TimeoutError):
                pr.web_digest("d"*40)
