"""Poll develop push runs and publish bounded metrics to local Prometheus."""
import datetime
import json
import os
from pathlib import Path
import struct
import subprocess
import time
import urllib.request

ROOT = "repos/encore-ai-campus/MLO01-FINAL-3TEAM/actions"
WORKFLOWS = {"ci": "develop-local.yml", "ghcr": "ghcr-web-pilot.yml"}
FAILURES = {"failure", "timed_out", "startup_failure", "action_required"}
STATE = Path.home() / ".local/share/voc-develop-cd"


def fetch(path):
    token = STATE / "github-read-token"
    if token.stat().st_mode & 0o077:
        raise PermissionError("Deployment credential must be private")
    env = dict(os.environ, GH_TOKEN=token.read_text().strip(), GH_PROMPT_DISABLED="1")
    return json.loads(subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", ROOT + path],
        env=env, timeout=25, stderr=subprocess.DEVNULL))


def seconds(stamp):
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def summarize(runs):
    completed = [r for r in runs if r["status"] == "completed"
                 and r["conclusion"] in FAILURES | {"success"}]
    failures = sum(r["conclusion"] in FAILURES for r in completed)
    result = {"runs": len(completed), "failures": failures,
              "pending": sum(r["status"] != "completed" for r in runs)}
    if completed:
        last = completed[0]
        result.update(last_success=int(last["conclusion"] == "success"),
                      last_duration_seconds=seconds(last["updated_at"]) - seconds(last["run_started_at"]),
                      last_end_seconds=seconds(last["updated_at"]),
                      failure_ratio=failures / len(completed))
    return result


def collect():
    rows = []
    for name, workflow in WORKFLOWS.items():
        runs = fetch(f"/workflows/{workflow}/runs?branch=develop&event=push&per_page=30")["workflow_runs"]
        for key, value in summarize(runs).items():
            rows.append((key, "workflow", name, value))
        if name == "ghcr":
            last = next((r for r in runs if r["conclusion"] == "success"), None)
            if last:
                jobs = fetch(f"/runs/{int(last['id'])}/jobs?filter=all&per_page=100")["jobs"]
                for arch in ("amd64", "arm64"):
                    job = max((j for j in jobs if j["name"] == f"publish-{arch} / publish"
                               and j["conclusion"] == "success"), key=lambda j: j["completed_at"])
                    duration = seconds(job["completed_at"]) - seconds(job["started_at"])
                    rows.append(("build_publish_seconds", "arch", arch, duration))
    return rows


# Remote Write v1. Each batch fits a single literal Snappy block.
def varint(n):
    if n < 0:
        raise ValueError("Expected unsigned integer")
    out = bytearray()
    while n >= 128:
        out.append(128 | (n & 127))
        n >>= 7
    return bytes(out) + bytes([n])


def field(tag, data):
    return varint(tag * 8 + 2) + varint(len(data)) + data


def encode(rows, timestamp):
    batch = bytearray()
    for metric, key, label, value in rows:
        labels = {"__name__": "voc_actions_" + metric, key: label}
        series = b"".join(field(1, field(1, k.encode()) + field(2, v.encode()))
                          for k, v in sorted(labels.items()))
        sample = bytes([9]) + struct.pack("<d", value) + bytes([16]) + varint(timestamp)
        batch.extend(field(1, series + field(2, sample)))
    n = len(batch)
    if not 0 < n <= 65536:
        raise ValueError("Invalid batch size")
    header = bytes([(n-1)*4]) if n <= 60 else bytes([244]) + struct.pack("<H", n-1)
    return varint(n) + header + batch


def main():
    try:
        rows = collect()
    except Exception as exc:
        print("Collection failed", type(exc).__name__, flush=True)
        rows = []
    ok = int(bool(rows))
    rows.append(("collector_up", "job", "develop", ok))
    req = urllib.request.Request("http://127.0.0.1:19090/api/v1/write",
        data=encode(rows, int(time.time()*1000)),
        headers={"Content-Encoding": "snappy", "Content-Type": "application/x-protobuf",
                 "X-Prometheus-Remote-Write-Version": "0.1.0"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=8) as res:
        print("Prometheus", res.status, "samples", len(rows), flush=True)
    return 1-ok


if __name__ == "__main__":
    raise SystemExit(main())
