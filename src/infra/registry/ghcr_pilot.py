"""Fail-closed CI gate and registry evidence for the opt-in web pilot.

Only a successful merged develop revision can publish. No deployment, paid
runner, Actions artifact/cache, or RunPod action is performed by this module.
"""
import json
import os
import re
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

REPO = "encore-ai-campus/MLO01-FINAL-3TEAM"
OWNER, PROJECT = REPO.split("/")
PACKAGE = PROJECT.lower() + "/vip-web"
IMAGE = "ghcr.io/" + OWNER + "/" + PACKAGE
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")


def api(path, query=None):
    url = "https://api.github.com/" + path
    if query:
        url += "?" + urlencode(query)
    req = Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                "Accept": "application/vnd.github+json",
                                "X-GitHub-Api-Version": "2022-11-28"})
    with urlopen(req, timeout=20) as response:
        return json.load(response)


def merged(pulls, sha):
    return any(p.get("merged_at") and p.get("merge_commit_sha") == sha
               and p.get("base", {}).get("ref") == "develop"
               and p.get("base", {}).get("repo", {}).get("full_name") == REPO
               for p in pulls)


def matching_ci(runs, sha):
    matches = [r for r in runs if r.get("head_sha") == sha
               and r.get("head_branch") == "develop" and r.get("event") == "push"]
    return max(matches, key=lambda r: (r["id"], r.get("run_attempt", 1))) if matches else None


def gate():
    sha = os.environ["GITHUB_SHA"]
    if (not SHA.fullmatch(sha) or os.environ.get("GITHUB_REPOSITORY") != REPO
            or os.environ.get("GITHUB_REF") != "refs/heads/develop"
            or os.environ.get("GITHUB_EVENT_NAME") != "push"):
        raise ValueError("Not the authorized develop push")
    if api("repos/" + REPO).get("visibility") != "public":
        raise ValueError("Refusing non-public repository for free runner policy")
    deadline = time.monotonic() + 720
    while time.monotonic() < deadline:
        head = api("repos/" + REPO + "/git/ref/heads/develop")["object"]["sha"]
        if head != sha:
            raise ValueError("Develop has advanced; stale publication refused")
        pulls = api("repos/" + REPO + "/commits/" + sha + "/pulls")
        if not merged(pulls, sha):
            raise ValueError("No associated merged develop PR for this SHA")
        r = matching_ci(api("repos/" + REPO + "/actions/workflows/develop-local.yml/runs",
                            {"branch": "develop", "event": "push", "head_sha": sha,
                             "per_page": 30})["workflow_runs"], sha)
        if r and r.get("status") == "completed":
            if r.get("conclusion") != "success":
                raise ValueError("Develop CI did not succeed")
            print("Verified develop CI run", r["id"], sha)
            return
        time.sleep(15)
    raise TimeoutError("Timed out awaiting exact develop CI")


def package_private(allow_new=False):
    # A newly published package defaults to private. Never make it public.
    try:
        data = api("orgs/" + OWNER + "/packages/container/" + quote(PACKAGE, safe=""))
    except HTTPError as error:
        if allow_new and error.code == 404:
            print("Package not visible yet; first publication requires organization permission")
            return
        raise
    if data.get("visibility") != "private":
        raise ValueError("Registry package must remain private")
    print("Private package visibility verified")


def inspect(ref, fmt=None, raw=False):
    cmd = ["docker", "buildx", "imagetools", "inspect", ref]
    if raw:
        cmd.append("--raw")
    elif fmt:
        cmd += ["--format", fmt]
    return subprocess.check_output(cmd, text=True, timeout=120)


def descriptor(ref):
    # The first Digest line is the digest of the requested descriptor, not a
    # child listed in an index. Use the published digest for subsequent reads.
    match = re.search(r"^Digest:\s+(sha256:[0-9a-f]{64})\s*$", inspect(ref), re.M)
    if not match:
        raise ValueError("No registry digest")
    return match[1]


