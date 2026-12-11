import json
import os
import re
import shutil
from pathlib import Path

from mlflow.artifacts import download_artifacts
from yaml import safe_load

REQUIRED_FILES = (
    "config.json", "domains.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json",
)


def prepare_checkpoint(model_uri: str, volume: Path, customer_features: bool) -> Path:
    if not re.fullmatch(r"models:/[A-Za-z0-9_.-]+/[1-9][0-9]*", model_uri):
        raise ValueError("MODEL_URI must identify a numeric MLflow Registry version")

    published = volume / "checkpoint"
    staging = volume / ".download"
    if staging.exists():
        shutil.rmtree(staging)
    if published.is_dir():
        return published

    staging.mkdir()
    try:
        artifact = Path(download_artifacts(artifact_uri=model_uri, dst_path=str(staging))).resolve()
        if not artifact.is_relative_to(staging.resolve()):
            raise ValueError("MLflow model was not downloaded to the shared volume")
        manifest_path = artifact / "MLmodel"
        if manifest_path.is_symlink():
            raise ValueError("MLmodel must be a regular artifact file")
        manifest = safe_load(manifest_path.read_text(encoding="utf-8"))
        try:
            relative = Path(manifest["flavors"]["python_function"]["artifacts"]["checkpoint"]["path"])
        except (KeyError, TypeError) as error:
            raise ValueError("MLflow model has no VoC checkpoint artifact") from error
        checkpoint = (artifact / relative).resolve()
        if relative.is_absolute() or checkpoint == artifact or not checkpoint.is_relative_to(artifact):
            raise ValueError("Checkpoint must be a subdirectory of the MLflow model artifact")
        for name in REQUIRED_FILES:
            path = checkpoint / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"Incomplete VoC checkpoint: {name}")
        config = json.loads((checkpoint / "config.json").read_text(encoding="utf-8"))
        if config.get("voc_uses_customer_features", False) is not customer_features:
            raise ValueError("Checkpoint customer feature requirement does not match models.*.customerFeatures")

        # Rename on the same volume so a retry cannot see a partially written checkpoint.
        checkpoint.rename(published)
    finally:
        shutil.rmtree(staging)
    return published


if __name__ == "__main__":
    uri = os.environ["MODEL_URI"]
    path = prepare_checkpoint(uri, Path("/model-volume"), os.environ["MODEL_CUSTOMER_FEATURES"] == "true")
    print(f"Prepared {uri} in {path}")
