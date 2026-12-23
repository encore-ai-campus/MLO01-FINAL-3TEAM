from copy import deepcopy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "split_workers", Path(__file__).resolve().parents[1] / "web-delivery" / "split_workers.py")
split = importlib.util.module_from_spec(spec)
spec.loader.exec_module(split)


def original():
    names = ["pg", "django", "docling", "tokenizer", "reply-gmail", "gpu-ca"]
    container = {
        "name": "web",
        "image": "ghcr.io/encore-ai-campus/mlo01-final-3team/vip-web@sha256:" + "a" * 64,
        "env": [{"name": key, "value": "dummy"} for key in (
            "VOC_POLICY_PDF_RUNTIME", "DATABASE_URL", "VOC_LLM_PROVIDER", "VOC_AWS_GPU_API_KEY")],
        "volumeMounts": [{"name": name} for name in names],
        "resources": {"requests": {"memory": "192Mi"}},
        "startupProbe": {"exec": {"command": ["old"]}},
    }
    labels = {"app": "web", "vip-application": "true"}
    return {"kind": "Deployment", "metadata": {
        "namespace": "voc-live", "name": "web", "resourceVersion": "123"
    }, "spec": {"selector": {"matchLabels": labels}, "replicas": 1, "strategy": {"type": "RollingUpdate"},
                "template": {"metadata": {"labels": labels}, "spec": {
                    "containers": [container], "nodeSelector": {split.HOST: "pdf"},
                    "imagePullSecrets": [{"name": "registry"}],
                    "volumes": [{"name": name} for name in names]}}}}


class SplitPlanTests(unittest.TestCase):
    def setUp(self):
        self.old = original()
        self.data = split.plan(self.old, ["second", "third"], "third")

    def test_workers_are_singletons_and_not_behind_web_service(self):
        for role, host, volumes in [("pdf", "pdf", {"pg", "django", "docling"}),
                                    ("management", "third", {"django"})]:
            obj = self.data[role]
            self.assertEqual(obj["spec"]["replicas"], 1)
            self.assertEqual(obj["spec"]["strategy"], {"type": "Recreate"})
            template = obj["spec"]["template"]
            self.assertNotEqual(template["metadata"]["labels"]["app"], "web")
            pod = template["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertEqual(pod["nodeSelector"], {split.HOST: host})
            self.assertEqual({v["name"] for v in pod["volumes"]}, volumes)
            worker, = pod["containers"]
            self.assertEqual(worker["command"][-2:], ["run_platform_worker", role])
            self.assertNotIn("VOC_AWS_GPU_API_KEY", [e["name"] for e in worker["env"]])
        self.assertGreater(self.data["pdf"]["spec"]["template"]["spec"]["terminationGracePeriodSeconds"], 900)

    def test_web_has_no_pdf_dependency_and_is_spread(self):
        changes = {op["path"]: op["value"] for op in self.data["web-patch"]}
        self.assertEqual(changes["/metadata/resourceVersion"], "123")
        self.assertEqual(changes["/spec/replicas"], 2)
        pod = changes["/spec/template"]["spec"]
        self.assertNotIn("nodeSelector", pod)
        self.assertIn("podAntiAffinity", pod["affinity"])
        self.assertNotIn("docling", [v["name"] for v in pod["volumes"]])
        web, = pod["containers"]
        self.assertIn({"name": "VOC_SPLIT_WEB_WORKERS", "value": "1"}, web["env"])
        self.assertIn("Tokenizer mismatch", web["startupProbe"]["exec"]["command"][-1])
        compile(web["startupProbe"]["exec"]["command"][-1], "<probe>", "exec")
        self.assertEqual(self.old, original())
        for op in self.data["web-restore"][1:]:
            self.assertEqual(op["value"], self.old["spec"][op["path"].split("/")[-1]])

    def test_refuse_unknown_or_incomplete_sources(self):
        for nodes in [["second", "second"], ["pdf", "third"]]:
            with self.assertRaises(ValueError):
                split.plan(self.old, nodes, nodes[0])
        for key, value in [("image", "unverified:latest"), ("env", []), ("volumeMounts", [])]:
            bad = deepcopy(self.old)
            bad["spec"]["template"]["spec"]["containers"][0][key] = value
            with self.assertRaises(ValueError):
                split.plan(bad, ["second", "third"], "third")
