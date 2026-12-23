"""Publish a complete runtime snapshot while retaining concurrent web releases."""
import json
import subprocess
import time

from ghcr_pilot import REPO, SHA, api
from worker_delivery import BRANCH

GIT = f"repos/{REPO}/git"


def write(method, path, data):
    result = subprocess.run(["gh", "api", "-X", method, path, "--input", "-"],
                            input=json.dumps(data), text=True, capture_output=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f"GitHub {method} {path} failed ({result.returncode})")
    return json.loads(result.stdout)


# Only remove the exact, retired blobs verified at the #367 cutover.
RETIRED = {
    "db-worker/desired.json": "72083bd191a693b26cd2ac839435e825c1df43cb",
    "workers/assign/deployment.json": "17db7e7e28ca89bd9f49746aa666c23791ff377a",
    "workers/classification/deployment.json": "ee3583287d0ba4f371901bc5b610c193fbdafee2",
    "workers/inference/deployment.json": "830e8155b2dca1e39acd8cbe2487ffb59cc11ddf",
}


def retirements(snapshot):
    if snapshot.get("truncated"):
        raise ValueError("Incomplete GitOps tree")
    deletes = []
    for entry in snapshot["tree"]:
        path = entry["path"]
        if path not in RETIRED:
            continue
        if (entry["type"], entry["mode"], entry["sha"]) != ("blob", "100644", RETIRED[path]):
            raise ValueError("Retired path changed: " + path)
        deletes.append({"path": path, "type": "blob", "mode": "100644", "sha": None})
    return deletes


def commit_tree(sha, tree, read=api, send=write):
    if not SHA.fullmatch(sha) or not tree:
        raise ValueError("Invalid release")

    from runtime_delivery import SERVICES
    expected = {"runtime/images.json", *(f"runtime/{key}/deployment.json" for key in SERVICES)}
    if len(tree) != len(expected) or {item["path"] for item in tree} != expected:
        raise ValueError("Incomplete runtime publication")

    def head(branch):
        return read(f"{GIT}/ref/heads/{branch}")["object"]["sha"]

    for attempt in range(4):
        parent = head(BRANCH)
        base = read(f"{GIT}/commits/{parent}")["tree"]["sha"]
        changes = tree + retirements(read(f"{GIT}/trees/{base}?recursive=1"))
        current = send("POST", GIT + "/trees", {"base_tree": base, "tree": changes})["sha"]
        if current == base:
            print("Runtime files unchanged")
            return
        commit = send("POST", GIT + "/commits", {
            "message": "운영 배포 파일 갱신 " + sha[:12], "tree": current,
            "parents": [parent]})["sha"]
        if head("develop") != sha:
            raise ValueError("Develop advanced during worker publication")
        try:
            send("PATCH", f"{GIT}/refs/heads/{BRANCH}", {"sha": commit, "force": False})
        except RuntimeError:
            if head(BRANCH) == parent or attempt == 3:
                raise
            time.sleep(1 + attempt)
        else:
            print("Runtime GitOps commit", commit)
            return
