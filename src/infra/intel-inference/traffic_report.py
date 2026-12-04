"""Aggregate only live inquiry counts and latency in the classification worker."""

import argparse
import json
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


QUERY = """
WITH intel_jobs AS (
    SELECT j.request_id, j.state
      FROM voc.classification_job j
     WHERE j.company_id = %(company)s AND j.model_url = %(url)s
       AND j.analysis_kind = 'sentiment'
       AND j.queued_at >= now() - %(minutes)s * interval '1 minute'
       AND EXISTS (SELECT 1 FROM voc.bronze_message b WHERE b.event_id = j.event_id
                    AND b.origin IS DISTINCT FROM 'synthetic-canary'
                    AND b.context_json->>'synthetic' IS DISTINCT FROM 'true')
       AND EXISTS (SELECT 1 FROM voc.silver_message s WHERE s.event_id = j.event_id
                    AND s.schema_version = 4 AND s.message_kind = 'customer_inquiry')
), attempts AS (
    SELECT a.* FROM voc.classification_attempt a JOIN intel_jobs j USING (request_id)
)
SELECT
    (SELECT count(*) FROM intel_jobs) AS dispatched,
    (SELECT count(*) FROM intel_jobs WHERE state IN ('pending','running')) AS pending,
    count(*) FILTER (WHERE attempt_no=1 AND outcome='succeeded'
                      AND served_replica_set=ANY(%(replicas)s)) AS verified_intel,
    count(*) FILTER (WHERE attempt_no=1 AND outcome IN ('failed','expired')) AS unsuccessful_first,
    count(*) FILTER (WHERE attempt_no>1 AND outcome='succeeded') AS successful_retries,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY http_ms) FILTER (
        WHERE attempt_no=1 AND outcome='succeeded' AND served_replica_set=ANY(%(replicas)s)) AS intel_http_p95_ms
FROM attempts
"""


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--minutes", type=int, default=120)
    cli.add_argument(
        "--check-drained",
        action="store_true",
        help="Only report whether any assigned Intel work is still pending or running",
    )
    cli.add_argument(
        "--replica",
        action="append",
        default=[],
        help="Verified Intel ReplicaSet hash during the observation window; repeat per revision",
    )
    args = cli.parse_args()
    if not args.check_drained and not args.replica:
        cli.error("provide at least one verified Intel ReplicaSet")
    if args.minutes <= 0:
        cli.error("minutes must be positive")
    password = os.environ.get("PGPASSWORD_FILE")
    credentials = {"password": Path(password).read_text().strip()} if password else {}
    with psycopg.connect(
        os.environ["DATABASE_URL"],
        row_factory=dict_row,
        connect_timeout=5,
        **credentials,
    ) as db:
        db.execute("SET TRANSACTION READ ONLY")
        if args.check_drained:
            pending = db.execute(
                "SELECT EXISTS (SELECT 1 FROM voc.classification_job "
                "WHERE company_id=%s AND model_url=%s AND state IN ('pending','running')) AS pending",
                (
                    os.environ["DEMO_COMPANY_UUID"],
                    os.environ["VOC_INTEL_SENTIMENT_TRAEFIK_URL"].rstrip("/"),
                ),
            ).fetchone()["pending"]
            print(json.dumps({"drained": not pending}))
            return
        result = db.execute(
            QUERY,
            {
                "company": os.environ["DEMO_COMPANY_UUID"],
                "url": os.environ["VOC_INTEL_SENTIMENT_TRAEFIK_URL"].rstrip("/"),
                "minutes": args.minutes,
                "replicas": args.replica,
            },
        ).fetchone()
        print(json.dumps(result))


if __name__ == "__main__":
    main()
