"""Read-only Mac audit of published web images. Never delete registry versions."""
import concurrent.futures
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import os

from ghcr_pilot import IMAGE, PACKAGE, OWNER, REPO, SHA, DIGEST, check_index
from urllib.parse import quote

KEEP = 5
DAYS = 14
STATE = Path.home() / ".local/share/voc-develop-cd"


def read(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=90)


def github(path):
    pages = json.loads(read("gh", "api", "--hostname", "github.com", "--paginate", "--slurp", path))
    if not pages:
        raise ValueError("No response")
    return pages


def stem_for(run):
    return f"sha-{run['head_sha']}-{int(run['id'])}-{int(run['run_attempt'])}"


def retired(run):
    # Only a completed, locally recorded cleanup can retire a workflow.
    stem = stem_for(run)
    if not SHA.fullmatch(run["head_sha"]):
        raise ValueError("Invalid revision")
    return (STATE / "web-retired" / (stem + ".jsonl")).is_file()


def published(run):
    sha = run["head_sha"]
    if not SHA.fullmatch(sha) or run["head_branch"] != "develop" or run["event"] != "push":
        raise ValueError("Unexpected workflow source")
    stem = stem_for(run)
    raw = read("docker", "buildx", "imagetools", "inspect", IMAGE + ":" + stem, "--raw")
    index = json.loads(raw)
    children = {m["platform"]["architecture"]: m["digest"] for m in index["manifests"]}
    if set(children) not in ({"amd64"}, {"amd64", "arm64"}) or not all(DIGEST.fullmatch(v) for v in children.values()):
        raise ValueError("Invalid platform manifests")
    check_index(index, children)
    digests = {stem: "sha256:" + hashlib.sha256(raw).hexdigest()}
    digests.update({stem + "-" + arch: digest for arch, digest in children.items()})
    return dict(sha=sha, updated=run["updated_at"], tags=digests)


def plan(records, current, pinned, versions, now):
    records = sorted(records, key=lambda r: r["updated"], reverse=True)
    if not any(r["sha"] == current and current in pinned and
               next(iter(r["tags"].values())) == pinned[current] for r in records):
        raise ValueError("Current deployment missing from publication evidence")
    tags = {}
    for r in records:
        tags.update(r["tags"])
    complete = (versions is not None and len(versions) == len(tags) and
                len(set(tags.values())) == len(tags) and
                {v["name"] for v in versions} == set(tags.values()) and
                all(len(v["metadata"]["container"]["tags"]) == 1 and
                    tags.get(v["metadata"]["container"]["tags"][0]) == v["name"] for v in versions))
    result = []
    for i, r in enumerate(records):
        reasons = []
        if r["sha"] in pinned or set(r["tags"].values()).intersection(pinned.values()):
            reasons.append("deployed-or-rollback")
        if i < KEEP:
            reasons.append("recent")
        if now - dt.datetime.fromisoformat(r["updated"].replace("Z", "+00:00")) < dt.timedelta(days=DAYS):
            reasons.append("age")
        if not complete:
            reasons.append("incomplete-inventory")
        result.append(dict(**r, decision="keep" if reasons else "review", reasons=reasons))
    return dict(read_only=True, inventory_complete=complete, current=current,
                checked_at=now.isoformat(), publications=result)


def select(report, versions, now):
    if not report["inventory_complete"] or not versions:
        raise ValueError("Incomplete inventory")
    review = [r for r in report["publications"] if r["decision"] == "review"]
    if not review:
        return None
    item = min(review, key=lambda r: r["updated"])
    if item["reasons"] or item["sha"] == report["current"]:
        raise ValueError("Protected publication")
    stem, = [t for t in item["tags"] if not t.endswith(("-amd64", "-arm64"))]
    ordered = [stem, stem + "-amd64"]
    if stem + "-arm64" in item["tags"]:
        ordered.append(stem + "-arm64")
    if set(ordered) != set(item["tags"]):
        raise ValueError("Incomplete publication")
    targets = []
    for tag in ordered:
        version, = [v for v in versions if v["name"] == item["tags"][tag]]
        if version["metadata"]["container"]["tags"] != [tag]:
            raise ValueError("Tag mismatch")
        if type(version["id"]) is not int or version["id"] <= 0:
            raise ValueError("Invalid version ID")
        created = dt.datetime.fromisoformat(version["created_at"].replace("Z", "+00:00"))
        if now - created < dt.timedelta(days=DAYS):
            raise ValueError("Newly created registry version")
        targets.append(dict(id=version["id"], digest=version["name"], tag=tag))
    if len({t["id"] for t in targets}) != len(ordered):
        raise ValueError("Ambiguous version IDs")
    return targets


