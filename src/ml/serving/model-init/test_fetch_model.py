from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fetch_model import REQUIRED_FILES, prepare_checkpoint


class CheckpointDownloadTest(TestCase):
    def test_failed_download_is_retried_and_only_checkpoint_is_published(self):
        uri = "models:/voc-bert/1"
        with TemporaryDirectory() as directory:
            volume = Path(directory)

            def download(*, artifact_uri, dst_path):
                self.assertEqual(artifact_uri, uri)
                artifact = Path(dst_path) / "model"
                checkpoint = artifact / "artifacts" / "trained"
                checkpoint.mkdir(parents=True)
                (artifact / "MLmodel").write_text(
                    "flavors:\n  python_function:\n    artifacts:\n      checkpoint:\n        path: artifacts/trained\n",
                    encoding="utf-8",
                )
                for name in REQUIRED_FILES:
                    (checkpoint / name).write_text('{"voc_uses_customer_features": true}', encoding="utf-8")
                return artifact

            # Kubelet can restart an init container with a partially downloaded volume.
            (volume / ".download" / "partial").mkdir(parents=True)
            with patch("fetch_model.download_artifacts", side_effect=download) as fetch:
                with self.assertRaisesRegex(ValueError, "customer feature requirement"):
                    prepare_checkpoint(uri, volume, customer_features=False)
                self.assertEqual(list(volume.iterdir()), [])
                checkpoint = prepare_checkpoint(uri, volume, customer_features=True)
                self.assertEqual(checkpoint, volume / "checkpoint")
                self.assertEqual({path.name for path in checkpoint.iterdir()}, set(REQUIRED_FILES))
                self.assertEqual(prepare_checkpoint(uri, volume, customer_features=True), checkpoint)
                self.assertEqual(fetch.call_count, 2)

    def test_alias_cannot_pick_a_different_model_on_pod_restart(self):
        with TemporaryDirectory() as directory, patch("fetch_model.download_artifacts") as fetch:
            with self.assertRaisesRegex(ValueError, "numeric MLflow Registry version"):
                prepare_checkpoint("models:/voc-bert@champion", Path(directory), customer_features=True)
        fetch.assert_not_called()
