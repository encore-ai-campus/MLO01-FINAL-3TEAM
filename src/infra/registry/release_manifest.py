"""Resolve verified web publication evidence; no production deployment.

The local CD can later use this candidate after an authenticated registry
verification. Workflow logs are parsed as data, not executed. No Actions
artifact, cache, new credential, or public package is required.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlencode

from ghcr_pilot import REPO, IMAGE, SHA, DIGEST, check_child, check_index, descriptor, inspect, merged

PILOT = ".github/workflows/ghcr-web-pilot.yml"
CI = ".github/workflows/develop-local.yml"
JOBS = {"gate": "gate", "amd64": "publish-amd64 / publish",
        "arm64": "publish-arm64 / publish", "index": "publish-index"}
AMD_JOBS = {key: name for key, name in JOBS.items() if key in ("gate", "amd64")}
PREFIX = "VIP_WEB_RELEASE_EVIDENCE "


def gh_json(path, query=None):
    endpoint = path + ("?" + urlencode(query) if query else "")
    return json.loads(subprocess.check_output(["gh", "api", endpoint], text=True, timeout=60))


def job_log(job_id):
    # gh selects the exact job ID, not a mutable branch or tag.
    return subprocess.check_output(
        ["gh", "run", "view", "-R", REPO, "--job", str(job_id), "--log"],
        text=True, timeout=90)


def positive_int(value):
    return type(value) is int and value > 0


def valid_run(r, sha, workflow):
    return (r.get("path") == workflow and r.get("event") == "push"
            and r.get("head_branch") == "develop" and r.get("head_sha") == sha
            and (r.get("repository") or {}).get("full_name") == REPO
            and (r.get("head_repository") or {}).get("full_name") == REPO
            and positive_int(r.get("id")) and positive_int(r.get("run_attempt")))


def choose_run(runs, sha, workflow):
    matches = [r for r in runs if valid_run(r, sha, workflow)]
    if not matches:
        raise ValueError("No matching trusted workflow run: " + workflow)
    r = max(matches, key=lambda x: (x["id"], x["run_attempt"]))
    if r.get("status") != "completed" or r.get("conclusion") != "success":
        raise ValueError("Latest matching workflow is not successful: " + workflow)
    return r


def latest_run(sha, workflow):
    result = gh_json("repos/" + REPO + "/actions/workflows/" + workflow.rsplit("/", 1)[-1] + "/runs",
                     {"branch": "develop", "event": "push", "head_sha": sha, "per_page": 100})
    rows = result["workflow_runs"]
    if result["total_count"] != len(rows):
        raise ValueError("Run query truncated; cannot prove latest matching run")
    return choose_run(rows, sha, workflow)


def jobs_for(run, rows):
    jobs = {}
    required = JOBS if any(j.get("name") == JOBS["arm64"] for j in rows) else AMD_JOBS
    for key, name in required.items():
        matches = [j for j in rows if j.get("name") == name]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous publication job: " + name)
        j = matches[0]
        if (j.get("run_attempt") != run["run_attempt"] or j.get("run_id") != run["id"]
                or j.get("head_sha") != run["head_sha"]
                or j.get("status") != "completed" or j.get("conclusion") != "success"
                or not positive_int(j.get("id"))):
            raise ValueError("Invalid or unsuccessful publication job: " + name)
        jobs[key] = j["id"]
    if len(set(jobs.values())) != len(jobs):
        raise ValueError("Duplicate publication job identity")
    return jobs


def payload_lines(text, expected_job):
    # gh run view --log emits job, step, ISO timestamp, message.
    # Accept only actual complete message lines from that job.
    pattern = re.compile(re.escape(expected_job) + r"\t[^\t\r\n]+\t"
                         r"\d{4}-\d{2}-\d{2}T[0-9:.]+Z (.*)\Z")
    return [m[1] for line in text.splitlines() if (m := pattern.fullmatch(line))]


def unique_match(lines, pattern):
    values = [m[1] for line in lines if (m := re.fullmatch(pattern, line))]
    if len(values) != 1:
        raise ValueError("Missing or ambiguous verified log evidence")
    return values[0]


def require_private(lines):
    if "Private package visibility verified" not in lines:
        raise ValueError("Private visibility evidence missing")


def make_manifest(sha, ci, publication, jobs, logs):
    gate = payload_lines(logs["gate"], JOBS["gate"])
    expected = f"Verified develop CI run {ci['id']} {sha}"
    if gate.count(expected) != 1:
        raise ValueError("Publication gate did not verify this exact CI run and SHA")
    children = {}
    schema = 1 if "arm64" in jobs else 2
    for arch in (("amd64", "arm64") if schema == 1 else ("amd64",)):
        lines = payload_lines(logs[arch], JOBS[arch])
        require_private(lines)
        children[arch] = unique_match(lines, r"Verified tested image publication " + arch + r" (sha256:[a-f0-9]{64})")
    index_job = "index" if schema == 1 else "amd64"
    lines = payload_lines(logs[index_job], JOBS[index_job])
    require_private(lines)
    index = unique_match(lines, r"Verified published index (sha256:[a-f0-9]{64})")
    manifest = {"schema": schema, "kind": "vip-web-release-candidate",
                "repository": REPO, "git_sha": sha,
                "develop_ci": {"run_id": ci["id"], "attempt": ci["run_attempt"]},
                "publication": {"run_id": publication["id"], "attempt": publication["run_attempt"],
                                "jobs": jobs, "visibility": "private"},
                "images": {"web": {"repository": IMAGE, "index_digest": index,
                                  "platform_digests": children}},
                "production_deployment": False}
    # New runs emit structured evidence as well. Old successful pilot runs
    # (before this feature) retain the strict legacy log contract above.
    markers = [line.removeprefix(PREFIX) for line in lines if line.startswith(PREFIX)]
    if markers or schema == 2:
        if len(markers) != 1:
            raise ValueError("Ambiguous structured publication evidence")
        evidence = json.loads(markers[0])
        expected_evidence = {"schema": schema, "status": "verified-web-pilot",
                             "git_sha": sha, "image": IMAGE, "index_digest": index,
                             "platform_digests": children, "run_id": str(publication["id"]),
                             "run_attempt": str(publication["run_attempt"]),
                             "visibility": "private", "production_deployment": False}
        if evidence != expected_evidence:
            raise ValueError("Structured publication evidence differs from verified job logs")
    validate(manifest, sha)
    return manifest


def keys(obj, expected):
    if not isinstance(obj, dict) or set(obj) != set(expected):
        raise ValueError("Unexpected manifest fields")


def validate(m, sha):
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise ValueError("Expected full Git commit SHA")
    keys(m, ("schema", "kind", "repository", "git_sha", "develop_ci", "publication", "images", "production_deployment"))
    if (type(m["schema"]) is not int or m["schema"] not in (1, 2)
            or m["kind"] != "vip-web-release-candidate" or m["repository"] != REPO
            or m["git_sha"] != sha or m["production_deployment"] is not False):
        raise ValueError("Wrong candidate identity or scope")
    keys(m["develop_ci"], ("run_id", "attempt"))
    keys(m["publication"], ("run_id", "attempt", "jobs", "visibility"))
    for r in (m["develop_ci"], m["publication"]):
        if not positive_int(r["run_id"]) or not positive_int(r["attempt"]):
            raise ValueError("Invalid workflow identity")
    if m["publication"]["visibility"] != "private":
        raise ValueError("Non-private publication")
    jobs = m["publication"]["jobs"]
    keys(jobs, JOBS if m["schema"] == 1 else AMD_JOBS)
    if not all(positive_int(x) for x in jobs.values()) or len(set(jobs.values())) != len(jobs):
        raise ValueError("Invalid job identities")
    keys(m["images"], ("web",))
    web = m["images"]["web"]
    keys(web, ("repository", "index_digest", "platform_digests"))
    keys(web["platform_digests"], ("amd64", "arm64") if m["schema"] == 1 else ("amd64",))
    ds = [web["index_digest"], *web["platform_digests"].values()]
    if (web["repository"] != IMAGE or not all(isinstance(x, str) and DIGEST.fullmatch(x) for x in ds)
            or len(set(ds)) != len(ds)):
        raise ValueError("Invalid repository or image digests")
    return web


def resolve(sha):
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise ValueError("Expected full Git SHA")
    if gh_json("repos/" + REPO).get("visibility") != "public":
        raise ValueError("Public repository required by free-runner policy")
    pulls = gh_json("repos/" + REPO + "/commits/" + sha + "/pulls")
    if not merged(pulls, sha):
        raise ValueError("Expected merged develop PR")
    ci = latest_run(sha, CI)
    publication = latest_run(sha, PILOT)
    run_path = "repos/" + REPO + "/actions/runs/" + str(publication["id"]) + "/attempts/" + str(publication["run_attempt"])
    exact = gh_json(run_path)
    if (not valid_run(exact, sha, PILOT) or exact["id"] != publication["id"]
            or exact["run_attempt"] != publication["run_attempt"]
            or exact.get("status") != "completed" or exact.get("conclusion") != "success"):
        raise ValueError("Publication attempt mismatch")
    result = gh_json(run_path + "/jobs", {"per_page": 100})
    if result["total_count"] != len(result["jobs"]):
        raise ValueError("Job query truncated")
    jobs = jobs_for(publication, result["jobs"])
    logs = {key: job_log(job_id) for key, job_id in jobs.items()}
    manifest = make_manifest(sha, ci, publication, jobs, logs)
    # A rerun or new candidate during collection must not be silently accepted.
    for workflow, old in ((CI, ci), (PILOT, publication)):
        now = latest_run(sha, workflow)
        if (now["id"], now["run_attempt"]) != (old["id"], old["run_attempt"]):
            raise ValueError("Workflow evidence changed during collection")
    return manifest


def verify_evidence(m, sha):
    validate(m, sha)
    if resolve(sha) != m:
        raise ValueError("Stored candidate differs from current verified publication evidence")


def verify_registry(m, sha):
    web = validate(m, sha)
    ref = IMAGE + "@" + web["index_digest"]
    if descriptor(ref) != web["index_digest"]:
        raise ValueError("Registry index identity mismatch")
    check_index(json.loads(inspect(ref, raw=True)), web["platform_digests"])
    for arch, digest in web["platform_digests"].items():
        if check_child(IMAGE + "@" + digest, arch, sha) != digest:
            raise ValueError("Registry child identity mismatch")
    return ref


def write_atomic(path, m):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(m, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["resolve", "validate", "verify-registry"])
    p.add_argument("--sha", required=True)
    p.add_argument("--manifest", required=True, type=Path)
    args = p.parse_args()
    if args.command == "resolve":
        m = resolve(args.sha)
        write_atomic(args.manifest, m)
    else:
        m = json.loads(args.manifest.read_text())
    web = validate(m, args.sha)
    if args.command == "verify-registry":
        verify_evidence(m, args.sha)
        verify_registry(m, args.sha)
    print(args.command.upper(), "PASS", args.sha, IMAGE + "@" + web["index_digest"])


if __name__ == "__main__":
    main()