def check_child(ref, arch, sha):
    config = json.loads(inspect(ref, fmt="{{json .Image}}"))
    if (config["os"], config["architecture"]) != ("linux", arch):
        raise ValueError("Wrong child platform")
    if config.get("config", {}).get("Labels", {}).get("org.opencontainers.image.revision") != sha:
        raise ValueError("Wrong child source revision")
    return descriptor(ref)


def check_index(raw, children):
    manifests = raw.get("manifests", [])
    found = {}
    for m in manifests:
        p = m.get("platform", {})
        arch = p.get("architecture")
        if p.get("os") != "linux" or arch not in children or arch in found:
            raise ValueError("Unexpected platform descriptor")
        found[arch] = m["digest"]
    if found != children:
        raise ValueError("Published index does not match tested platform digests")


def verify_push(arch, log_path):
    sha = os.environ["GITHUB_SHA"]
    stem = "sha-" + sha + "-" + os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    if arch not in ("amd64", "arm64") or not SHA.fullmatch(sha):
        raise ValueError("Invalid platform or revision")
    with open(log_path) as f:
        pushed = re.findall(r"digest:\s+(sha256:[0-9a-f]{64})\s+size:", f.read())
    if len(set(pushed)) != 1:
        raise ValueError("Missing or ambiguous push digest")
    digest = pushed[0]
    ref = IMAGE + ":" + stem + "-" + arch
    if descriptor(ref) != digest or check_child(IMAGE + "@" + digest, arch, sha) != digest:
        raise ValueError("Tested image push digest differs from registry")
    package_private()
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.write("digest=" + digest + "\n")
    print("Verified tested image publication", arch, digest)


def assemble():
    sha = os.environ["GITHUB_SHA"]
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not SHA.fullmatch(sha) or not run_id.isdecimal() or not attempt.isdecimal():
        raise ValueError("Invalid source/run identity")
    stem = "sha-" + sha + "-" + run_id + "-" + attempt
    package_private()
    children = {}
    for arch in ("amd64", "arm64"):
        digest = os.environ[arch.upper() + "_DIGEST"]
        if not DIGEST.fullmatch(digest):
            raise ValueError("Invalid verified platform digest")
        child_tag = IMAGE + ":" + stem + "-" + arch
        if descriptor(child_tag) != digest:
            raise ValueError("Platform tag changed after tested push")
        children[arch] = check_child(IMAGE + "@" + digest, arch, sha)
        if children[arch] != digest:
            raise ValueError("Child digest mismatch")
    final = IMAGE + ":" + stem
    subprocess.run(["docker","buildx","imagetools","create","--tag",final]
                   + [IMAGE+"@"+d for d in children.values()], check=True, timeout=120)
    index = descriptor(final)
    check_index(json.loads(inspect(IMAGE+"@"+index, raw=True)), children)
    package_private()
    evidence = {"schema": 1, "status": "verified-web-pilot", "git_sha": sha,
                "image": IMAGE, "index_digest": index, "platform_digests": children,
                "run_id": run_id, "run_attempt": attempt, "visibility": "private",
                "production_deployment": False}
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        f.write("## Verified GHCR web candidate\n\n" + IMAGE + "@" + index + "\n\n"
                + "\x60\x60\x60json\n" + json.dumps(evidence, indent=2) + "\n\x60\x60\x60\n")
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("digest=" + index, file=output)
    print("Verified published index", index)
    print("VIP_WEB_RELEASE_EVIDENCE " + json.dumps(evidence, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "gate":
        gate()
    elif command == "package-before":
        package_private(allow_new=True)
    elif command == "package-after":
        package_private()
    elif command == "verify-push":
        verify_push(sys.argv[2], sys.argv[3])
    elif command == "assemble":
        assemble()
    else:
        raise SystemExit("Unknown command")
