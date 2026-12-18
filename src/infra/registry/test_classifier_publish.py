import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import classifier_publish as cp


class Publication(unittest.TestCase):
    def test_scope(self):
        with self.assertRaises(ValueError):
            cp.repository("stable")
        name = cp.repository("serving")
        good = dict(visibility="private", name=name, repository={"full_name":cp.gh.REPO})
        with patch.object(cp.gh, "api", return_value=good):
            cp.private(name)
        for bad in [dict(visibility="public"), dict(repository=None), dict(name="other")]:
            with patch.object(cp.gh, "api", return_value={**good, **bad}), self.assertRaises(ValueError):
                cp.private(name, first=True)

    def test_first_push_only(self):
        with patch.object(cp.gh, "api", side_effect=HTTPError("",404,"",{},io.BytesIO())):
            cp.private("test", first=True)
            with self.assertRaises(HTTPError):
                cp.private("test")

    def test_publication_pair_and_mismatch(self):
        digest = "sha256:" + "a"*64
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp)/"summary"
            env = dict(GITHUB_SHA="b"*40, GITHUB_RUN_ID="5", GITHUB_RUN_ATTEMPT="1",
                       GITHUB_STEP_SUMMARY=str(summary))
            with patch.dict(os.environ,env), patch.object(cp.gh,"gate"), patch.object(cp,"private"), \
                    patch.object(cp.subprocess,"run"), patch.object(cp.subprocess,"check_output",
                    return_value=f"digest: {digest} size: 20"), patch.object(cp.gh,"descriptor",return_value=digest), \
                    patch.object(cp.gh,"check_child",return_value="wrong") as check:
                with self.assertRaises(ValueError):
                    cp.publish()
                self.assertFalse(summary.exists())
                check.return_value = digest
                cp.publish()
                for part in (*cp.PARTS, "embedding"):
                    self.assertIn(cp.repository(part)+"@"+digest,summary.read_text())
                self.assertNotIn("vip-training", summary.read_text())
                cp.publish("training")
                check.assert_called_with("ghcr.io/" + cp.gh.OWNER + "/" + cp.repository("training")
                                         + "@" + digest, "amd64", env["GITHUB_SHA"])
                self.assertIn(cp.repository("training")+"@"+digest, summary.read_text())


@unittest.skipUnless(shutil.which("helm"), "requires Helm")
class Chart(unittest.TestCase):
    def render(self, *options, ok=True):
        chart = Path(__file__).resolve().parents[1]/"helm/intel-inference"
        args = ["helm","template","intel",str(chart),"--set-string",
                "stable.image=local:stable,stable.version=v1,canary.image=local:canary,"
                "canary.modelUri=models:/fixture/1,modelInit.image=local:loader,modelInit.artifactSecret=artifacts"]
        for value in options:
            args += ["--set-string","canaryRegistry."+value]
        result = subprocess.run(args,text=True,capture_output=True)
        self.assertEqual(result.returncode==0,ok,result.stderr)
        return result.stdout

    def test_canary_only(self):
        local = self.render()
        self.assertEqual(local.count("imagePullPolicy: Never"),3)
        self.assertNotIn("imagePullSecrets",local)
        remote = self.render("servingDigest=sha256:"+"a"*64, "initDigest=sha256:"+"b"*64, "pullSecret=ghcr-read")
        self.assertEqual(local.split("---")[1],remote.split("---")[1])
        self.assertEqual(remote.count("imagePullPolicy: IfNotPresent"),2)
        self.assertEqual(remote.count("imagePullSecrets:"),1)
        self.assertEqual(remote.count("name: MODEL_PATH, value: /opt/model}"),1)
        self.assertEqual(remote.count("name: MODEL_DOMAIN_MAP, value: /opt/model/domains.json}"),1)
        for part in cp.PARTS:
            self.assertIn(cp.repository(part)+"@sha256:",remote)

    def test_reject_partial_or_wrong_values(self):
        a,b = "servingDigest=sha256:"+"a"*64, "initDigest=sha256:"+"b"*64
        s = "pullSecret=ghcr-read"
        for options in [(a,b),(a,s),(b,s),("servingDigest=latest",b,s),
                        (a,b,"pullSecret=artifacts"),(a,b.replace("b"*64,"a"*64),s)]:
            self.render(*options,ok=False)

    def test_stable_requires_registered_checkpoint(self):
        opts = ("pullSecret=reader,stableRegistry.pullSecret=reader",
                "servingDigest=sha256:"+"a"*64+",stableRegistry.servingDigest=sha256:"+"a"*64,
                "initDigest=sha256:"+"b"*64+",stableRegistry.initDigest=sha256:"+"b"*64)
        self.render(*opts, ok=False)
        both = self.render(*opts, "pullSecret=reader,stable.modelUri=models:/stable/2")
        self.assertEqual(both.count("imagePullPolicy: IfNotPresent"), 4)
        self.assertIn("name: MODEL_VERSION, value: \"v1\"", both)


