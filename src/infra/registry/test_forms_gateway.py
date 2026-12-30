"""Offline Gateway delivery contract. No registry, GitHub or cluster access."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import forms_gateway as gateway

SHA = "a" * 40
BLOB = "b" * 40
INPUTS = "c" * 64
DIGEST = "sha256:" + "d" * 64
ENV = dict(GITHUB_SHA=SHA, EXPECTED_BLOB=BLOB, INPUTS_HASH=INPUTS, MCP_DIGEST=DIGEST,
           GITHUB_RUN_ID="45", GITHUB_RUN_ATTEMPT="1")


class GatewayTests(unittest.TestCase):
    def test_patched_context_detects_real_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "Dockerfile.dockerignore").write_text("**\n!discord_forms.py\n!schema.sql\n")
            for name in ("Dockerfile", "discord_forms.py", "schema.sql"):
                (root / name).write_text("old")
            before = gateway.fingerprint(root)
            (root / "ignored").write_text("new")
            self.assertEqual(before, gateway.fingerprint(root))
            for name in ("Dockerfile", "discord_forms.py", "schema.sql"):
                (root / name).write_text("new")
                self.assertNotEqual(before, gateway.fingerprint(root))
                (root / name).write_text("old")

    def test_only_gateway_image_is_managed(self):
        doc = gateway.manifest(SHA, INPUTS, DIGEST)
        self.assertEqual(doc["metadata"]["namespace"], "voc-live")
        self.assertEqual(doc["metadata"]["name"], "discord-forms-gateway")
        container = {"name": "discord", "image": gateway.IMAGE + "@" + DIGEST}
        self.assertEqual(doc["spec"], {"template": {"spec": {"containers": [container]}}})
        role, binding, project, app = gateway.bootstrap()["items"]
        rule, = role["rules"]
        self.assertEqual(rule["resourceNames"], ["discord-forms-gateway"])
        self.assertEqual(rule["verbs"], ["get", "patch"])
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual(app["spec"]["project"], project["metadata"]["name"])
        source = app["spec"]["source"]
        self.assertEqual(source["targetRevision"], "gitops-web-production")
        self.assertEqual(source["path"], "mcp/discord-forms-gateway")
        self.assertEqual(source["directory"], {"include": "deployment.json"})
        policy = app["spec"]["syncPolicy"]
        self.assertTrue(policy["automated"]["enabled"])
        self.assertFalse(policy["automated"]["prune"])
        self.assertIn("FailOnSharedResource=true", policy["syncOptions"])
        self.assertIn("ServerSideApply=true", policy["syncOptions"])

    def test_handoff_is_limited_to_observed_unmanaged_gateway(self):
        doc = gateway.manifest(SHA, INPUTS, DIGEST)
        live = gateway.manifest(SHA, INPUTS, "sha256:" + "0" * 64)
        live["metadata"]["resourceVersion"] = "313"
        live["spec"]["replicas"] = 1
        live["spec"]["template"]["spec"]["containers"].append({"name": "sidecar"})
        with patch.object(gateway.sys, "stderr"):
            result = gateway.handoff(dict(doc, metadata=doc["metadata"].copy()), live)
        self.assertEqual(result["metadata"].pop("resourceVersion"), "313")
        self.assertEqual(result, doc)
        for label in ("app.kubernetes.io/instance", "argocd.argoproj.io/instance"):
            live["metadata"]["labels"] = {label: "another-app"}
            with self.assertRaisesRegex(ValueError, "unmanaged"):
                gateway.handoff(doc, live)
        del live["metadata"]["labels"]
        live["metadata"]["annotations"]["argocd.argoproj.io/tracking-id"] = "another-app"
        with self.assertRaises(ValueError):
            gateway.handoff(doc, live)
        with self.assertRaises(ValueError):
            gateway.handoff(dict(doc, spec={**doc["spec"], "replicas": 0}), live)

    def test_cannot_overwrite_unrelated_settings(self):
        doc = gateway.manifest(SHA, INPUTS, DIGEST)
        for edit in ({"replicas": 0}, {"template": {"spec": {"containers": [
                {"name": "discord", "image": "other@" + DIGEST}]}}}):
            other = dict(doc, spec={**doc["spec"], **edit})
            data = {"type": "file", "sha": BLOB,
                    "content": base64.b64encode(json.dumps(other).encode())}
            with patch.object(gateway.gh, "api", return_value=data), self.assertRaises(ValueError):
                gateway.current()

    def test_first_release_and_compare_and_swap(self):
        old = gateway.manifest("1" * 40, "e" * 64, DIGEST)
        existing = {"type": "file", "sha": BLOB,
                    "content": base64.b64encode(json.dumps(old).encode())}
        head = {"object": {"sha": SHA}}
        missing = HTTPError("test", 404, "missing", None, None)
        for blob, reads in (("new", [missing, head, head]), (BLOB, [existing, head])):
            with patch.object(gateway.gh, "gate"), patch.object(gateway.gh, "api", side_effect=reads), \
                    patch.object(gateway, "write", return_value={"commit": {"sha": SHA}}) as send:
                gateway.promote(dict(ENV, EXPECTED_BLOB=blob))
                method, url, payload = send.call_args.args
                self.assertEqual(method, "PUT")
                self.assertTrue(url.endswith("/contents/mcp/discord-forms-gateway/deployment.json"))
                self.assertEqual(payload["branch"], "gitops-web-production")
                self.assertEqual(payload.get("sha"), None if blob == "new" else BLOB)
                self.assertEqual(json.loads(base64.b64decode(payload["content"])),
                                 gateway.manifest(SHA, INPUTS, DIGEST))

    def test_skip_duplicate_and_refuse_stale_or_unverified(self):
        with patch.object(gateway, "write") as send, patch.object(gateway.gh, "gate") as gate, \
                patch.object(gateway, "current") as current, patch.object(gateway.gh, "api") as read:
            current.return_value = ("2" * 40, INPUTS)
            gateway.promote(ENV)
            current.return_value = ("2" * 40, "3" * 64)
            with self.assertRaisesRegex(ValueError, "Gateway changed"):
                gateway.promote(ENV)
            current.return_value = (BLOB, "3" * 64)
            read.return_value = {"object": {"sha": "4" * 40}}
            with self.assertRaisesRegex(ValueError, "Develop advanced"):
                gateway.promote(ENV)
            with self.assertRaises(ValueError):
                gateway.promote(dict(ENV, MCP_DIGEST="latest"))
            gate.side_effect = ValueError("CI failed")
            with self.assertRaisesRegex(ValueError, "CI failed"):
                gateway.promote(ENV)
            send.assert_not_called()

    def test_retry_unrelated_write_but_stop_on_gateway_change(self):
        with patch.object(gateway.gh, "gate"), patch.object(gateway, "current") as current, \
                patch.object(gateway.gh, "api", return_value={"object": {"sha": SHA}}), \
                patch.object(gateway.time, "sleep"), patch.object(gateway, "write") as send:
            current.return_value = (BLOB, None)
            send.side_effect = [RuntimeError(), {"commit": {"sha": SHA}}]
            gateway.promote(ENV)
            self.assertEqual(send.call_count, 2)
            current.side_effect = [(BLOB, None), ("1" * 40, None)]
            send.side_effect = RuntimeError()
            with self.assertRaisesRegex(ValueError, "Gateway changed"):
                gateway.promote(ENV)
            self.assertEqual(send.call_count, 3)

    def test_publish_requires_private_registry_revision_and_digest(self):
        with patch.object(gateway.gh, "gate"), patch.object(gateway, "private") as private, \
                patch.object(gateway.subprocess, "run"), patch.object(gateway.subprocess, "check_output") as push, \
                patch.object(gateway.gh, "descriptor", return_value=DIGEST) as tag, \
                patch.object(gateway.gh, "check_child", return_value=DIGEST) as child:
            push.return_value = "digest: " + DIGEST + " size: 2"
            self.assertEqual(gateway.publish(ENV), DIGEST)
            self.assertEqual(private.call_count, 2)
            child.assert_called_once_with(gateway.IMAGE + "@" + DIGEST, "amd64", SHA)
            child.return_value = "sha256:" + "0" * 64
            with self.assertRaises(ValueError):
                gateway.publish(ENV)
            tag.return_value = "sha256:" + "0" * 64
            with self.assertRaises(ValueError):
                gateway.publish(ENV)
            push.return_value = ""
            with self.assertRaises(ValueError):
                gateway.publish(ENV)
