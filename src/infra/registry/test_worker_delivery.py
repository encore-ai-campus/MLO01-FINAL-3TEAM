import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from promote_workers import publish
from worker_delivery import BRANCH, ROOT, TARGETS, bootstrap, render


class WorkerDeliveryTests(unittest.TestCase):
    def test_mounts_match_bytes_and_only_expected_fields(self):
        expected = {
            "assign": ("voc-live", "assign", "assign", {"/app/backend/apps/assignment/services.py"}),
            "classification": ("voc-live-ml", "voc-live-classification-worker", "worker",
                               {"/app/worker.py"}),
            "inference": ("voc-live-ml", "voc-live-classification-klue-v1", "klue",
                          {"/app/server.py", "/app/category_gemma.py", "/app/gpu_route.py"}),
        }
        self.assertEqual(set(TARGETS), set(expected))
        for key, (ns, name, container, paths) in expected.items():
            obj = render(key)
            self.assertEqual(obj["metadata"], {"namespace": ns, "name": name})
            self.assertEqual(set(obj["spec"]), {"template"})
            template = obj["spec"]["template"]
            self.assertEqual(set(template["spec"]), {"containers", "volumes"})
            volume, = template["spec"]["volumes"]
            actual, = template["spec"]["containers"]
            self.assertEqual(set(actual), {"name", "volumeMounts"})
            self.assertEqual(actual["name"], container)
            self.assertEqual({m["mountPath"] for m in actual["volumeMounts"]}, paths)
            annotations = template["metadata"]["annotations"]
            items = {item["path"]: item["fieldRef"]["fieldPath"]
                     for item in volume["downwardAPI"]["items"]}
            for mount in actual["volumeMounts"]:
                self.assertTrue(mount["readOnly"])
                self.assertEqual(mount["name"], volume["name"])
                path = mount["subPath"]
                field = items[path].split("'")[1]
                raw = (ROOT / TARGETS[key][3] / path).read_bytes()
                self.assertEqual(annotations[field].encode(), raw)
                self.assertEqual(annotations[field.removesuffix("source") + "sha256"],
                                 hashlib.sha256(raw).hexdigest())

    def test_scope(self):
        for key, (ns, name, *_) in TARGETS.items():
            role, binding, project, app = bootstrap(key)["items"]
            self.assertEqual(role["rules"], [{"apiGroups": ["apps"], "resources": ["deployments"],
                                              "resourceNames": [name], "verbs": ["get", "patch"]}])
            self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
            self.assertEqual(project["spec"]["destinations"], [app["spec"]["destination"]])
            self.assertEqual(app["spec"]["destination"]["namespace"], ns)
            self.assertEqual(app["spec"]["source"]["path"], "workers/" + key)
            self.assertFalse(app["spec"]["syncPolicy"]["automated"]["prune"])

    def test_invalid_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / TARGETS["assign"][3] / "services.py"
            path.parent.mkdir(parents=True)
            for text in ("", "x =", "#" * 131073):
                path.write_text(text)
                with self.assertRaises((ValueError, SyntaxError)):
                    render("assign", Path(tmp))
            path.unlink()
            path.symlink_to(Path(__file__).resolve())
            with self.assertRaises(ValueError):
                render("assign", Path(tmp))

    def test_publish_scope_and_non_force(self):
        read = Mock(side_effect=[{"object": {"sha": "base"}}, {"tree": {"sha": "old"}},
                                 {"object": {"sha": "a"*40}}])
        send = Mock(side_effect=[{"sha": "updated"}, {"sha": "commit"}, {}])
        publish("a"*40, read, send)
        tree = send.call_args_list[0].args[2]
        self.assertEqual(tree["base_tree"], "old")
        self.assertEqual({item["path"] for item in tree["tree"]},
                         {f"workers/{key}/deployment.json" for key in TARGETS})
        for item in tree["tree"]:
            self.assertEqual(json.loads(item["content"]), render(item["path"].split("/")[1]))
        self.assertEqual(send.call_args_list[1].args[2]["parents"], ["base"])
        method, path, data = send.call_args.args
        self.assertEqual(method, "PATCH")
        self.assertTrue(path.endswith("/refs/heads/" + BRANCH))
        self.assertEqual(data, {"sha": "commit", "force": False})

    def test_unchanged(self):
        read = Mock(side_effect=[{"object": {"sha": "base"}}, {"tree": {"sha": "same"}}])
        send = Mock(return_value={"sha": "same"})
        publish("a"*40, read, send)
        self.assertEqual(send.call_count, 1)

    def test_stale(self):
        read = Mock(side_effect=[{"object": {"sha": "base"}}, {"tree": {"sha": "old"}},
                                 {"object": {"sha": "b"*40}}])
        send = Mock(side_effect=[{"sha": "updated"}, {"sha": "commit"}])
        with self.assertRaises(ValueError):
            publish("a"*40, read, send)
        self.assertFalse(any(c.args[0] == "PATCH" for c in send.call_args_list))

    @patch("promote_workers.time.sleep")
    def test_concurrent_release_preserved(self, sleep):
        head = {"object": {"sha": "a"*40}}
        other = {"object": {"sha": "concurrent"}}
        read = Mock(side_effect=[{"object": {"sha": "base"}}, {"tree": {"sha": "old"}},
                                 head, other, other, {"tree": {"sha": "other-tree"}}, head])
        send = Mock(side_effect=[{"sha": "t1"}, {"sha": "c1"}, RuntimeError("not fast-forward"),
                                 {"sha": "t2"}, {"sha": "c2"}, {}])
        publish("a"*40, read, send)
        self.assertEqual(send.call_args_list[3].args[2]["base_tree"], "other-tree")
        self.assertEqual(send.call_args_list[4].args[2]["parents"], ["concurrent"])