class Pins(unittest.TestCase):
    def test_embedding_code_mount_requires_explicit_verified_removal(self):
        from classifier_pin import plan
        mount = dict(name="query-reuse", mountPath="/app/server.py", subPath="server.py", readOnly=True)
        cm = dict(name="vip-query-reuse-0123456789ab")
        spec = dict(containers=[dict(name="inference", env=[dict(name="EXPECTED_REVISION")],
                                    volumeMounts=[dict(mountPath="/models/active"), mount])],
                    volumes=[dict(name="query-reuse", configMap=cm), dict(name="model")])
        obj = dict(kind="Deployment", metadata=dict(namespace="voc-embedding", name="embedding-api",
                   resourceVersion="32"), spec=dict(template=dict(spec=spec)))
        args = (obj, "embedding", "sha256:" + "b"*64, "reader")
        with self.assertRaises(ValueError):
            plan(*args)
        ops = plan(*args, remove_query_reuse=True)
        self.assertEqual(ops[0], dict(op="test", path="/metadata/resourceVersion", value="32"))
        self.assertEqual([p["path"] for p in ops if p["op"] == "remove"],
                         ["/spec/template/spec/containers/0/volumeMounts/1", "/spec/template/spec/volumes/0"])
        self.assertTrue(any(p["op"] == "replace" and p["path"].endswith("/image") for p in ops))
        for change in (dict(readOnly=False), dict(subPath="other"), dict(mountPath="/app")):
            with patch.dict(mount, change), self.assertRaises(ValueError):
                plan(*args, remove_query_reuse=True)
        cm["name"] = "different"
        with self.assertRaises(ValueError):
            plan(*args, remove_query_reuse=True)
        spec["containers"][0]["volumeMounts"].pop()
        with self.assertRaises(ValueError):
            plan(*args, remove_query_reuse=True)

    def test_patch(self):
        from classifier_pin import plan
        digest = "sha256:"+"d"*64
        spec = dict(containers=[dict(name="inference", env=[dict(name="EXPECTED_REVISION")],
                                    volumeMounts=[dict(mountPath="/models/active")])],
                    imagePullSecrets=[dict(name="keep")])
        obj = dict(kind="Deployment", metadata=dict(namespace="voc-embedding", name="embedding-api",
                   resourceVersion="32"), spec=dict(template=dict(spec=spec)))
        patch = plan(obj, "embedding", digest, "reader")
        self.assertEqual(patch[0]["value"], "32")
        self.assertIn("vip-embedding@"+digest, patch[1]["value"])
        self.assertEqual(patch[-1]["value"], [dict(name="keep"), dict(name="reader")])
        with self.assertRaises(ValueError):
            plan(obj, "embedding", "latest", "reader")
        with self.assertRaises(ValueError):
            plan(obj, "training", digest, "reader")
        spec["containers"][0]["env"] = []
        with self.assertRaises(ValueError):
            plan(obj, "embedding", digest, "reader")
        obj = dict(kind="WorkflowTemplate", metadata=dict(namespace="voc-training", name="voc-training",
                   resourceVersion="2"), spec=dict(arguments=dict(parameters=[dict(name="image")])))
        patch = plan(obj, "training", digest, "reader")
        with self.assertRaises(ValueError):
            plan(obj, "training", digest, "reader", remove_query_reuse=True)
        self.assertIn("vip-training@"+digest, patch[1]["value"])
        self.assertEqual(patch[-1]["path"], "/spec/imagePullSecrets")
