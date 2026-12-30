import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import mcp_delivery as mcp
import runtime_delivery as runtime


class DeliveryTests(unittest.TestCase):
    def test_build_inside_a_checkout_applies_the_client_patch(self):
        build = Path(__file__).resolve().parents[2] / "mcp_client" / "build.py"
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["git", "init", "-q", folder], check=True)
            context = Path(folder) / ".local" / "mcp"
            subprocess.run([sys.executable, str(build), str(context)], check=True)
            collector = context / "collector"
            self.assertIn("self.lease.check(db)", (collector / "spool.py").read_text(encoding="utf-8"))
            client = (collector / "mcp_client.py").read_text(encoding="utf-8")
            self.assertIn("from .mcp_tls import verification", client)
            self.assertIn("verify=tls_context if tls_context is not None else verification(endpoint)", client)

    def test_prefer_second_k3s_node_without_pinning(self):
        peer = {"podSelector": {"matchLabels": {"app": "postgres"}}}
        for channel in mcp.CHANNELS:
            for active in (False, True):
                with self.subTest(channel=channel, active=active):
                    deployment, _ = mcp.render(channel, mcp.IMAGE+"@sha256:"+"a"*64, peer, active=active)
                    spec = deployment["spec"]
                    self.assertEqual(spec["replicas"], int(active))
                    pod = spec["template"]["spec"]
                    env = pod["containers"][0]["env"]
                    self.assertEqual([v["value"] for v in env if v["name"] == "MCP_GMAIL_SECONDS"],
                                     ["600"] if channel == "gmail" else [])
                    self.assertNotIn("nodeName", pod)
                    self.assertNotIn("nodeSelector", pod)
                    affinity = pod["affinity"]["nodeAffinity"]
                    self.assertNotIn("requiredDuringSchedulingIgnoredDuringExecution", affinity)
                    term, = affinity["preferredDuringSchedulingIgnoredDuringExecution"]
                    self.assertEqual(term["weight"], 100)
                    self.assertEqual(term["preference"]["matchExpressions"], [
                        {"key": "kubernetes.io/hostname", "operator": "In", "values": ["vip-k3s-02"]}
                    ])

    def test_independent_promotion(self):
        digests = {name: "sha256:"+"b"*64 for name in runtime.FAMILIES + ["web"]}
        legacy = {name: runtime.render(name, digests) for name in runtime.SERVICES}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            for name, doc in legacy.items():
                path = root / "runtime" / name / "deployment.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(doc))
            (root / "runtime/images.json").write_text(json.dumps(digests))
            original = {f: f.read_bytes() for f in (root / "runtime").rglob("*.json")}

            def generate(channel, version="v1", active=False, digit="a"):
                args = ["mcp_delivery", channel, "sha256:"+digit*64, version,
                        '{"podSelector":{"matchLabels":{"app":"postgres"}}}', folder]
                with patch("sys.argv", args + (["--activate"] if active else [])):
                    mcp.main()
                return root/"mcp"/("mcp-client-"+channel)/"deployment.json"

            for channel in mcp.CHANNELS:
                file = generate(channel)
                spec = json.loads(file.read_text())["spec"]
                self.assertEqual(spec["replicas"], 0)
                self.assertEqual(spec["strategy"], {"type": "Recreate"})
                container, = spec["template"]["spec"]["containers"]
                self.assertEqual(container["image"], mcp.IMAGE+"@sha256:"+"a"*64)
                self.assertEqual(container["env"][0]["value"], channel)
                for other in set(mcp.CHANNELS)-{channel}:
                    self.assertNotIn("mcp-client-"+other, file.read_text())
            before = {f: f.read_bytes() for f in root.rglob("*.json")}
            selected = generate("gmail", "v2", True, "c")
            pod = json.loads(selected.read_text())["spec"]
            self.assertEqual(pod["replicas"], 1)
            self.assertEqual(pod["template"]["spec"]["containers"][0]["image"], mcp.IMAGE+"@sha256:"+"c"*64)
            self.assertEqual([f for f in before if before[f] != f.read_bytes()], [selected])
            generate("gmail")
            self.assertEqual(before, {f: f.read_bytes() for f in root.rglob("*.json")})
            self.assertEqual(original, {f: f.read_bytes() for f in (root / "runtime").rglob("*.json")})

    def test_denied(self):
        with self.assertRaises(ValueError):
            mcp.render("gmail", mcp.IMAGE+":latest", {"podSelector": {"matchLabels": {"app": "postgres"}}})
        with self.assertRaises(ValueError):
            mcp.render("discord", "collector@sha256:"+"0"*64, {"podSelector":{"matchLabels":{"app":"postgres"}}})
