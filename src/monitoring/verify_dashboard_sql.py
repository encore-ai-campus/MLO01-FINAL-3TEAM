"""Run dashboard SELECTs as the dedicated reader in an isolated/CI database."""
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).with_name("grafana") / "dashboards"
REPLACEMENTS = {
    "${ticket:sqlstring}": "'ALL'",
    "$__timeFrom()": "'2000-01-01T00:00:00Z'",
    "$__timeTo()": "'2100-01-01T00:00:00Z'",
    "${company:sqlstring}": "'00000000-0000-0000-0000-000000000000'",
    "${scope:sqlstring}": "'sentiment'",
    "${step:sqlstring}": "'capture'",
}


def check(query, dsn):
    for old, value in REPLACEMENTS.items():
        query = query.replace(old, value)
    subprocess.run(["psql", dsn, "-X", "-v", "ON_ERROR_STOP=1", "-q"],
                   input=("BEGIN READ ONLY; SET LOCAL ROLE voc_monitor_reader;\n" +
                          query.strip().rstrip(";") + ";\nROLLBACK;").encode(),
                   stdout=subprocess.DEVNULL, check=True, timeout=30)


def main():
    dsn = os.environ["DATABASE_URL"]
    total = 0
    for f in sorted(ROOT.glob("*.json")):
        d = json.loads(f.read_text())
        for panel in d["panels"] + [c for p in d["panels"] for c in p.get("panels", [])]:
            for t in panel.get("targets", []):
                if "rawSql" in t:
                    check(t["rawSql"], dsn)
                    total += 1
        for var in d["templating"]["list"]:
            if var["type"] == "query":
                check(var["query"], dsn)
                total += 1
    print("Grafana read-only SQL queries checked:", total)


if __name__ == "__main__":
    main()
