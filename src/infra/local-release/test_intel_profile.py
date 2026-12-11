from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import json

import release


class IntelReleaseTests(unittest.TestCase):
    def test_updates_only_verified_sha_without_overwriting_installation_values(self):
        source = {
            "repoURL": release.GIT_URL,
            "path": "src/infra/helm/intel-inference",
            "targetRevision": "old",
            "helm": {"valuesObject": {"canary": {"modelUri": "models:/fixture/3"}}},
        }
        app = {
            "metadata": {"resourceVersion": "8"},
            "spec": {
                "project": "intel-inference",
                "source": source,
                "destination": {
                    "namespace": "voc-inference",
                    "server": "https://host.docker.internal:16553",
                },
            },
        }
        with (
            patch.object(release, "kube", return_value=app),
            patch.object(release, "run") as write,
        ):
            release.release_intel_chart("new")
            self.assertEqual(
                json.loads(write.call_args.kwargs["data"]),
                [
                    {"op": "test", "path": "/metadata/resourceVersion", "value": "8"},
                    {
                        "op": "replace",
                        "path": "/spec/source/targetRevision",
                        "value": "new",
                    },
                ],
            )
            app["spec"]["project"] = "other"
            with self.assertRaises(RuntimeError):
                release.release_intel_chart("new")
            write.assert_called_once()

    def test_install_profile_overrides_existing_percent_on_redeploy(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "percent"
            worker = {"image": "example"}
            release.apply_intel_profile(worker, {}, path)
            self.assertEqual(worker, {"image": "example"})
            for percent in (5, 25, 50, 100, 0):
                path.write_text(str(percent))
                release.apply_intel_profile(
                    worker, {"enabled": True, "trafficEnabled": True}, path
                )
                self.assertEqual(worker["intelSentimentPercent"], percent)
            path.write_text("101")
            with self.assertRaises(ValueError):
                release.apply_intel_profile(worker, {"trafficEnabled": True}, path)
            path.write_text("5")
            with self.assertRaises(release.ReleaseDeferred):
                release.apply_intel_profile(
                    worker, {"enabled": True, "trafficEnabled": False}, path
                )
