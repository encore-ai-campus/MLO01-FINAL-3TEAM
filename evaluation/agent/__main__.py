"""Manual evaluation CLI."""
import argparse
import json
import sys
from uuid import UUID

from evaluation.agent.src.dataset import SCENARIOS, load_dataset
from evaluation.agent.src.runner.runner import CheckError, retry, run, summary
from evaluation.agent.src.runner.services import live
from evaluation.agent.src.runner.regrade import regrade


def main(argv=None, *, connect=live):
    parser = argparse.ArgumentParser(prog="python -m evaluation.agent", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    selection = commands.add_parser("run", allow_abbrev=False).add_mutually_exclusive_group()
    selection.add_argument("--case")
    selection.add_argument("--scenario", choices=SCENARIOS)
    commands.add_parser("retry-judge", allow_abbrev=False).add_argument("--run-id", required=True, type=UUID)
    commands.add_parser("regrade", allow_abbrev=False).add_argument("--run-id", required=True, type=UUID)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            data = load_dataset()
            if args.case is not None and args.case not in {c.case_id for c in data.cases}:
                parser.error("unknown case")
        with connect() as (store, services):
            if args.command == "run":
                key = run(store, data, services, case_id=args.case, scenario=args.scenario)
            elif args.command == "regrade":
                key = regrade(store, args.run_id, load_dataset(), services)
            else:
                key = retry(store, args.run_id, services)
            report = summary(store.db, key)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
        return 0 if report["status"] == "COMPLETED" else 1
    except CheckError as exc:
        print(f"check failed: {exc}", file=sys.stderr)
    except Exception as exc:
        print(f"evaluation failed: {type(exc).__name__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