def verify_services(current, refs):
    evidence = json.loads((STATE / "releases" / current / "web-deployment.json").read_text())
    expected = evidence["services"]
    actual = {}
    for service, image, image_id in refs:
        if image == evidence["image"] and image_id == evidence["image_id"]:
            actual[service] = actual.get(service, 0) + 1
    if not expected or actual != expected:
        raise ValueError("Live services differ from the verified deployment")


def audit(*, for_cleanup=False):
    current = (STATE / "deployed").read_text().strip()
    pinned = {}
    history = sorted((STATE / "releases").glob("*/web-deployment.json"),
                     key=lambda path: path.stat().st_mtime, reverse=True)
    for path in history[:3]:
        d = json.loads(path.read_text())
        sha, digest = d["git_sha"], d["image"].removeprefix(IMAGE + "@")
        if not d["verified"] or not DIGEST.fullmatch(digest) or sha != path.parent.name:
            raise ValueError("Invalid deployment evidence")
        pinned[sha] = digest
    running = read("docker", "ps", "--format", "{{.ID}}").decode().split()
    fmt = '{{index .Config.Labels "com.docker.compose.service"}}|{{.Config.Image}}|{{.Image}}'
    lines = read("docker", "inspect", "--format", fmt, *running).decode().splitlines()
    services = [line.split("|") for line in lines]
    verify_services(current, services)
    refs = [image for _, image, _ in services]
    if IMAGE + "@" + pinned[current] not in refs:
        raise ValueError("Running image differs from deployment evidence")
    for i, ref in enumerate(refs):
        if ref.startswith(IMAGE + ":"):
            raise ValueError("Running tagged web image requires manual review")
        if ref.startswith(IMAGE + "@"):
            pinned[f"running-{i}"] = ref.split("@")[1]
    pages = github(f"repos/{REPO}/actions/workflows/ghcr-web-pilot.yml/runs?branch=develop&event=push&per_page=100")
    runs = [r for page in pages for r in page["workflow_runs"]]
    if len(runs) != pages[0]["total_count"]:
        raise ValueError("Partial workflow history")
    busy = any(r["status"] != "completed" for r in runs)
    pending = any((STATE / "web-retired").glob("*.pending"))
    if for_cleanup and (busy or pending):
        raise ValueError("Publication or cleanup in progress")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        records = list(pool.map(published, [r for r in runs if r["conclusion"] == "success" and not retired(r)]))
    try:
        pages = github(f"orgs/{OWNER}/packages/container/{quote(PACKAGE, safe='')}/versions?per_page=100")
        versions = [v for page in pages for v in page]
    except subprocess.CalledProcessError:
        versions = None
    if (STATE / "deployed").read_text().strip() != current:
        raise ValueError("Deployment changed during audit")
    now = dt.datetime.now(dt.timezone.utc)
    report = plan(records, current, pinned, versions, now)
    blocked = busy or pending or not report["inventory_complete"]
    report["preview_blocked"] = blocked
    report["preview_versions"] = [] if blocked else (select(report, versions, now) or [])
    return (report, versions) if for_cleanup else report


if __name__ == "__main__":
    try:
        result = json.dumps(audit(), indent=2)
        if sys.argv[1:] == ["--save"]:
            with tempfile.NamedTemporaryFile(mode="w", dir=STATE, delete=False) as f:
                f.write(result + "\n")
            os.replace(f.name, STATE / "web-retention.json")
        elif len(sys.argv) == 1:
            print(result)
        else:
            sys.exit("Usage: web_retention.py [--save]")
    except Exception as error:
        sys.exit("Retention audit blocked: " + type(error).__name__)
