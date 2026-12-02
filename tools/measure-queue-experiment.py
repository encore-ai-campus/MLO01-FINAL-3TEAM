"""Run the local experiment through its internal API and emit the raw runs and medians."""
import argparse
import json
import sys
import time
from statistics import median
from urllib.request import Request, urlopen

from collector.experiment_data import SIZES, timeout_seconds

ROOT = "http://127.0.0.1:8080/runs"


def request(data=None):
    call = Request(ROOT, data=json.dumps(data).encode() if data else None,
                   headers={"Content-Type": "application/json"})
    with urlopen(call, timeout=10) as response:
        return json.load(response)


def measure(mode, count):
    run_id = request({"mode": mode, "count": count})["run_id"]
    print(f"{mode} {count}: {run_id}", file=sys.stderr, flush=True)
    deadline = time.monotonic() + timeout_seconds(count) + 30
    while time.monotonic() < deadline:
        run = next(row for row in request()["runs"] if row["run_id"] == run_id)
        if run["status"] not in ("queued", "running"):
            print(json.dumps(run, ensure_ascii=False), file=sys.stderr, flush=True)
            return run
        time.sleep(1)
    raise TimeoutError(run_id)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--sizes", type=int, choices=SIZES, nargs="+", default=[100, 1000])
    parser.add_argument("--modes", choices=("kafka", "postgres"), nargs="+", default=["kafka", "postgres"])
    args = parser.parse_args()
    runs = [measure(mode, count) for count in args.sizes for _ in range(args.repeats) for mode in args.modes]
    summary = {}
    for count in args.sizes:
        group = [run for run in runs if run["count"] == count and run["status"] == "done"]
        both_modes = {run["mode"] for run in group} == {"kafka", "postgres"}
        summary[str(count)] = {
            "same_output": len({run["metrics"]["digest"] for run in group}) == 1 if both_modes else None,
        }
        for mode in args.modes:
            metrics = [run["metrics"] for run in group if run["mode"] == mode]
            if metrics:
                summary[str(count)][mode] = {
                    "completed": len(metrics),
                    **{key: median(row[key] for row in metrics) for key in ("elapsed_s", "p95_ms", "silver_per_s")},
                }
    print(json.dumps({"runs": runs, "summary": summary}, ensure_ascii=False, indent=2))
    return 0 if all(run["status"] == "done" and run["metrics"]["silver"] == run["count"] for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