class VerificationTests(unittest.TestCase):
    def test_every_replica_is_checked(self):
        from verify_workers import verify

        live = render("classification")
        live["metadata"]["generation"] = 3
        live["spec"].update(replicas=2, selector={"matchLabels": {"app": "example"}})
        live["status"] = dict(readyReplicas=2, updatedReplicas=2, availableReplicas=2, observedGeneration=3)
        pods = {"items": [{"metadata": {"name": p}} for p in ["first", "second"]]}
        digest = live["spec"]["template"]["metadata"]["annotations"]["delivery.vip/worker-sha256"]
        good = {"/app/worker.py": digest}
        for last in [good, {}]:
            run = Mock(side_effect=[json.dumps(x) for x in [live, pods, good, last]])
            if last:
                verify("classification", run=run)
            else:
                with self.assertRaisesRegex(RuntimeError, "second"):
                    verify("classification", run=run)
            self.assertEqual(run.call_count, 4)


class TransitionTests(unittest.TestCase):
    def test_guarded_cutover_and_rollback(self):
        from worker_transition import patches

        for key in TARGETS:
            obj = render(key)
            obj["metadata"].update(uid="original", generation=42)
            template = obj["spec"]["template"]
            template["metadata"] = {"annotations": {"other": "preserved"}}
            template["spec"]["volumes"] = [{"name": "original", "configMap": {"name": "previous"}}]
            for entry in template["spec"]["containers"][0]["volumeMounts"]:
                entry["name"] = "original"
            forward, rollback = patches(key, obj)
            self.assertEqual(forward[2], {"op": "test", "path": "/metadata/generation", "value": 42})
            self.assertEqual(rollback[-1], {"op": "remove", "path": "/spec/template/spec/volumes/1"})
            self.assertEqual([op["value"] for op in rollback if op["op"] == "replace"],
                             ["original"] * len(TARGETS[key][-1]))
            template["spec"]["volumes"][0] = {"name": "original", "secret": {"secretName": "no"}}
            with self.assertRaises(ValueError):
                patches(key, obj)
