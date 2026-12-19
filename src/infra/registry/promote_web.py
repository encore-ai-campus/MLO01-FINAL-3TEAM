"""Publish image fields on existing Deployments via GitOps."""
import base64
import json
import os
import subprocess

import embedding_gateway
from ghcr_pilot import DIGEST, IMAGE, REPO, SHA, api, matching_ci, merged

BRANCH = "gitops-web-production"
PATH = "web/deployment.json"
ROOT = "repos/" + REPO


def render(sha, index, amd, ci, run, attempt, *, worker=False, pr=None, gateway=None):
    if not SHA.fullmatch(sha) or not all(DIGEST.fullmatch(x) for x in (index, amd)):
        raise ValueError("Invalid revision or digest")
    if len({index, amd}) != 2 or any(not x.isascii() or not x.isdigit() or int(x) < 1
                                         for x in (ci, run, attempt)):
        raise ValueError("Invalid release evidence")
    labels = dict(commit=sha, index=index, amd64=amd, ci=ci, run=run, attempt=attempt)
    if pr is not None:
        if type(pr) is not int or pr < 1:
            raise ValueError("Invalid PR number")
        labels["pr"] = str(pr)
    obj = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "voc-live",
                     "annotations": {"delivery.vip/" + k: v for k, v in labels.items()}},
        "spec": {"template": {"spec": {"containers": [
            {"name": "web", "image": IMAGE + "@" + amd}
        ]}}}
    }
    items = [obj]
    if worker:
        # One Git commit for both consumers. Let the web startup probe pass first.
        from copy import deepcopy
        other = deepcopy(obj)
        other["metadata"]["name"] = "vip-aws-softening"
        other["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] = "1"
        other["spec"]["template"]["spec"]["containers"][0]["name"] = "worker"
        items.append(other)
    if gateway:
        items.append(gateway)
    if len(items) > 1:
        obj = {"apiVersion": "v1", "kind": "List", "items": items}
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


def promote(env, read=api, write=subprocess.run):
    sha = env["GITHUB_SHA"]
    if (env["GITHUB_REPOSITORY"] != REPO or env["GITHUB_REF"] != "refs/heads/develop"
            or env["GITHUB_EVENT_NAME"] != "push" or not SHA.fullmatch(sha)):
        raise ValueError("Untrusted event")
    pulls = read(ROOT + "/commits/" + sha + "/pulls")
    match = next((pr for pr in pulls if merged([pr], sha)), None)
    if not match:
        raise ValueError("Missing merged PR")
    ci = matching_ci(read(ROOT + "/actions/workflows/develop-local.yml/runs", {
        "branch": "develop", "event": "push", "head_sha": sha})["workflow_runs"], sha)
    if not ci or ci["status"] != "completed" or ci["conclusion"] != "success":
        raise ValueError("No successful CI")
    url = ROOT + "/contents/" + PATH
    current = read(url, {"ref": BRANCH})
    content = render(sha, env["INDEX_DIGEST"], env["AMD64_DIGEST"],
                     str(ci["id"]), env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"],
                     gateway=embedding_gateway.desired(current, env),
                     pr=match.get("number"), worker=env.get("VIP_SOFTENING_AUTO_PROMOTE") == "true")
    if read(ROOT + "/git/ref/heads/develop")["object"]["sha"] != sha:
        raise ValueError("Develop advanced")
    if base64.b64decode(current["content"]) == content.encode():
        return
    payload = {"message": "운영 웹 이미지 승격 " + sha[:12], "branch": BRANCH,
               "sha": current["sha"], "content": base64.b64encode(content.encode()).decode()}
    write(["gh", "api", "-X", "PUT", url, "--input", "-", "--jq", ".commit.sha"],
          input=json.dumps(payload), text=True, check=True, timeout=40)


if __name__ == "__main__":
    promote(os.environ)
