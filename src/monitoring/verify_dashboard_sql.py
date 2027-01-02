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


def check(query, dsn, role):
    for name in ("env", "baseline_agent", "baseline_run", "target_agent", "target_run", "sample", "compare_sample", "outcome"):
        query = query.replace("${" + name + ":sqlstring}", "'NONE'")
    for old, value in REPLACEMENTS.items():
        query = query.replace(old, value)
    subprocess.run(["psql", dsn, "-X", "-v", "ON_ERROR_STOP=1", "-q"],
                   input=(f"BEGIN READ ONLY; SET LOCAL ROLE {role};\n" +
                          query.strip().rstrip(";") + ";\nROLLBACK;").encode(),
                   stdout=subprocess.DEVNULL, check=True, timeout=30)


def main():
    default = os.environ["DATABASE_URL"]
    total = 0
    for f in sorted(ROOT.glob("*.json")):
        d = json.loads(f.read_text())
        role = "vip_eval_grafana" if f.name == "agent-evaluation.json" else "voc_monitor_reader"
        dsn = os.getenv("EVALUATION_TEST_DSN", default) if role == "vip_eval_grafana" else default
        for panel in d["panels"] + [c for p in d["panels"] for c in p.get("panels", [])]:
            for t in panel.get("targets", []):
                if "rawSql" in t:
                    check(t["rawSql"], dsn, role)
                    total += 1
        for var in d["templating"]["list"]:
            if var["type"] == "query":
                check(var["query"], dsn, role)
                total += 1
    print("Grafana read-only SQL queries checked:", total)


if __name__ == "__main__":
    main()
