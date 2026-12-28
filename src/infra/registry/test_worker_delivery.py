import unittest
from unittest.mock import Mock, patch

from promote_workers import BRANCH, RETIRED, commit_tree, retirements
from runtime_delivery import SERVICES, bootstrap
from runtime_cleanup import cleanup_patch, inventory
from runtime_delivery import render

SHA = "a" * 40
HEAD = {"object": {"sha": SHA}}
BASE = {"tree": {"sha": "base"}}
FILES = [{"path": f"runtime/{key}/deployment.json"} for key in SERVICES] + [{"path": "runtime/images.json"}]
OLD = {"tree": [dict(path=p, mode="100644", type="blob", sha=v) for p, v in RETIRED.items()]}


class PublicationTests(unittest.TestCase):
    def test_preserve_web_and_remove_only_old_files(self):
        snapshot = {"tree": OLD["tree"] + [{"path": "web/deployment.json"}]}
        read = Mock(side_effect=[HEAD, BASE, snapshot, HEAD])
        send = Mock(side_effect=[{"sha": "updated"}, {"sha": "commit"}, {}])
        commit_tree(SHA, FILES, read, send)
        entries = send.call_args_list[0].args[2]["tree"]
        self.assertEqual(entries[:len(FILES)], FILES)
        deleted = entries[len(FILES):]
        self.assertEqual({e["path"] for e in deleted}, set(RETIRED))
        self.assertTrue(all(e["sha"] is None for e in deleted))
        send.assert_called_with("PATCH", f"repos/encore-ai-campus/MLO01-FINAL-3TEAM/git/refs/heads/{BRANCH}",
                                {"sha": "commit", "force": False})

    def test_reject_drift_or_partial_tree(self):
        with self.assertRaises(ValueError):
            retirements({"tree": [dict(OLD["tree"][0], sha=SHA)]})
        with self.assertRaises(ValueError):
            retirements(dict(OLD, truncated=True))
        with self.assertRaises(ValueError):
            commit_tree(SHA, FILES[:-1], Mock(), Mock())

    def test_unchanged(self):
        send = Mock(return_value={"sha": "base"})
        commit_tree(SHA, FILES, Mock(side_effect=[HEAD, BASE, {"tree": []}]), send)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[2]["tree"], FILES)

    def test_stale(self):
        send = Mock(side_effect=[{"sha": "updated"}, {"sha": "commit"}])
        with self.assertRaises(ValueError):
            commit_tree(SHA, FILES, Mock(side_effect=[HEAD, BASE, OLD, {"object": {"sha": "b"*40}}]), send)
        self.assertFalse(any(c.args[0] == "PATCH" for c in send.call_args_list))

    @patch("promote_workers.time.sleep")
    def test_concurrent_release_preserved(self, sleep):
        other = {"object": {"sha": "concurrent"}}
        read = Mock(side_effect=[HEAD, BASE, OLD, HEAD, other, other,
                                 {"tree": {"sha": "other-tree"}}, {"tree": []}, HEAD])
        send = Mock(side_effect=[{"sha": "t1"}, {"sha": "c1"}, RuntimeError("not fast-forward"),
                                 {"sha": "t2"}, {"sha": "c2"}, {}])
        commit_tree(SHA, FILES, read, send)
        self.assertEqual(send.call_args_list[3].args[2], {"base_tree": "other-tree", "tree": FILES})
        self.assertEqual(send.call_args_list[4].args[2]["parents"], ["concurrent"])

    def test_notifier_role_is_separate(self):
        role, binding, _, app = bootstrap("discord")["items"]
        self.assertEqual(app["metadata"]["name"], "vip-discord")
        self.assertEqual(role["metadata"]["name"], "vip-collector-discord")
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])


class CleanupTests(unittest.TestCase):
    def test_protect_references_and_receipts(self):
        ns = "voc-live"
        maps = [{"metadata": dict(namespace=ns, name=n, uid="u", resourceVersion="1")}
                for n in ("vip-db-queue", "vip-discord-receipt", "vip-grafana", "unknown")]
        row, = inventory(ns, maps, [])
        self.assertTrue(row["review"])
        for kind in ("Pod", "ReplicaSet", "CronJob", "Rollout"):
            obj = {"kind": kind, "spec": {"replicas": 0, "configMapKeyRef": {"name": "vip-db-queue"}}}
            row, = inventory(ns, maps, [obj])
            self.assertFalse(row["review"])

    def test_only_remove_unused_projections(self):
        from copy import deepcopy
        desired = render("db-worker", {"collector": "sha256:" + "b"*64})
        d = deepcopy(desired)
        d["metadata"].update(uid="x", generation=3)
        d["status"] = dict(observedGeneration=3, replicas=1, updatedReplicas=1, availableReplicas=1, readyReplicas=1)
        d["spec"]["replicas"] = 1
        t = d["spec"]["template"]
        t["metadata"] = {"annotations": {"delivery.vip/queue-source": "old", "other": "keep"}}
        s = t["spec"]
        s["volumes"] = [{"name": "pass"}, {"name": "queue-source", "downwardAPI": {}}]
        ops = cleanup_patch("db-worker", d, desired)
        self.assertEqual([o["op"] for o in ops], ["test", "test", "remove", "remove"])
        self.assertEqual(ops[2]["path"], "/spec/template/spec/volumes/1")
        self.assertTrue(ops[3]["path"].endswith("delivery.vip~1queue-source"))
        s["initContainers"] = [{"volumeMounts": [{"name": "queue-source"}]}]
        with self.assertRaises(ValueError):
            cleanup_patch("db-worker", d, desired)
        d["status"]["readyReplicas"] = 0
        with self.assertRaises(ValueError):
            cleanup_patch("db-worker", d, desired)
