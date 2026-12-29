"""Build verified runtime images, then commit one complete GitOps snapshot."""
import ast
import base64
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError

import db_presync
import ghcr_pilot as gh
from classifier_publish import private
from embedding_gateway import FILES as GATEWAY_FILES, build as gateway_build
from promote_workers import commit_tree
from runtime_delivery import FAMILIES, SERVICES, image, render
from worker_delivery import BRANCH

INPUTS = {
    "agent": ["workers/agent", "backend/config", "backend/apps/skills", "backend/apps/chat",
              "backend/apps/semantic", "backend/apps/tickets/delivery.py", "backend/apps/tickets/gmail_reply.py"],
    "grafana": ["monitoring/Dockerfile.grafana", "monitoring/Dockerfile.grafana.dockerignore", "monitoring/grafana/dashboards",
                "monitoring/grafana/liquid/index.html", "monitoring/grafana/provisioning/dashboards/voc.yml"],
    "prometheus": ["monitoring/Dockerfile.prometheus", "monitoring/Dockerfile.prometheus.dockerignore", "monitoring/production"],
    "collector": ["collector", "infra/channel_probe", "workers/classification/schema.sql"],
    "flink": ["collector/flink"],
    "gateway": ["workers/embedding"],
    "embedding": ["ml/embedding-inference", "workers/embedding/encoder.py", "ml/serving/gpu_route.py"],
    "classification": ["workers/classification"],
    "inference": ["ml/serving"],
    "metrics": ["monitoring/Dockerfile", "monitoring/.dockerignore", "monitoring/exporter.py", "monitoring/runtime_snapshot.py"],
    "feature-store": ["feature_store"],
}
SMOKE = {
    "agent": "import workers.agent.runtime, workers.agent.delivery, workers.agent.maintenance, workers.agent.notice",
    "collector": "import collector.__main__, collector.postgres_queue, collector.sources",
    "classification": "import worker, online_features, rollout, feature_store",
    "metrics": "import exporter, runtime_snapshot",
    "feature-store": "import api, metrics, store",
}


REGISTRY = "src/infra/registry/"
LEGACY_FILES = ("promote_runtime.py", "build-classifier.sh", "embedding_gateway.py", "runtime_delivery.py")


def build_inputs(family):
    paths = ["src/" + p for p in INPUTS[family]]
    if family == "gateway":
        paths = ["src/workers/embedding/" + name for name in GATEWAY_FILES]
        paths.append(REGISTRY + "embedding_gateway.py")
    elif family == "inference":
        paths = ["src/ml/serving/" + name for name in (
            "Dockerfile", "Dockerfile.dockerignore", ".dockerignore", "requirements.txt",
            "server.py", "category_gemma.py", "gpu_route.py", "feature_input.py",
            "resource_metrics.py", "voc_models")]
        paths.append(REGISTRY + "build-classifier.sh")
    elif family == "embedding":
        paths.remove("src/ml/embedding-inference")
        paths.extend("src/ml/embedding-inference/" + name for name in
                     ("Dockerfile", "requirements.txt", "server.py", "embedding_metrics.py"))
        paths.append(REGISTRY + "build-classifier.sh")
    elif family in ("collector", "agent"):
        paths.append("src/.dockerignore")
        if family == "agent":
            # The agent only copies selected backend modules, not the ASGI web entry point.
            paths.remove("src/backend/config")
            paths.extend("src/backend/config/" + f for f in
                         ("database.py", "timing.py", "embedding_settings.py", "service_settings.py"))
    return paths


def source_tree(revision, paths):
    return subprocess.check_output(["git", "ls-tree", "-r", revision, "--", *paths])


@lru_cache(maxsize=2)
def build_recipe(revision):
    # Include the Docker invocation, not the publisher or the manifest renderer.
    # Read historical source as data only. Never import or execute an old revision.
    text = subprocess.check_output(["git", "show", revision + ":" + REGISTRY + "promote_runtime.py"], text=True)
    fn, = [node for node in ast.parse(text).body if isinstance(node, ast.FunctionDef) and node.name == "build"]
    return ast.get_source_segment(text, fn).encode()


def fingerprint(family, revision="HEAD"):
    tree = source_tree(revision, build_inputs(family))
    if not tree:
        raise ValueError("Missing runtime build inputs for " + family)
    return "v2:" + hashlib.sha256(build_recipe(revision) + b"\0" + tree).hexdigest()


def reusable(family, source, old):
    previous = old.get("source", "")
    if previous == source:
        return True
    if not re.fullmatch("[0-9a-f]{64}", previous):
        return False
    # One-time migration. Require both the old evidence and identical build inputs.
    revision = old["revision"]
    if not gh.SHA.fullmatch(revision):
        raise ValueError("Invalid previous runtime revision")
    paths = ["src/" + p for p in INPUTS[family]] + [REGISTRY + f for f in LEGACY_FILES]
    if hashlib.sha256(source_tree(revision, paths)).hexdigest() != previous:
        return False
    return fingerprint(family, revision) == source


