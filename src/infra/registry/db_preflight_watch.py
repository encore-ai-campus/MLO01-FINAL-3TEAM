"""Poll trusted develop promotions from an operator Mac. No inbound socket or checkout."""
import json
from pathlib import Path
import subprocess
import sys
import time

import db_presync
from db_promotion import PREFIX, ROOT, Request, number
from ghcr_pilot import merged
from release_manifest import CI, PILOT, gh_json, jobs_for, latest_run, valid_run


def candidate(run, jobs, sha, actor):
    if not valid_run(run, sha, PILOT) or run["status"] != "in_progress":
        return None
    active = [j for j in jobs if j["name"] == "promote-web" and j["status"] == "in_progress"]
    if len(active) != 1:
        return None
    job = active[0]
    if (job["head_sha"], job["run_id"], job["run_attempt"]) != (sha, run["id"], run["run_attempt"]):
        return None
    prefix = f"{PREFIX}{actor} "
    steps = [s["name"] for s in job["steps"] if s["status"] == "in_progress"]
    if len(steps) != 1 or not steps[0].startswith(prefix):
        return None
    jobs_for(run, jobs)
    return Request(sha, run["id"], run["run_attempt"], steps[0][len(prefix):], actor)


def pending(actor):
    runs = gh_json(ROOT + "/actions/workflows/ghcr-web-pilot.yml/runs", {
        "branch": "develop", "event": "push", "status": "in_progress", "per_page": 10})
    if not runs["total_count"]:
        return None
    sha = gh_json(ROOT + "/git/ref/heads/develop")["object"]["sha"]
    matching = [r for r in runs["workflow_runs"] if valid_run(r, sha, PILOT)]
    if len(matching) != 1 or runs["total_count"] != len(runs["workflow_runs"]):
        return None
    run = matching[0]
    path = f"{ROOT}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
    rows = gh_json(path, {"per_page": 100})
    if rows["total_count"] != len(rows["jobs"]):
        return None
    req = candidate(run, rows["jobs"], sha, actor)
    if not req or req.result(gh_json) is not None:
        return None
    if not merged(gh_json(f"{ROOT}/commits/{sha}/pulls"), sha):
        raise ValueError("No merged PR")
    latest_run(sha, CI)
    if gh_json("user")["id"] != actor:
        raise ValueError("Wrong local identity")
    return req


def manifest(digest):
    job = db_presync.attach({}, "web", digest)["items"][-1]
    job["metadata"] = {"namespace": db_presync.NAMESPACE, "generateName": "vip-db-preflight-"}
    job["spec"].update(backoffLimit=0, ttlSecondsAfterFinished=600)
    container = job["spec"]["template"]["spec"]["containers"][0]
    container["command"] = ["python", "-m", "config.db_release.runner", "preflight", "platform"]
    container["env"] = [{"name": "PGOPTIONS", "value": "-c default_transaction_read_only=on"}]
    return job


def kube(*args, payload=None):
    cmd = [str(Path.home() / ".local/bin/vip-admin"), "k", "-n", db_presync.NAMESPACE, *args, "-o", "json"]
    return json.loads(subprocess.run(cmd, input=payload, check=True, text=True,
                                     capture_output=True, timeout=30).stdout)


def run_job(digest):
    obj = kube("create", "-f", "-", payload=json.dumps(manifest(digest)))
    meta = obj["metadata"]
    print("Checking", meta["name"], flush=True)
    end = time.monotonic() + 210
    while time.monotonic() < end:
        state = kube("get", "job", meta["name"])
        if state["metadata"]["uid"] != meta["uid"]:
            raise ValueError("Job replaced")
        conditions = {c["type"] for c in state.get("status", {}).get("conditions", []) if c["status"] == "True"}
        if "Failed" in conditions:
            return False
        if "Complete" in conditions:
            return True
        time.sleep(4)
    return False


def once(actor):
    req = pending(actor)
    if not req:
        return
    passed = run_job(req.digest)
    if pending(actor) != req:
        return
    state = "success" if passed else "failure"
    subprocess.run(["gh", "api", f"{ROOT}/statuses/{req.sha}", "--silent", "-f", "state=" + state,
                    "-f", "description=" + req.digest, "-f", "context=" + req.context,
                    "-f", "target_url=" + req.link], check=True, timeout=30, capture_output=True)
    print(req.context, state)


if __name__ == "__main__":
    try:
        once(number(sys.argv[1]))
    except Exception as exc:
        sys.exit("Preflight unavailable: " + type(exc).__name__)
