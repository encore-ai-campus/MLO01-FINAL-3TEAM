import base64
import json
import unittest
from unittest.mock import patch

import embedding_gateway as gateway


def current(*items):
    raw = json.dumps({"apiVersion": "v1", "kind": "List", "items": items})
    return {"content": base64.b64encode(raw.encode()).decode()}


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.digest = "sha256:" + "b" * 64
        self.env = dict(GITHUB_SHA=self.sha, GITHUB_RUN_ID="12", GITHUB_RUN_ATTEMPT="3",
                        VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE="true",
                        GATEWAY_REVISION=self.sha, GATEWAY_DIGEST=self.digest)
        self.item = gateway.deployment(self.sha, self.digest, gateway.fingerprint())

    def test_disabled_and_candidate_never_enrol_or_remove_worker(self):
        for state in ("", "false", "candidate"):
            env = {"VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE": state}
            self.assertIsNone(gateway.desired(current(), env))
            self.assertEqual(gateway.desired(current(self.item), env), self.item)

    def test_reuse_checks_private_image_without_rebuild(self):
        self.env["GITHUB_SHA"] = "f" * 40
        old = current(self.item)
        with patch.object(gateway, "private") as private, patch.object(gateway, "build") as build, \
                patch.object(gateway.gh, "check_child", return_value=self.digest) as check:
            self.assertEqual(gateway.publish(self.env, old), (self.sha, self.digest))
            private.assert_called_once_with(gateway.PACKAGE)
            check.assert_called_once_with(gateway.IMAGE + "@" + self.digest, "amd64", self.sha)
            build.assert_not_called()
        self.assertEqual(gateway.desired(old, self.env), self.item)

    def test_changed_inputs_require_fresh_verified_image(self):
        old = current(gateway.deployment("c"*40, "sha256:" + "d"*64, "e"*64))
        with patch.object(gateway, "private") as private, patch.object(gateway, "build") as build, \
                patch.object(gateway.subprocess, "check_output", return_value=f"digest: {self.digest} size: 55"), \
                patch.object(gateway.gh, "descriptor", return_value=self.digest) as descriptor, \
                patch.object(gateway.gh, "check_child", return_value=self.digest) as check:
            self.assertEqual(gateway.publish(self.env, old), (self.sha, self.digest))
            build.assert_called_once_with(f"{gateway.IMAGE}:sha-{self.sha}-12-3-amd64", self.sha)
            self.assertEqual(private.call_count, 2)
            check.return_value = "sha256:" + "0"*64
            with self.assertRaises(ValueError):
                gateway.publish(self.env, old)
            descriptor.return_value = "latest"
            with self.assertRaises(ValueError):
                gateway.publish(self.env, old)
        self.assertEqual(gateway.desired(old, self.env), self.item)
        self.env["GATEWAY_REVISION"] = "c"*40
        with self.assertRaises(ValueError):
            gateway.desired(old, self.env)

    def test_upgrade_existing_service_dns_and_refuse_other_hosts(self):
        target = self.item["spec"]["template"]["spec"]["containers"][0]
        original = target.pop("env")
        migrated = gateway.desired(current(self.item), self.env)
        self.assertEqual(migrated["spec"]["template"]["spec"]["containers"][0]["env"], [
            {"name": "REMOTE_EMBEDDING_BASE_URL", "value": "http://embedding-api.voc-embedding.svc.cluster.local.:8080"}
        ])
        target["env"] = original
        target["env"][0]["value"] = "http://elsewhere.invalid"
        with self.assertRaises(ValueError):
            gateway.previous(current(self.item))

    def test_refuse_drift_duplicates_and_mutable_tags(self):
        for old, overrides in [
            (current(self.item, self.item), {}),
            (current(self.item), {"GATEWAY_DIGEST": "sha256:" + "d"*64}),
            (current(), {"GATEWAY_DIGEST": "latest"}),
            (current(dict(self.item, spec={})), {}),
        ]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                gateway.desired(old, {**self.env, **overrides})
