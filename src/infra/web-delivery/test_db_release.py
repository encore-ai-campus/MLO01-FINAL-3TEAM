import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import yaml

from db_network import render
from verify_upgrade import Blocked, previous_versions

HERE = Path(__file__).resolve().parent


class PermissionsTests(unittest.TestCase):
    def test_hook_finalization_is_namespaced(self):
        docs = list(yaml.safe_load_all((HERE / "db-release.yaml").read_text()))
        by_kind = {doc["kind"]: doc for doc in docs}
        self.assertEqual(len(by_kind), len(docs))
        for kind, name, verbs in [
            ("Role", "vip-db-hooks", ["create", "get", "list", "watch", "patch", "delete", "update"]),
            ("ClusterRole", "vip-schema-job-observe", ["list", "watch"]),
        ]:
            role, binding = by_kind[kind], by_kind[kind + "Binding"]
            for item in (role, binding):
                self.assertEqual(item["metadata"].get("namespace"),
                                 "vip-db-release" if kind == "Role" else None)
            self.assertEqual(role["metadata"]["name"], name)
            self.assertEqual(role["rules"], [{"apiGroups": ["batch"], "resources": ["jobs"], "verbs": verbs}])
            self.assertEqual(binding["roleRef"]["name"], name)
            self.assertEqual(binding["roleRef"]["kind"], kind)
            self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "namespace": "argocd",
                                                     "name": "argocd-application-controller"}])
        self.assertEqual(by_kind["NetworkPolicy"]["spec"],
                         {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})

    def test_web_destinations_and_observation(self):
        project, app = yaml.safe_load_all((HERE / "application.yaml").read_text())
        self.assertEqual(app["spec"]["destination"]["namespace"], "voc-live")
        self.assertIs(app["spec"]["syncPolicy"]["retry"]["refresh"], True)
        self.assertEqual([item["namespace"] for item in project["spec"]["destinations"]],
                         ["voc-live", "vip-db-release"])
        self.assertEqual(project["spec"]["namespaceResourceWhitelist"],
                         [{"group": "apps", "kind": "Deployment"}, {"group": "batch", "kind": "Job"}])
        self.assertEqual(project["spec"]["clusterResourceWhitelist"], [])
        self.assertIn(r"apiGroups: [batch]\n  kinds: [Job]", (HERE / "core.rb").read_text())

    def test_database_peers_are_isolated(self):
        platform, feature, ingress = render("10.1.0.1", "10.1.0.2")["items"]
        pg = [{"port": 5432, "protocol": "TCP"}]
        for policy, scope, namespace in [(platform, "platform", "database"),
                                         (feature, "feature_store", "voc-feature-store-prod")]:
            self.assertEqual(policy["metadata"]["namespace"], "vip-db-release")
            self.assertEqual(policy["spec"]["podSelector"]["matchLabels"],
                             {"app": "vip-schema", "db-scope": scope})
            dns, database = policy["spec"]["egress"]
            self.assertEqual(dns["to"][1]["ipBlock"]["cidr"], "10.1.0.1/32")
            self.assertEqual({(p["protocol"], p["port"]) for p in dns["ports"]}, {("UDP", 53), ("TCP", 53)})
            self.assertEqual(database["ports"], pg)
            peer = database["to"][0]
            self.assertEqual(peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"], namespace)
            self.assertTrue(peer["podSelector"]["matchLabels"])
        self.assertEqual(platform["spec"]["egress"][1]["to"][1]["ipBlock"]["cidr"], "10.1.0.2/32")
        self.assertEqual(len(feature["spec"]["egress"][1]["to"]), 1)
        rule, = ingress["spec"]["ingress"]
        self.assertEqual(rule["ports"], pg)
        self.assertEqual(rule["from"][0]["podSelector"], feature["spec"]["podSelector"])
        for bad in ("0.0.0.0/0", "8.8.8.8", "10.1.0.1", "127.0.0.1"):
            with self.assertRaises(ValueError):
                render("10.1.0.1", bad)


class HistoryTests(unittest.TestCase):
    def test_new_relation_requires_service_policy(self):
        with TemporaryDirectory() as path:
            old, new = [Path(path, name) for name in ("base", "head")]
            step = [{"op": "add_nullable", "table": "public.ticket", "name": "probe", "type": "text"}]
            for root in (old, new):
                (root / "migrations").mkdir(parents=True)
                (root / "migrations/V0001__start.json").write_text(json.dumps(step))
            (old / "platform.json").write_text('{"relation": {"public.old": "old"}}')
            (new / "migrations/V0002__next.json").write_text(json.dumps(step))
            (new / "platform.json").write_text('{"column": {"public.old.probe": "added"}}')
            previous_versions(old, new)
            (new / "platform.json").write_text('{"column": {"public.new.probe": "added"}}')
            with self.assertRaisesRegex(Blocked, "Missing service policy for new table public.new"):
                previous_versions(old, new)

    def test_requires_new_version_and_preserves_history(self):
        with TemporaryDirectory() as path:
            old, new = [Path(path, name) for name in ("base", "head")]
            step = [{"op": "add_nullable", "table": "public.ticket", "name": "probe", "type": "text"}]
            for root in (old, new):
                (root / "migrations").mkdir(parents=True)
                (root / "migrations/V0001__start.json").write_text(json.dumps(step))
                (root / "platform.json").write_text("{}")
            previous_versions(old, new)
            (new / "platform.json").write_text('{"column": {"public.ticket.probe": "changed"}}')
            with self.assertRaisesRegex(Blocked, "without a new migration"):
                previous_versions(old, new)
            second = new / "migrations/V0002__next.json"
            second.write_text(json.dumps(step))
            previous_versions(old, new)
            first = new / "migrations/V0001__start.json"
            first.write_text(json.dumps(step, indent=2))
            with self.assertRaisesRegex(Blocked, "Published migrations"):
                previous_versions(old, new)
            first.unlink()
            with self.assertRaises(Blocked):
                previous_versions(old, new)
            second.unlink()
            with self.assertRaisesRegex(Blocked, "missing migration series"):
                previous_versions(old, new)
