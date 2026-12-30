"""Build evidence and image-only GitOps delivery for the existing inquiry bot."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError

from classifier_publish import private
import ghcr_pilot as gh
from mcp_delivery import IMAGE
from promote_workers import write
from worker_delivery import BRANCH, scoped_app

NAME = "discord-forms-gateway"
DIRECTORY = "mcp/" + NAME
ROOT = "repos/" + gh.REPO
URL = ROOT + "/contents/" + DIRECTORY + "/deployment.json"


def bootstrap():
    return scoped_app("voc-live", NAME, "vip-" + NAME, DIRECTORY)


def fingerprint(context):
    # Hash the actual context after overlay and patch, excluding test-only files
    # outside the Docker allowlist. Include the workflow's build recipe.
    allow = context / "Dockerfile.dockerignore"
    files = ["Dockerfile", allow.name]
    for line in allow.read_text().splitlines():
        if line.startswith("!"):
            files.append(line[1:])
        elif line not in ("", "**") and not line.startswith("#"):
            raise ValueError("Unexpected MCP build input rule")
    result = hashlib.sha256(Path(".github/workflows/mcp-client.yml").read_bytes())
    result.update(Path("src/mcp_client/check-image.sh").read_bytes())
    for name in sorted(files):
        result.update(b"\0" + name.encode() + b"\0")
        result.update(hashlib.sha256((context / name).read_bytes()).digest())
    return result.hexdigest()


def manifest(sha, inputs, digest):
    if not (gh.SHA.fullmatch(sha) and re.fullmatch("[a-f0-9]{64}", inputs)
            and gh.DIGEST.fullmatch(digest)):
        raise ValueError("Invalid image evidence")
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": NAME, "namespace": "voc-live",
                     "annotations": {"delivery.vip/commit": sha, "delivery.vip/inputs": inputs}},
        "spec": {"template": {"spec": {"containers": [
            {"name": "discord", "image": IMAGE + "@" + digest}
        ]}}},
    }


def validate(doc):
    info = doc["metadata"]["annotations"]
    inputs = info["delivery.vip/inputs"]
    container, = doc["spec"]["template"]["spec"]["containers"]
    digest = container["image"].split("@")[-1]
    if doc != manifest(info["delivery.vip/commit"], inputs, digest):
        raise ValueError("Unexpected Gateway manifest. Check ownership before replacing it.")
    return inputs


def handoff(doc, live):
    """Guard the one-time field-manager transfer with the observed resource version."""
    validate(doc)
    meta = live["metadata"]
    tracking_labels = {"app.kubernetes.io/instance", "argocd.argoproj.io/instance"}
    if ((live["kind"], meta["namespace"], meta["name"]) != ("Deployment", "voc-live", NAME)
            or tracking_labels.intersection(meta.get("labels", {}))
            or meta.get("annotations", {}).get("argocd.argoproj.io/tracking-id")):
        raise ValueError("Expected an unmanaged forms Gateway")
    old, = [item["image"] for item in live["spec"]["template"]["spec"]["containers"]
            if item["name"] == "discord"]
    if not old.startswith(IMAGE + "@") or not gh.DIGEST.fullmatch(old[len(IMAGE) + 1:]):
        raise ValueError("Unexpected existing Gateway image")
    print("Previous Gateway image", old, file=sys.stderr)
    doc["metadata"]["resourceVersion"] = meta["resourceVersion"]
    return doc


def current():
    try:
        obj = gh.api(URL, {"ref": BRANCH})
    except HTTPError as exc:
        if exc.code != 404:
            raise
        # Never create a missing branch. The first write omits the blob SHA,
        # so the Contents API will also refuse to replace an unseen file.
        gh.api(ROOT + "/git/ref/heads/" + BRANCH)
        return "new", None
    doc = json.loads(base64.b64decode(obj["content"]))
    if not gh.SHA.fullmatch(obj["sha"]) or obj["type"] != "file":
        raise ValueError("Expected a regular Gateway manifest file")
    return obj["sha"], validate(doc)


def publish(env):
    sha = env["GITHUB_SHA"]
    gh.gate()
    package = IMAGE.split("/", 2)[2]
    private(package, first=True)
    ref = f"{IMAGE}:sha-{sha}-{int(env['GITHUB_RUN_ID'])}-{int(env['GITHUB_RUN_ATTEMPT'])}"
    subprocess.run(["docker", "tag", "local/mcp:tested", ref], check=True)
    output = subprocess.check_output(["docker", "push", ref], text=True, timeout=600)
    digest, = set(re.findall(r"digest:\s+(sha256:[0-9a-f]{64})\s+size:", output))
    if (gh.descriptor(ref) != digest
            or gh.check_child(IMAGE + "@" + digest, "amd64", sha) != digest):
        raise ValueError("Registry digest mismatch")
    private(package)
    return digest


def promote(env):
    sha, inputs, digest = env["GITHUB_SHA"], env["INPUTS_HASH"], env["MCP_DIGEST"]
    doc = manifest(sha, inputs, digest)
    gh.gate()
    for attempt in range(4):
        blob, previous = current()
        if previous == inputs:
            print("Gateway already up to date")
            return
        if blob != env["EXPECTED_BLOB"]:
            raise ValueError("Gateway changed during the build")
        payload = {"branch": BRANCH, "message": "Discord 문의 폼 이미지 갱신 " + sha[:12],
                   "content": base64.b64encode((json.dumps(doc, indent=2) + "\n").encode()).decode()}
        if blob != "new":
            payload["sha"] = blob
        if gh.api(ROOT + "/git/ref/heads/develop")["object"]["sha"] != sha:
            raise ValueError("Develop advanced during Gateway publication")
        try:
            result = write("PUT", URL, payload)
        except RuntimeError:
            # A simultaneous runtime/web commit can conflict on the shared
            # branch. Retry only with the same expected Gateway file.
            if attempt == 3:
                raise
            time.sleep(1 + attempt)
        else:
            print("Gateway GitOps commit", result["commit"]["sha"])
            return


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for key, value in values.items():
            print(f"{key}={value}", file=stream)


if __name__ == "__main__":
    command, = sys.argv[1:]
    if command == "bootstrap":
        print(json.dumps(bootstrap(), indent=2))
    elif command == "handoff":
        with open(os.environ["GATEWAY_MANIFEST"]) as stream:
            print(json.dumps(handoff(json.load(stream), json.load(sys.stdin))))
    elif command == "fingerprint":
        print(fingerprint(Path(os.environ["RUNNER_TEMP"]) / "mcp"))
    elif command == "plan":
        blob, previous = current()
        inputs = fingerprint(Path(os.environ["RUNNER_TEMP"]) / "mcp")
        output(blob=blob, inputs=inputs, changed=str(previous != inputs).lower())
    elif command == "publish":
        digest = publish(os.environ)
        output(digest=digest)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(IMAGE + "@" + digest, file=summary)
    elif command == "promote":
        promote(os.environ)
    else:
        raise ValueError("Unknown command")
