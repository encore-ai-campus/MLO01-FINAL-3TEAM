"""Measure bounded pairs of uploads in a disposable Linux container; use trusted fixtures only."""
import argparse
import hashlib
import json
import math
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path


def parse_one(path, mode, submitted):
    from apps.skills.policy.scripts.document import DocumentError

    started = time.monotonic()
    content = path.read_bytes()
    error = None
    try:
        if mode == "fresh":
            from apps.skills.policy.scripts.parse_policy import parse_policy
            sections = parse_policy(path.name, content)
        else:
            from apps.skills.policy.scripts.pdf_worker import extract
            sections = extract(content)
    except DocumentError as exc:
        sections = []
        error = str(exc)
    finished = time.monotonic()
    raw = json.dumps(sections, ensure_ascii=False, sort_keys=True).encode()
    return dict(file=path.name, pid=os.getpid(), seconds=finished-started, latency=finished-submitted,
                sha256=hashlib.sha256(raw).hexdigest(), sections=len(sections), error=error)


def trial(root, mode, workers):
    rows = []
    # Each burst of two arrives together. Include admission and model startup in latency.
    bursts = [("brief.pdf", "offset.pdf"), ("long.pdf", "brief.pdf"), ("offset.pdf", "long.pdf"),
              ("brief.pdf", "long.pdf"), ("offset.pdf", "brief.pdf")]
    started = time.monotonic()
    if mode == "warm":
        pool = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))
    else:
        pool = ThreadPoolExecutor(workers)
    with pool:
        for n, burst in enumerate(bursts):
            submitted = time.monotonic()
            jobs = [pool.submit(parse_one, root / f, mode, submitted) for f in burst]
            for job in jobs:
                rows.append(dict(burst=n+1, **job.result(timeout=120)))
    elapsed = time.monotonic() - started
    values = sorted(row["latency"] for row in rows)
    return dict(mode=mode, workers=workers, rows=rows, elapsed=elapsed,
                p95=values[math.ceil(0.95*len(values))-1], memory_peak_bytes=int(
                    Path("/sys/fs/cgroup/memory.peak").read_text()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("mode", choices=("warm", "fresh"))
    parser.add_argument("workers", type=int, choices=(1, 2))
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    args.result.write_text(json.dumps(trial(args.root, args.mode, args.workers), indent=2)+"\n")
