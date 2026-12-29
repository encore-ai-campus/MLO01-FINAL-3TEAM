"""Prepare a fresh, isolated Docker context. Never modify the runtime checkout."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent


def prepare(root):
    root.mkdir(parents=True, exist_ok=False)
    for entry in (HERE / "Dockerfile.dockerignore").read_text().splitlines():
        if not entry.startswith("!"):
            continue
        path = Path(entry[1:])
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("unsafe build input")
        source = HERE.parent / path
        if path.parent == Path("collector") and (HERE / "overlay" / path.name).is_file():
            source = HERE / "overlay" / path.name
        (root / path.parent).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, root / path)
    for path in (HERE.parent / "collector").glob("test*.py"):
        shutil.copyfile(path, root / "collector" / path.name)
    for path in (HERE.parent / "collector").glob("mcp-*.example.json"):
        shutil.copyfile(path, root / "collector" / path.name)
    shutil.copytree(HERE.parent / "collector/fixtures/mcp_mapping", root / "collector/fixtures/mcp_mapping")
    shutil.copytree(HERE / "overlay", root / "collector", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("Dockerfile", "Dockerfile.dockerignore"):
        shutil.copyfile(HERE / name, root / name)
    # Normalize the checkout before applying the MCP-only changes on Windows.
    for path in (root / "collector").glob("*.py"):
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    # Inside a checkout Git can silently skip every patch outside the cwd prefix.
    # Treat this fresh context as standalone, including when built under .local/.
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.parent))
    subprocess.run(["git", "apply", "--no-index", "-p2", str(HERE / "collector.patch")],
                   cwd=root, env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("context", type=Path)
    prepare(parser.parse_args().context.resolve())
