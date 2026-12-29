"""Exercise image selection independently of the registry, Docker and a live cluster."""
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

import promote_runtime as pr

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64


class RuntimeInputTests(unittest.TestCase):
    def test_build_inputs(self):
        def affected(path):
            return {family for family in pr.FAMILIES for source in pr.build_inputs(family)
                    if path == source or path.startswith(source + "/")}

        for path in ("runtime_delivery.py", "promote_runtime.py", "db_presync.py"):
            self.assertEqual(affected(pr.REGISTRY + path), set())
        self.assertEqual(affected(pr.REGISTRY + "build-classifier.sh"), {"embedding", "inference"})
        self.assertEqual(affected(pr.REGISTRY + "embedding_gateway.py"), {"gateway"})
        self.assertEqual(affected("src/workers/embedding/worker.py"), {"gateway"})
        self.assertEqual(affected("src/workers/embedding/encoder.py"), {"gateway", "embedding"})
        self.assertEqual(affected("src/ml/serving/gpu_route.py"), {"inference", "embedding"})
        self.assertEqual(affected("src/ml/embedding-inference/server.py"), {"embedding"})
        self.assertEqual(affected("src/ml/embedding-inference/test_ticket_queries.py"), set())
        self.assertEqual(affected("src/ml/serving/category-aws.patch.yaml"), set())
        self.assertEqual(affected("src/ml/serving/voc_models/task_heads.py"), {"inference"})
        self.assertEqual(affected("src/backend/config/asgi.py"), set())
        self.assertEqual(affected("src/backend/config/embedding_settings.py"), {"agent"})
        self.assertEqual(affected("src/.dockerignore"), {"agent", "collector"})

    def test_dockerfile_copy_inputs(self):
        src = Path(pr.__file__).resolve().parents[2]
        for family, folder, context in (("agent", "workers/agent", ""), ("inference", "ml/serving", "ml/serving/"),
                                        ("embedding", "ml/embedding-inference", "ml/embedding-inference/")):
            paths = pr.build_inputs(family)
            for line in (src / folder / "Dockerfile").read_text().splitlines():
                if not line.startswith("COPY "):
                    continue
                for name in line.split()[1:-1]:
                    if name.startswith("--"):
                        continue
                    if family == "embedding" and name in ("encoder.py", "gpu_route.py"):
                        self.assertIn(name, [Path(p).name for p in paths])
                    else:
                        path = "src/" + context + name.rstrip("/")
                        self.assertTrue(any(path == p or path.startswith(p + "/") for p in paths), path)

    def test_build_command_changes_require_rebuild(self):
        def show(args, **kwargs):
            return ("def build(): return 1" if args[2].startswith("HEAD:") else "def build(): return 2")
        pr.build_recipe.cache_clear()
        self.addCleanup(pr.build_recipe.cache_clear)
        with patch.object(pr, "source_tree", return_value=b"identical"), \
                patch.object(pr.subprocess, "check_output", side_effect=show):
            self.assertNotEqual(pr.fingerprint("gateway"), pr.fingerprint("gateway", SHA))

    def test_legacy_migration_revalidates_digest_and_keeps_original_revision(self):
        old = dict(source=hashlib.sha256(b"legacy").hexdigest(), digest=DIGEST, revision=SHA)
        with patch.object(pr, "source_tree", return_value=b"legacy") as read, \
                patch.object(pr, "fingerprint", return_value="v2:source") as fp, \
                patch.object(pr, "build") as build, patch.object(pr, "private"), \
                patch.object(pr.gh, "check_child", return_value=DIGEST) as verify:
            migrated = pr.release("embedding", "c" * 40, old)
            self.assertEqual(migrated, {**old, "source": "v2:source"})
            self.assertEqual(read.call_args.args[0], SHA)
            self.assertIn(pr.REGISTRY + "runtime_delivery.py", read.call_args.args[1])
            fp.assert_called_with("embedding", SHA)
            verify.assert_called_once_with(pr.image("embedding") + "@" + DIGEST, "amd64", SHA)
            build.assert_not_called()

    def test_legacy_evidence_or_inputs_mismatch_cannot_reuse(self):
        old = dict(source=hashlib.sha256(b"legacy").hexdigest(), revision=SHA)
        with patch.object(pr, "source_tree", return_value=b"legacy") as read, \
                patch.object(pr, "fingerprint", return_value="v2:old"):
            self.assertFalse(pr.reusable("gateway", "v2:changed", old))
            read.return_value = b"unverified"
            self.assertFalse(pr.reusable("gateway", "v2:old", old))
            with self.assertRaises(ValueError):
                pr.reusable("gateway", "v2:old", {**old, "revision": "--bad"})
            read.reset_mock()
            self.assertFalse(pr.reusable("gateway", "v2:changed", {"source": "v2:old"}))
            read.assert_not_called()
