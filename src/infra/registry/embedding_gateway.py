"""Build the ticket gateway separately from the Intel inference server."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from classifier_publish import private
import ghcr_pilot as gh

PACKAGE = gh.PROJECT.lower() + "/vip-ticket-embeddings"
IMAGE = "ghcr.io/" + gh.OWNER + "/" + PACKAGE
NAME = "ticket-embeddings"
WORKDIR = "/opt/vip-gateway"
SOURCE = Path(__file__).resolve().parents[2] / "workers/embedding"
FILES = ("Dockerfile", "encoder.py", "intel_gateway.py", "ticket_batches.py", "worker.py")


def fingerprint():
    content = {name: hashlib.sha256((SOURCE / name).read_bytes()).hexdigest() for name in FILES}
    return hashlib.sha256(json.dumps([WORKDIR, content], sort_keys=True).encode()).hexdigest()


def deployment(revision, digest, source):
    if not (gh.SHA.fullmatch(revision) and gh.DIGEST.fullmatch(digest)
            and re.fullmatch("[0-9a-f]{64}", source)):
        raise ValueError("Invalid gateway image evidence")
    # Keep the existing /app volume for rollback. Run only the files in the image.
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"namespace": "voc-live", "name": NAME, "annotations": {
            "argocd.argoproj.io/sync-wave": "2", "delivery.vip/commit": revision,
            "delivery.vip/amd64": digest, "delivery.vip/gateway-source": source,
        }},
        "spec": {"template": {"spec": {
            "imagePullSecrets": [{"name": "vip-web-registry"}],
            "containers": [{"name": NAME, "image": IMAGE + "@" + digest,
                            "imagePullPolicy": "IfNotPresent", "workingDir": WORKDIR,
                            "env": [{"name": "REMOTE_EMBEDDING_BASE_URL",
                                     "value": "http://embedding-api.voc-embedding.svc.cluster.local.:8080"}]}],
        }}},
    }


def previous(current):
    data = json.loads(base64.b64decode(current["content"]) or b"{}")
    hits = [item for item in data.get("items", [data]) if item.get("metadata", {}).get("name") == NAME]
    if not hits:
        return None
    item, = hits
    labels = item["metadata"]["annotations"]
    expected = deployment(labels["delivery.vip/commit"], labels["delivery.vip/amd64"],
                          labels["delivery.vip/gateway-source"])
    if item != expected:
        # Accept exactly the pre-DNS manifest for the first promotion.
        del expected["spec"]["template"]["spec"]["containers"][0]["env"]
        if item != expected:
            raise ValueError("Unexpected gateway manifest")
    return labels


def desired(current, env):
    old = previous(current)
    if env.get("VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE") != "true":
        if not old:
            return None
        return deployment(old["delivery.vip/commit"], old["delivery.vip/amd64"],
                          old["delivery.vip/gateway-source"])
    source = fingerprint()
    digest = env["GATEWAY_DIGEST"]
    revision = env["GATEWAY_REVISION"]
    if old and old["delivery.vip/gateway-source"] == source:
        if (revision, digest) != (old["delivery.vip/commit"], old["delivery.vip/amd64"]):
            raise ValueError("Gateway changed during promotion")
    elif revision != env["GITHUB_SHA"]:
        raise ValueError("Stale gateway build")
    return deployment(revision, digest, source)


def build(ref, revision):
    # Only the inputs covered by the fingerprint can enter the build context.
    with tempfile.TemporaryDirectory() as directory:
        for name in FILES:
            (Path(directory) / name).write_bytes((SOURCE / name).read_bytes())
        subprocess.run([
            "docker", "buildx", "build", "--load", "--platform", "linux/amd64",
            "--provenance=false", "--sbom=false", "--build-arg", "GATEWAY_DIR=" + WORKDIR,
            "--label", "org.opencontainers.image.source=https://github.com/" + gh.REPO,
            "--label", "org.opencontainers.image.revision=" + revision, "-t", ref, directory,
        ], check=True)
    subprocess.run([
        "docker", "run", "--rm", "--platform", "linux/amd64", "--network=none",
        "--read-only", "--tmpfs", "/app:ro", ref, "python", "-B", "-c",
        "import os,worker,encoder,intel_gateway,ticket_batches; "
        f"assert os.getcwd()=={WORKDIR!r} and os.getuid()==10001; "
        "assert all(os.path.dirname(m.__file__)==os.getcwd() for m in "
        "(worker,encoder,intel_gateway,ticket_batches)); "
        "assert '/v1/query/policy' in worker.ROUTES",
    ], check=True)


def publish(env, current):
    old = previous(current)
    if old and old["delivery.vip/gateway-source"] == fingerprint():
        revision, digest = old["delivery.vip/commit"], old["delivery.vip/amd64"]
    else:
        revision = env["GITHUB_SHA"]
        if not gh.SHA.fullmatch(revision):
            raise ValueError("Invalid gateway revision")
        private(PACKAGE, first=True)
        ref = f"{IMAGE}:sha-{revision}-{int(env['GITHUB_RUN_ID'])}-{int(env['GITHUB_RUN_ATTEMPT'])}-amd64"
        build(ref, revision)
        output = subprocess.check_output(["docker", "push", ref], text=True, timeout=600)
        digest, = re.findall(r"digest:\s+(sha256:[0-9a-f]{64})\s+size:", output)
        if gh.descriptor(ref) != digest:
            raise ValueError("Gateway push digest mismatch")
    private(PACKAGE)
    if gh.check_child(IMAGE + "@" + digest, "amd64", revision) != digest:
        raise ValueError("Gateway platform digest mismatch")
    return revision, digest


if __name__ == "__main__":
    if sys.argv[1:] == ["check"]:
        build("vip-ticket-embeddings:check", os.environ["GITHUB_SHA"])
    elif sys.argv[1:] == ["publish"]:
        from promote_web import ROOT, PATH, BRANCH
        gh.gate()
        revision, digest = publish(os.environ, gh.api(ROOT + "/contents/" + PATH, {"ref": BRANCH}))
        print(f"Verified ticket gateway {revision} {IMAGE}@{digest}")
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("revision=" + revision, "digest=" + digest, sep="\n", file=out)
    else:
        raise SystemExit("Expected check or publish")
