"""Plan at most one complete GHCR publication. Deletion requires the exact index digest."""
import argparse
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
from urllib.parse import quote
from contextlib import nullcontext

import web_retention as retention

BASE = f"orgs/{retention.OWNER}/packages/container/{quote(retention.PACKAGE, safe='')}"


def live_plan():
    report, versions = retention.audit(for_cleanup=True)
    package = json.loads(retention.read("gh", "api", "--hostname", "github.com", BASE))
    if (package["visibility"] != "private" or package["name"] != retention.PACKAGE
            or package["repository"]["full_name"] != retention.REPO
            or not versions or package["version_count"] != len(versions)):
        raise ValueError("Package scope or inventory changed")
    return retention.select(report, versions, dt.datetime.now(dt.timezone.utc))


def execute(targets, expected, state):
    if not targets or not retention.DIGEST.fullmatch(expected) or targets[0]["digest"] != expected:
        raise ValueError("No matching reviewed index")
    if live_plan() != targets:
        raise ValueError("Plan changed")
    receipts = state / "web-retired"
    receipts.mkdir(mode=0o700, exist_ok=True)
    stem = targets[0]["tag"]
    journal = receipts / (stem + ".pending")
    with journal.open("x") as log:
        for target in targets:
            path = BASE + "/versions/" + str(target["id"])
            check = json.loads(retention.read("gh", "api", "--hostname", "github.com", path))
            if (check["name"] != target["digest"] or check["id"] != target["id"]
                    or check["metadata"]["container"]["tags"] != [target["tag"]]):
                raise ValueError("Version changed during cleanup")
            retention.read("gh", "api", "--hostname", "github.com", "--method", "DELETE", path)
            print(json.dumps(target), file=log, flush=True)
            os.fsync(log.fileno())
    journal.rename(receipts / (stem + ".jsonl"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", metavar="REVIEWED_INDEX_DIGEST")
    args = parser.parse_args()
    state = retention.STATE
    # A preview must not prevent the CD watcher from acquiring its lock.
    with ((state / "lock").open("r") if args.apply is not None else nullcontext()) as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any((state / "web-retired").glob("*.pending")):
            raise ValueError("Incomplete prior cleanup requires investigation")
        targets = live_plan()
        if args.apply is not None:
            execute(targets, args.apply, state)
        print(json.dumps(dict(dry_run=args.apply is None, versions=targets or [])))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit("Cleanup blocked: " + (str(error) if type(error) is ValueError else type(error).__name__))
