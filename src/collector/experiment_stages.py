"""Derive per-event intervals from stored markers for one completed comparison run."""
from datetime import datetime
from math import ceil

KAFKA_STAGES = (
    ("SQLite 등록 → Kafka 발행 ACK", "captured_at", "published_at"),
    ("Kafka 원문 기록 → 소비 시작", "raw_broker", "raw_poll"),
    ("원문 소비 시작 → Bronze 저장", "raw_poll", "bronze"),
    ("SQLite 등록 → Bronze 저장 (합계)", "captured_at", "bronze"),
    ("Bronze 저장 → 정제 요청 Kafka 기록", "bronze", "request_broker"),
    ("정제 요청 Kafka 기록 → Flink 결과 Kafka 기록", "request_broker", "result_broker"),
    ("Flink 결과 Kafka 기록 → 소비 시작", "result_broker", "result_poll"),
    ("정제 결과 소비 시작 → Silver 저장", "result_poll", "silver"),
    ("정제 요청 릴레이 기록 → Silver 저장 (합계)", "requested", "silver"),
)
POSTGRES_STAGES = (
    ("SQLite 등록 → 직접 적재 시작", "captured_at", "ingest_start"),
    ("직접 적재 시작 → Bronze·대기열 등록", "ingest_start", "bronze"),
    ("SQLite 등록 → Bronze·대기열 등록 (합계)", "captured_at", "bronze"),
    ("대기열 등록 → Flink 선점", "bronze", "claimed"),
    ("Flink 선점 → 정제 결과 등록", "claimed", "result"),
    ("정제 결과 등록 → Silver 적재 시작", "result", "save_start"),
    ("Silver 적재 시작 → Silver 저장", "save_start", "silver"),
    ("대기열 등록 → Silver 저장 (합계)", "bronze", "silver"),
)

KAFKA_POINTS = """
    SELECT event_id::text AS id, min(recorded_at) FILTER (WHERE topic IN ('voc.raw.gmail','voc.raw.discord')) AS bronze,
           min(broker_at) FILTER (WHERE topic IN ('voc.raw.gmail','voc.raw.discord')) AS raw_broker,
           min(polled_at) FILTER (WHERE topic IN ('voc.raw.gmail','voc.raw.discord')) AS raw_poll,
           min(broker_at) FILTER (WHERE topic='voc.standardize.request.v4') AS request_broker,
           min(broker_at) FILTER (WHERE topic='voc.standardized.v4') AS result_broker,
           min(polled_at) FILTER (WHERE topic='voc.standardized.v4') AS result_poll,
           min(recorded_at) FILTER (WHERE topic='voc.standardized.v4') AS silver
    FROM voc.event_delivery
    WHERE event_id=ANY(%s::uuid[]) AND recorded_at<=%s AND NOT duplicate
    GROUP BY event_id
"""
POSTGRES_POINTS = """
    SELECT event_id::text AS id, queue_ingest_started_at AS ingest_start,
           coalesce(queue_bronze_saved_at, queued_at) AS bronze, queue_claimed_at AS claimed,
           queue_result_at AS result, queue_save_started_at AS save_start, queue_completed_at AS silver
    FROM voc.standardize_outbox
    WHERE event_id=ANY(%s::uuid[]) AND target_schema_version=4 AND queued_at<=%s
"""


def report(cn, spool, run, ids):
    mode = run["mode"]
    stages = KAFKA_STAGES if mode == "kafka" else POSTGRES_STAGES
    durations = [[] for _ in stages]
    first_starts = [None] * len(stages)
    last_ends = [None] * len(stages)
    cutoff = run["finished_at"]
    with spool.connect() as sqlite:
        for start in range(0, len(ids), 500):
            batch = ids[start:start+500]
            markers = ",".join("?" for _ in batch)
            capture = sqlite.execute(
                f"SELECT event_id,captured_at,published_at FROM capture_outbox WHERE event_id IN ({markers})", batch)
            points = {row["id"]: row for row in cn.execute(
                KAFKA_POINTS if mode == "kafka" else POSTGRES_POINTS, (batch, cutoff))}
            if mode == "kafka":
                for row in cn.execute("""
                    SELECT event_id::text AS id,published_at AS requested FROM voc.standardize_outbox
                    WHERE event_id=ANY(%s::uuid[]) AND target_schema_version=4 AND published_at<=%s
                """, (batch, cutoff)):
                    points.setdefault(row["id"], {}).update(row)
            for ident, captured, published in capture:
                times = points.get(ident, {})
                times["captured_at"] = datetime.fromisoformat(captured)
                if published:
                    times["published_at"] = datetime.fromisoformat(published)
                for i, (_, source, dest) in enumerate(stages):
                    begin, end = times.get(source), times.get(dest)
                    if begin is None or end is None or begin > end or end > cutoff:
                        continue
                    durations[i].append((end - begin).total_seconds())
                    first_starts[i] = min(first_starts[i], begin) if first_starts[i] else begin
                    last_ends[i] = max(last_ends[i], end) if last_ends[i] else end
    results = []
    for (name, _, _), values, start, end in zip(stages, durations, first_starts, last_ends, strict=True):
        count = len(values)
        window = (end - start).total_seconds() if count else None
        values.sort()
        results.append({"name":name, "samples":count,
                        "avg_ms":round(sum(values) * 1000 / count, 2) if count else None,
                        "p95_ms":round(values[ceil(count * .95) - 1] * 1000, 2) if count else None,
                        "per_s":round(count / window, 3) if window else None})
    return {"run_id":str(run["run_id"]), "mode":mode, "count":run["count"], "stages":results}
