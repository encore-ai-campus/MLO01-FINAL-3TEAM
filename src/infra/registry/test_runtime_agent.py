import json
import tempfile
import unittest
from pathlib import Path

from agent_bootstrap import COMMANDS, generate
from promote_runtime import FAMILIES, tree


class AgentDeploymentTests(unittest.TestCase):
    def test_hooked_snapshot(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as folder:
            for item in tree({k: {"digest": digest} for k in FAMILIES}, digest, presync=True):
                path = Path(folder) / item["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(item["content"])
            self.assertEqual(len(generate(folder)["items"]), 3)

    def test_bootstrap(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as folder:
            for item in tree({k: {"digest": digest} for k in FAMILIES}, digest):
                p = Path(folder) / item["path"]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(item["content"])
            docs = generate(folder)["items"]
            self.assertEqual(len(docs), 3)
            for doc in docs:
                key = doc["metadata"]["name"]
                pod = doc["spec"]["template"]["spec"]
                c, = pod["containers"]
                self.assertEqual(c["command"], ["python", "-m", *COMMANDS[key]])
                self.assertTrue(c["image"].endswith("vip-runtime-agent@" + digest))
                env = {e["name"]: e for e in c["env"]}
                self.assertEqual(env["DATABASE_URL"]["valueFrom"]["secretKeyRef"],
                                 {"name": key + "-db", "key": "DATABASE_URL"})
                self.assertEqual("discord_token" in json.dumps(doc), key == "agent-delivery")
                self.assertEqual("VOC_AWS_GPU_API_KEY" in env, key == "agent")
                self.assertFalse(pod["automountServiceAccountToken"])
                self.assertIn("readinessProbe", c)
            (Path(folder) / "runtime/agent/deployment.json").write_text("{}")
            with self.assertRaises(ValueError):
                generate(folder)
