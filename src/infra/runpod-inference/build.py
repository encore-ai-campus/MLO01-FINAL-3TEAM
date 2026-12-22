"""Build locally from explicitly permitted files. Does not push either image."""
import argparse
import hashlib
import re
from pathlib import Path
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1]


def stage(target, sentiment, embedding):
    roots = {"sentiment": sentiment, "embedding": embedding}
    entries = (HERE / "weights.sha256").read_text().splitlines()
    if not entries:
        raise ValueError("Empty checkpoint manifest")
    for line in entries:
        digest, name = line.split("  ", 1)
        if (not re.fullmatch(r"[a-f0-9]{64}", digest) or not name.startswith("models/")
                or ".." in Path(name).parts or len(Path(name).parts) < 3):
            raise ValueError("Invalid checkpoint manifest entry")
        _, kind, *parts = Path(name).parts
        source = roots[kind].joinpath(*parts)
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not source.resolve().is_relative_to(roots[kind].resolve()):
            raise ValueError("Model path outside checkpoint")
        shutil.copyfile(source, dest)
        with dest.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                raise ValueError("Unexpected checkpoint file " + name)
    (target / "voc_models").mkdir()
    for name in ("__init__.py", "features.py", "task_heads.py", "tickets.py",
                 "voc_multitask_ax.py", "voc_multitask_bert.py"):
        shutil.copyfile(SRC / "ml/serving/voc_models" / name, target / "voc_models" / name)
    shutil.copyfile(SRC / "workers/embedding/encoder.py", target / "encoder.py")
    for name in ("Dockerfile", "gpu_worker.py", "tailnet.py"):
        shutil.copyfile(HERE / name, target / name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("component", choices=("worker", "control"))
    parser.add_argument("tag")
    parser.add_argument("--sentiment", type=Path)
    parser.add_argument("--embedding", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        if args.component == "worker":
            if not args.embedding or not args.sentiment:
                parser.error("Both checkpoints are required")
            stage(target, args.sentiment, args.embedding)
        else:
            shutil.copyfile(HERE / "Dockerfile.control", target / "Dockerfile")
            for name in ("broker.py", "tailnet.py", "schedule.py"):
                shutil.copyfile(HERE / name, target / name)
        subprocess.run(["docker", "build", "--platform", "linux/amd64", "--provenance=false",
                        "-t", args.tag, directory], check=True)


if __name__ == "__main__":
    main()
