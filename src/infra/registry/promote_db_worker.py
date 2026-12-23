"""Publish only the mounted DB queue module after the exact develop CI passes."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
from urllib.error import HTTPError

from ghcr_pilot import REPO, SHA, api, gate

BRANCH = "gitops-web-production"
URL = f"repos/{REPO}/contents/db-worker/desired.json"
CONFIG = "queue-source"
MODULE = Path(__file__).resolve().parents[2] / "collector/postgres_queue.py"


def render(source):
    compile(source, "postgres_queue.py", "exec")
    digest = hashlib.sha256(source.encode()).hexdigest()
    if len(source.encode()) > 128 * 1024:
        raise ValueError("Queue module exceeds annotation budget")
    # The cluster watches Deployments only. Mount the versioned module atomically.
    annotations = {"delivery.vip/queue-sha256": digest, "delivery.vip/queue-source": source}
    item = {"path": "postgres_queue.py", "fieldRef": {"apiVersion": "v1",
            "fieldPath": "metadata.annotations['delivery.vip/queue-source']"}}
    volume = {"name": CONFIG, "downwardAPI": {"defaultMode": 420, "items": [item]}}
    mount = {"name": CONFIG, "mountPath": "/app/src/collector/postgres_queue.py",
             "subPath": "postgres_queue.py", "readOnly": True}
    template = {"metadata": {"annotations": annotations},
                "spec": {"volumes": [volume], "containers": [
                    {"name": "db-worker", "volumeMounts": [mount]}]}}
    deployment = {"apiVersion": "apps/v1", "kind": "Deployment",
                  "metadata": {"name": "db-worker", "namespace": "voc-live"},
                  "spec": {"template": template}}
    return json.dumps(deployment,
                      ensure_ascii=False, indent=2) + "\n"


def publish(sha, source, read=api, write=subprocess.run):
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid revision")
    content = render(source).encode()
    payload = {"branch": BRANCH, "message": "DB 워커 실행 파일 갱신 " + sha[:12],
               "content": base64.b64encode(content).decode()}
    try:
        old = read(URL, {"ref": BRANCH})
    except HTTPError as error:
        if error.code != 404:
            raise
    else:
        if base64.b64decode(old["content"]) == content:
            return
        payload["sha"] = old["sha"]
    if read(f"repos/{REPO}/git/ref/heads/develop")["object"]["sha"] != sha:
        raise ValueError("Stale develop revision")
    write(["gh", "api", "-X", "PUT", URL, "--input", "-", "--jq", ".commit.sha"],
          input=json.dumps(payload), text=True, check=True, timeout=40)


if __name__ == "__main__":
    gate()
    publish(os.environ["GITHUB_SHA"], MODULE.read_text())
