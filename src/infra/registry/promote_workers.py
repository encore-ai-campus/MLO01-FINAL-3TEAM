"""Commit worker manifests together, retaining concurrent web/DB publications."""
import json
import os
import subprocess
import time

from ghcr_pilot import REPO, SHA, api, gate
from worker_delivery import BRANCH, TARGETS, render

GIT = f"repos/{REPO}/git"


def write(method, path, data):
    result = subprocess.run(["gh", "api", "-X", method, path, "--input", "-"],
                            input=json.dumps(data), text=True, capture_output=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f"GitHub {method} {path} failed ({result.returncode})")
    return json.loads(result.stdout)


def publish(sha, read=api, send=write):
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid develop revision")
    tree = [{"path": f"workers/{key}/deployment.json", "type": "blob", "mode": "100644",
             "content": json.dumps(render(key), ensure_ascii=False, indent=2) + "\n"}
            for key in TARGETS]

    commit_tree(sha, tree, read, send)


def commit_tree(sha, tree, read=api, send=write):
    if not SHA.fullmatch(sha) or not tree:
        raise ValueError("Invalid release")

    def head(branch):
        return read(f"{GIT}/ref/heads/{branch}")["object"]["sha"]

    for attempt in range(4):
        parent = head(BRANCH)
        base = read(f"{GIT}/commits/{parent}")["tree"]["sha"]
        current = send("POST", GIT + "/trees", {"base_tree": base, "tree": tree})["sha"]
        if current == base:
            print("Worker files unchanged")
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
            print("Worker GitOps commit", commit)
            return


if __name__ == "__main__":
    gate()
    publish(os.environ["GITHUB_SHA"])
