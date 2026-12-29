import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from render import render, ROOT


class ConfigTest(unittest.TestCase):
    def test_single_https_target(self):
        text = render("gpu", dict(GPU_IP="100.64.0.1", NAMESPACE="example", TF_VAR_environment="demo"))
        policy = json.loads(text)
        self.assertEqual(policy["spec"]["egress"], [{
            "to": [{"ipBlock": {"cidr": "100.64.0.1/32"}}],
            "ports": [{"port": 443, "protocol": "TCP"}]}])
        self.assertEqual(policy["metadata"]["namespace"], "example")
        self.assertNotIn("__", text)

    def test_reject_untrusted_inputs(self):
        for bad in ({"GPU_IP": "8.8.8.8"}, {"GPU_IP": "100.64.0.1/24"},
                    {"NAMESPACE": 'a"}'}, {"TF_VAR_environment": "b\n"}):
            values = dict(GPU_IP="100.64.0.1", NAMESPACE="example", TF_VAR_environment="demo")
            with self.assertRaises(ValueError):
                render("gpu", {**values, **bad})
        for bad in ("127.0.0.1", "169.254.169.254", "10.0.0.1;\ninclude bad;"):
            with self.assertRaises(ValueError):
                render("proxy", {"UPSTREAM_IP": bad})

    def test_proxy_tls(self):
        text = render("proxy", {"UPSTREAM_IP": "10.222.1.2"})
        for expected in ("proxy_pass https://vip_onprem;", "proxy_ssl_name 10.222.1.2;",
                         "proxy_ssl_verify on;", 'proxy_set_header X-Vip-Origin "";'):
            self.assertIn(expected, text)
        self.assertNotIn("__", text)

    def test_pool(self):
        http = render("proxy-http", {"UPSTREAM_IP": "10.222.1.2"})
        self.assertIn("server 10.222.1.2:443;", http)
        self.assertIn("keepalive 16;", http)
        self.assertIn('default "private, no-store";', http)
        self.assertNotIn("$request_uri", http)
        self.assertNotIn("__", http)

    def test_trust(self):
        policy = (ROOT / "bootstrap/main.tf").read_text()
        self.assertIn('"token.actions.githubusercontent.com:sub" = "${local.subject}:ref:refs/heads/develop"', policy)
        self.assertIn("StringEquals", policy)
        self.assertNotIn("StringLike", policy)

    def test_scratch_stops_before_service_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Only the stubs are on PATH. Never invoke host services.
            commands = {
                "mountpoint": "exit 0",
                "docker": """
case "$1" in
  ps) echo "$CONTAINERS"; exit "$PS_CODE";;
  images) echo "$IMAGES"; exit "$LIST_CODE";;
  *) exit 8;;
esac
""",
                "systemctl": 'echo called > "$MARK"; exit 9',
            }
            for name, script in commands.items():
                path = Path(tmp, name)
                path.write_text("#!/bin/sh\n" + script + "\n")
                path.chmod(0o700)
            marker = Path(tmp, "called")
            env = dict(PATH=tmp, MARK=str(marker), PS_CODE="0", LIST_CODE="0", CONTAINERS="", IMAGES="")
            for changes, expected in [({"PS_CODE": "3"}, 3), ({"LIST_CODE": "3"}, 3),
                                      ({"CONTAINERS": "existing"}, 1), ({"IMAGES": "existing"}, 1)]:
                with self.subTest(changes=changes):
                    result = subprocess.run(["/bin/bash", "gpu/scratch.sh"], cwd=ROOT,
                                            capture_output=True, env={**env, **changes})
                    self.assertEqual(result.returncode, expected)
                    self.assertFalse(marker.exists())

    def test_existing_state_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp, "checkout")
            (checkout / "ops").mkdir(parents=True)
            shutil.copyfile(ROOT / "ops/init-existing.sh", checkout / "ops/init-existing.sh")
            for stack in ("bootstrap", "web", "gpu", "edge", "policy-upload"):
                (checkout / stack).mkdir()

            def stub(name, code):
                p = Path(tmp, name)
                p.write_text("#!/bin/sh\n" + code)
                p.chmod(0o700)

            stub("aws", """
case "$1 $2" in
  "sts get-caller-identity") echo "$ACCOUNT";;
  "s3api head-object") echo "$SIZE";;
  *) exit 2;;
esac
""")
            stub("terraform", 'echo "$@"')

            def run(stack, **overrides):
                env = dict(PATH=tmp + ":/usr/bin:/bin", TF_VAR_account="111111111111",
                           TF_VAR_bucket="test-only", ACCOUNT="111111111111", SIZE="40")
                return subprocess.run(["bash", "ops/init-existing.sh", stack], cwd=checkout,
                                      capture_output=True, text=True, env={**env, **overrides})

            for stack in ("bootstrap", "web", "gpu", "edge", "policy-upload"):
                result = run(stack)
                self.assertEqual(result.returncode, 0)
                self.assertIn(f"key={stack}/terraform.tfstate", result.stdout)
                if stack == "policy-upload":
                    self.assertIn('allowed_account_ids=["111111111111"]', result.stdout)
                    self.assertNotIn("expected_bucket_owner=", result.stdout)
                else:
                    self.assertIn("expected_bucket_owner=111111111111", result.stdout)
                self.assertNotIn("migrate-state", result.stdout)
            for result in (run("../web"), run("web", SIZE="0"), run("web", ACCOUNT="222222222222"),
                           run("web", CI="true"), run("gpu", TF_WORKSPACE="dev"),
                           run("gpu", TF_CLI_ARGS_init="-migrate-state")):
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
            for name in (".terraform", "terraform.tfstate", "terraform.tfstate.d"):
                with self.subTest(name=name):
                    marker = checkout / "web" / name
                    marker.touch()
                    self.assertEqual(run("web").returncode, 2)
                    marker.unlink()


if __name__ == "__main__":
    unittest.main()