def build(family, sha, ref):
    def run(*args):
        subprocess.run(args, check=True)

    if family in ("inference", "embedding"):
        part = "serving" if family == "inference" else family
        run("bash", "src/infra/registry/build-classifier.sh", part, sha, ref)
        return
    if family == "gateway":
        gateway_build(ref, sha)
        return
    folder = Path("src") / INPUTS[family][0]
    dockerfile = folder if folder.is_file() else folder / "Dockerfile"
    folder = dockerfile.parent
    context = Path("src") if family in ("collector", "agent") else folder
    run("docker", "buildx", "build", "--platform", "linux/amd64", "--load",
        "--provenance=false", "--sbom=false", "--label", "org.opencontainers.image.revision=" + sha,
        "--label", "org.opencontainers.image.source=https://github.com/" + gh.REPO,
        "-f", str(dockerfile), "-t", ref, str(context))
    cmd = ["docker", "run", "--rm", "--network=none", "--read-only", "--tmpfs", "/tmp",
           "--cap-drop=ALL", "--security-opt=no-new-privileges"]
    if family == "prometheus":
        run(*cmd, "--entrypoint", "/bin/promtool", ref, "check", "config", "/etc/prometheus/prometheus.yml")
    elif family == "grafana":
        run(*cmd, "--entrypoint", "/bin/sh", ref, "-ec",
            "test -s /etc/grafana/dashboards/overview.json && test -s /etc/grafana/provisioning/dashboards/voc.yml")
    elif family == "flink":
        run(*cmd, "--entrypoint", "test", ref, "-s", "/opt/flink/usrlib/voc-standardizer.jar")
    else:
        run(*cmd, "--entrypoint", "python", ref, "-B", "-c", SMOKE[family])
        if family == "agent":
            run(*cmd, "--entrypoint", "python", ref, "-m", "unittest",
                "workers.agent.test_worker", "workers.agent.test_endpoint", "workers.agent.test_db")
        if family == "collector":
            for role in ("discord", "gmail", "postgres-queue"):
                run(*cmd, ref, role, "--help")


def read_file(path):
    obj = gh.api(f"repos/{gh.REPO}/contents/{path}", {"ref": BRANCH})
    return json.loads(base64.b64decode(obj["content"]))


def release(family, sha, old):
    source = fingerprint(family)
    repo = image(family)
    package = repo.split("/", 2)[2]
    private(package, first=True)
    reuse = reusable(family, source, old)
    if reuse:
        digest, revision = old["digest"], old["revision"]
        if not gh.DIGEST.fullmatch(digest) or not gh.SHA.fullmatch(revision):
            raise ValueError("Invalid previous runtime evidence")
    else:
        revision = sha
        ref = f"{repo}:sha-{sha}-{int(os.environ['GITHUB_RUN_ID'])}-{int(os.environ['GITHUB_RUN_ATTEMPT'])}"
        build(family, sha, ref)
        out = subprocess.check_output(["docker", "push", ref], text=True, timeout=900)
        digest, = set(re.findall(r"digest:\s+(sha256:[0-9a-f]{64})\s+size:", out))
        if gh.descriptor(ref) != digest:
            raise ValueError("Registry mismatch")
    private(package)
    if gh.check_child(repo + "@" + digest, "amd64", revision) != digest:
        raise ValueError("Invalid runtime image")
    print("Runtime image verified", family, "reused" if reuse else "built", revision[:12])
    return dict(source=source, revision=revision, digest=digest)


def web_digest(sha):
    for _ in range(60):
        doc = read_file("web/deployment.json")
        items = doc.get("items", [doc])
        if any(i["metadata"]["name"] == "ticket-embeddings" for i in items):
            raise ValueError("Gateway already belongs to vip-web")
        web, = [i for i in items if i["metadata"]["name"] == "web"]
        labels = web["metadata"]["annotations"]
        if labels["delivery.vip/commit"] == sha:
            digest = labels["delivery.vip/amd64"]
            c, = web["spec"]["template"]["spec"]["containers"]
            if not gh.DIGEST.fullmatch(digest) or c["image"] != gh.IMAGE + "@" + digest:
                raise ValueError("Inconsistent web digest")
            if db_presync.active(doc) != db_presync.mode(os.environ):
                raise ValueError("web and runtime migration modes disagree")
            return digest
        time.sleep(15)
    raise TimeoutError("Missing web promotion for this revision")


def tree(state, web, *, presync=False):
    digests = {k: state[k]["digest"] for k in FAMILIES}
    digests["web"] = web
    files = {f"runtime/{key}/deployment.json": render(key, digests)
             for key in SERVICES}
    if presync:
        for key in SERVICES:
            path = f"runtime/{key}/deployment.json"
            files[path] = db_presync.attach(files[path], key, web)
    files["runtime/images.json"] = state
    return [{"path": path, "type": "blob", "mode": "100644",
             "content": json.dumps(doc, sort_keys=True, ensure_ascii=False, indent=2) + "\n"}
            for path, doc in files.items()]


def main():
    sha = os.environ["GITHUB_SHA"]
    if sys.argv[1] == "test":
        for family in FAMILIES:
            build(family, sha, "local/" + family + ":tested")
        return
    if sys.argv[1] != "publish":
        raise ValueError("Unexpected mode")
    gh.gate()
    try:
        old = read_file("runtime/images.json")
    except HTTPError as exc:
        if exc.code != 404:
            raise
        old = {}
    state = {k: release(k, sha, old.get(k, {})) for k in FAMILIES}
    files = tree(state, web_digest(sha), presync=db_presync.mode(os.environ))
    gh.gate()
    commit_tree(sha, files)


if __name__ == "__main__":
    main()
