"""Check the actual Argo prepare script fails closed in explicitly selected body-v1 mode."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class FeatureStoreWorkflowTest(unittest.TestCase):
    def test_prepare_mode_and_secret_scope(self):
        path = Path(__file__).resolve().parents[2] / "infra/argo-workflows/voc-training.yaml"
        template = next(x for x in yaml.safe_load_all(path.read_text()) if x["kind"] == "WorkflowTemplate")
        spec = template["spec"]
        params = {x["name"]: x.get("value") for x in spec["arguments"]["parameters"]}
        self.assertEqual(params["feature-store-mode"], "legacy")
        steps = {x["name"]: x for x in spec["templates"]}
        prepare = steps["prepare"]["script"]
        self.assertIn({"prefix": "STRICT_", "secretRef": {"name": "voc-training-feature-store", "optional": True}},
                      prepare["envFrom"])
        for step in ("train", "register", "close-interrupted-run"):
            self.assertNotIn("voc-training-feature-store", str(steps[step]))
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "python"
            fake.write_text("#!/bin/sh\nprintf 'invoked %s %s %s\\n' \"\${FEATURE_STORE_STRICT_BODY_V1:-unset}\" \"\${FEATURE_STORE_URL:-unset}\" \"\${FEATURE_STORE_RELEASE_ID:-unset}\"\n".replace("\\$", "$"))
            fake.chmod(0o700)
            env = {"PATH": folder + ":/usr/bin:/bin", "WORKFLOW_REF": "qa", "COMPANY": "qa", "BASE_MODEL": "models:/qa/1",
                   "MODEL_NAME": "qa", "EVAL_DATASET": "eval-v1", "TRAIN_DATASET": "", "LABEL_CUTOFF": "2026-12-10T00:00:00Z"}
            def run(mode, **extra):
                return subprocess.run(["sh", "-c", prepare["source"]], env=env | {"FEATURE_STORE_MODE": mode} | extra,
                                      capture_output=True, text=True, timeout=5)
            creds = {"STRICT_FEATURE_STORE_URL": "http://fixture.test", "STRICT_FEATURE_STORE_TOKEN": "fixture-only",
                     "STRICT_FEATURE_STORE_RELEASE_ID": "body-v1"}
            legacy = run("legacy", **creds)
            self.assertEqual(legacy.returncode, 0, legacy.stderr)
            self.assertIn("invoked unset unset unset", legacy.stdout)
            for mode, env_vars in (("body-v1", {}), ("body-v1", creds | {"STRICT_FEATURE_STORE_RELEASE_ID": "wrong"}),
                                   ("unknown", creds)):
                result = run(mode, **env_vars)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("invoked", result.stdout)
            enabled = run("body-v1", **creds)
            self.assertEqual(enabled.returncode, 0, enabled.stderr)
            self.assertIn("invoked 1 http://fixture.test body-v1", enabled.stdout)


if __name__ == "__main__":
    unittest.main()
