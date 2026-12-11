"""Evidence for adapter and ticket-load checks in the isolated Compose project."""
import json
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

from confluent_kafka import Consumer, KafkaException, TopicPartition
from psycopg.types.json import Jsonb

from .events import COMPANY, event_id
from .experiment_data import MAILBOX, fixtures, timeout_seconds
from .pipeline import BROKERS, producer
from .sources import discord_event, gmail_candidate
from .spool import Scope

LOAD_SOURCE = "voc-monitor-load"
TENANT = "a5d31737-0389-4ed1-991e-f2332dd61a19"
DOMAIN = "a5d31737-0389-4ed1-991e-f2332dd61a1a"
CHANNELS = {"discord": "a5d31737-0389-4ed1-991e-f2332dd61a1b", "gmail": "a5d31737-0389-4ed1-991e-f2332dd61a1c"}
RATES = (10, 100, 600)
DURATIONS = (5, 30, 60, 300)


class Busy(ValueError):
    pass


def guard(cn):
    cn.execute("SELECT pg_advisory_xact_lock(710515405)")
    if cn.execute("""
        SELECT 1 FROM voc.queue_experiment_run WHERE status IN ('queued','running')
        UNION ALL SELECT 1 FROM voc.monitor_load WHERE status IN ('queued','running','draining') LIMIT 1
    """).fetchone():
        raise Busy("다른 실험이 실행 중입니다.")


def initialize(cn):
    cn.execute("""
        CREATE TABLE IF NOT EXISTS voc.monitor_channel_trial (
            event_id uuid PRIMARY KEY, run_id uuid NOT NULL, channel text NOT NULL,
            envelope jsonb NOT NULL, attempts integer NOT NULL DEFAULT 0,
            last_duplicate boolean, created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE IF NOT EXISTS voc.monitor_load (
            run_id uuid PRIMARY KEY, rate integer NOT NULL, duration integer NOT NULL,
            status text NOT NULL DEFAULT 'queued', seeded integer NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            started_at timestamptz, checked_at timestamptz, finished_at timestamptz, error text
        );
        CREATE TABLE IF NOT EXISTS voc.monitor_load_input (
            event_id uuid PRIMARY KEY, run_id uuid NOT NULL REFERENCES voc.monitor_load,
            captured_at timestamptz NOT NULL
        );
        CREATE INDEX IF NOT EXISTS monitor_load_input_run ON voc.monitor_load_input(run_id);
        CREATE TABLE IF NOT EXISTS voc.monitor_ticket_commit (
            event_id uuid PRIMARY KEY, saved_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE OR REPLACE FUNCTION voc.monitor_mark_ticket() RETURNS trigger LANGUAGE plpgsql AS $body$
        BEGIN
            INSERT INTO voc.monitor_ticket_commit(event_id) VALUES (NEW.source_event_id) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $body$;
    """)
    if not cn.execute("SELECT 1 FROM pg_trigger WHERE tgrelid='public.ticket'::regclass AND tgname='monitor_mark_ticket'").fetchone():
        cn.execute("""
            CREATE TRIGGER monitor_mark_ticket AFTER INSERT ON public.ticket FOR EACH ROW
            WHEN (NEW.company_id='a5d31737-0389-4ed1-991e-f2332dd61a19'::uuid)
            EXECUTE FUNCTION voc.monitor_mark_ticket()
        """)


def ticket_routes(cn):
    cn.execute("INSERT INTO public.domain(domain_id,name) VALUES (%s,'수집 부하 실험') ON CONFLICT DO NOTHING", (DOMAIN,))
    cn.execute("""
        INSERT INTO public.company(company_id,name,email_domain,domain_id)
        VALUES (%s,'수집 부하 실험','load-monitor.example.test',%s) ON CONFLICT DO NOTHING
    """, (TENANT, DOMAIN))
    for channel, connection, room in (("discord", "555", "444"), ("gmail", MAILBOX, "")):
        cn.execute("""
            INSERT INTO public.channel(channel_id,company_id,name,type) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
        """, (CHANNELS[channel], TENANT, channel, channel))
        cn.execute("""
            INSERT INTO voc.ticket_source_connection
                (source_company_id,source_channel_type,source_connection_id,source_channel_id,
                 company_id,channel_id,auto_customer_start_at)
            VALUES (%s,%s,%s,%s,%s,%s,clock_timestamp()) ON CONFLICT DO NOTHING
        """, (LOAD_SOURCE, channel, connection, room, TENANT, CHANNELS[channel]))


def adapter_sample(spool, channel, run_id):
    slot = int(channel == "gmail")
    event = next(fixtures(run_id, 2, start=slot, stop=slot + 1))
    raw = event["raw"]
    if channel == "discord":
        scope = Scope(COMPANY, channel, "555", "444")
        return discord_event(raw["d"], raw, "discord_gateway", scope, False, "실험 문의")
    # A recorded-shaped response exercises the real Gmail candidate and duplicate gate offline.
    response = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: raw)
    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    candidate, _ = gmail_candidate(session, spool, MAILBOX, "VOC", raw["id"])
    return candidate


def channel_start(cn, spool, data):
    channel = data.get("channel")
    if channel not in CHANNELS:
        raise ValueError("Gmail 또는 Discord를 선택해 주세요.")
    if data.get("action") == "replay":
        row = cn.execute("SELECT * FROM voc.monitor_channel_trial WHERE event_id=%s FOR UPDATE",
                         (UUID(str(data.get("id", ""))),)).fetchone()
        if row is None or row["channel"] != channel:
            raise ValueError("다시 수신할 실험 기록을 찾을 수 없습니다.")
        candidate = adapter_sample(spool, channel, row["run_id"])
        if candidate and candidate["event_id"] != str(row["event_id"]):
            raise ValueError("재수신 이벤트 ID가 최초 수신과 다릅니다.")
        saved = spool.stage(candidate) if candidate else False
        cn.execute("""
            UPDATE voc.monitor_channel_trial SET attempts=attempts+1,last_duplicate=%s WHERE event_id=%s
        """, (not saved, row["event_id"]))
        return str(row["event_id"])
    run_id = uuid4()
    candidate = adapter_sample(spool, channel, run_id)
    if candidate is None:
        raise ValueError("채널 어댑터가 합성 입력을 수락하지 않았습니다.")
    cn.execute("""
        INSERT INTO voc.monitor_channel_trial(event_id,run_id,channel,envelope)
        VALUES (%s,%s,%s,%s)
    """, (candidate["event_id"], run_id, channel, Jsonb(candidate)))
    if spool.stage(candidate):
        cn.execute("UPDATE voc.monitor_channel_trial SET attempts=1 WHERE event_id=%s", (candidate["event_id"],))
    return candidate["event_id"]


def fields(envelope):
    raw = envelope["raw"]
    if envelope["channel"] == "discord":
        raw = raw["d"]
        stamp, body, channel_meta = raw.get("timestamp"), raw.get("content"), raw.get("channel_id")
        try:
            time_valid = datetime.fromisoformat(stamp).tzinfo is not None
        except (TypeError, ValueError):
            time_valid = False
    else:
        stamp, channel_meta = raw.get("internalDate"), envelope["connection_id"]
        encoded = raw.get("payload", {}).get("body", {}).get("data", "")
        try:
            body = b64decode(encoded, altchars=b"-_", validate=True).decode()
            time_valid = isinstance(stamp, str) and stamp.isdigit()
        except (TypeError, ValueError):
            body, time_valid = "", False
    ident = raw.get("id")
    return [
        ("원본 ID", ident, bool(ident) and ident == envelope["source_message_id"]),
        ("채널", channel_meta, bool(channel_meta)),
        ("원본 시각", stamp, time_valid),
        ("본문", body, bool(body and body.strip())),
    ]


def broker_event(delivery, ident):
    consumer = Consumer({"bootstrap.servers": BROKERS, "group.id": "voc-local-validation",
                         "enable.auto.commit": False, "enable.auto.offset.store": False,
                         "socket.timeout.ms": 1800, "log_level": 0})
    try:
        consumer.assign([TopicPartition(delivery["topic"], delivery["partition_id"], delivery["kafka_offset"])])
        msg = consumer.poll(1.8)
        if msg and not msg.error() and msg.offset() == delivery["kafka_offset"]:
            obj = json.loads(msg.value())
            if obj.get("event_id") == ident:
                return obj
    except (KafkaException, ValueError, TypeError):
        pass
    finally:
        consumer.close()
    return None


def channel_report(cn, spool, ident):
    predicate = "WHERE event_id=%s" if ident else ""
    trial = cn.execute(f"SELECT * FROM voc.monitor_channel_trial {predicate} ORDER BY created_at DESC LIMIT 1",
                       (UUID(ident),) if ident else ()).fetchone()
    if not trial:
        return {}
    envelope, ident = trial["envelope"], str(trial["event_id"])
    delivery = cn.execute("""
        SELECT topic,partition_id,kafka_offset,recorded_at::text FROM voc.event_delivery
        WHERE event_id=%s AND topic=%s ORDER BY kafka_offset LIMIT 1
    """, (ident, "voc.raw." + trial["channel"])).fetchone()
    record = broker_event(delivery, ident) if delivery else None
    with spool.connect() as db:
        capture = db.execute("SELECT published_at FROM capture_outbox WHERE event_id=?", (ident,)).fetchone()
    return {"id": ident, "channel": trial["channel"], "attempts": trial["attempts"],
            "duplicate": trial["last_duplicate"], "capture": int(capture is not None),
            "published_at": capture[0] if capture else None, "delivery": delivery,
            "source": envelope["raw"], "broker": record, "fields": fields(envelope)}


def load_start(cn, data):
    rate, duration = data.get("rate"), data.get("duration")
    if type(rate) is not int or type(duration) is not int or rate not in RATES or duration not in DURATIONS:
        raise ValueError("입력률과 시간을 확인해 주세요.")
    ticket_routes(cn)
    run_id = uuid4()
    cn.execute("INSERT INTO voc.monitor_load(run_id,rate,duration) VALUES (%s,%s,%s)", (run_id, rate, duration))
    return str(run_id)


def load_sample(run, start, stop):
    for event in fixtures(run["run_id"], run["rate"] * run["duration"], start=start, stop=stop):
        event["company_id"] = LOAD_SOURCE
        event["event_id"] = event_id(LOAD_SOURCE, event["channel"], event["connection_id"], event["source_message_id"])
        if event["channel"] == "discord":
            event["context"]["channel_id"] = event["raw"]["d"]["channel_id"]
        yield event


def advance_load(cn, spool, kafka_ready):
    run = cn.execute("SELECT * FROM voc.monitor_load WHERE status IN ('queued','running','draining') LIMIT 1").fetchone()
    if run is None:
        return
    now = datetime.now(timezone.utc)
    if run["status"] == "queued":
        status = "running" if kafka_ready() else "failed"
        cn.execute("""
            UPDATE voc.monitor_load SET status=%s, started_at=clock_timestamp(),
                error=CASE WHEN %s='failed' THEN 'Kafka Flink 작업이 준비되지 않았습니다.' END,
                finished_at=CASE WHEN %s='failed' THEN clock_timestamp() END WHERE run_id=%s
        """, (status, status, status, run["run_id"]))
        return
    elapsed = (now - run["started_at"]).total_seconds()
    total = run["rate"] * run["duration"]
    if run["status"] == "running":
        target = min(total, int(elapsed * run["rate"]), run["seeded"] + 500)
        if target > run["seeded"]:
            batch = list(load_sample(run, run["seeded"], target))
            spool.stage_many(batch)
            ids = [row["event_id"] for row in batch]
            with spool.connect() as db:
                times = dict(db.execute("SELECT event_id,captured_at FROM capture_outbox WHERE event_id IN (" +
                                        ",".join("?" for _ in ids) + ")", ids))
            with cn.transaction():
                cn.execute("""
                    INSERT INTO voc.monitor_load_input(event_id,run_id,captured_at)
                    SELECT id,%s,received FROM unnest(%s::uuid[],%s::timestamptz[]) AS b(id,received)
                    ON CONFLICT DO NOTHING
                """, (run["run_id"], ids, [times[ident] for ident in ids]))
                cn.execute("UPDATE voc.monitor_load SET seeded=%s WHERE run_id=%s", (target, run["run_id"]))
        if elapsed >= run["duration"]:
            cn.execute("UPDATE voc.monitor_load SET status='draining' WHERE run_id=%s", (run["run_id"],))
        return
    if run["checked_at"] and now - run["checked_at"] < timedelta(seconds=5):
        return
    stored = cn.execute("""
        SELECT count(*) AS n FROM voc.monitor_load_input JOIN voc.monitor_ticket_commit USING (event_id) WHERE run_id=%s
    """, (run["run_id"],)).fetchone()["n"]
    status = "done" if stored == run["seeded"] else (
        "timeout" if elapsed > run["duration"] + timeout_seconds(total) else "draining")
    cn.execute("""
        UPDATE voc.monitor_load SET status=%s,checked_at=clock_timestamp(),
            finished_at=CASE WHEN %s IN ('done','timeout') THEN clock_timestamp() END WHERE run_id=%s
    """, (status, status, run["run_id"]))


def load_report(cn, ident):
    history = cn.execute("""
        SELECT run_id::text,rate,duration,status FROM voc.monitor_load ORDER BY created_at DESC LIMIT 20
    """).fetchall()
    if not ident:
        ident = history[0]["run_id"] if history else None
    run = cn.execute("SELECT * FROM voc.monitor_load WHERE run_id=%s", (UUID(ident),)).fetchone() if ident else None
    if not run or run["started_at"] is None:
        return {"history": history, "run": run and {"run_id": ident, "status": run["status"]}}
    end = run["finished_at"] or datetime.now(timezone.utc)
    seconds = max(1, int((end - run["started_at"]).total_seconds()) + 1)
    width = max(1, (seconds + 299) // 300)
    rows = cn.execute("""
        WITH input AS MATERIALIZED (
            SELECT event_id,captured_at FROM voc.monitor_load_input WHERE run_id=%s
        ), points AS (
            SELECT 'input' AS stage,captured_at AS moment FROM input
            UNION ALL SELECT 'kafka',first_seen FROM input JOIN LATERAL (
                SELECT min(recorded_at) AS first_seen FROM voc.event_delivery
                WHERE event_id=input.event_id AND topic IN ('voc.raw.discord','voc.raw.gmail') AND NOT duplicate
            ) ack ON first_seen IS NOT NULL
            UNION ALL SELECT 'ticket',saved_at FROM input JOIN voc.monitor_ticket_commit USING(event_id)
        )
        SELECT stage, floor(extract(epoch FROM (moment-%s))/%s)::int AS bucket,
            count(*) AS n, count(*) FILTER (WHERE moment >= %s AND moment < %s) AS in_window
        FROM points GROUP BY 1,2 ORDER BY 2,1
    """, (run["run_id"], run["started_at"], width, run["started_at"],
          run["started_at"] + timedelta(seconds=run["duration"]))).fetchall()
    total = {"input": 0, "kafka": 0, "ticket": 0}
    during = dict.fromkeys(total, 0)
    series = []
    for row in rows:
        total[row["stage"]] += row["n"]
        during[row["stage"]] += row["in_window"]
        if row["bucket"] >= 0:
            series.append([row["bucket"] * width, row["stage"], round(row["n"] / width, 3)])
    return {"history": history, "run": {"run_id": ident, "status": run["status"], "rate": run["rate"],
            "duration": run["duration"], "error": run["error"], "width": width, "total": total, "during": during, "series": series}}



PROCESSING_SCOPE = """
    SELECT event_id FROM voc.monitor_channel_trial
    UNION ALL SELECT event_id FROM voc.monitor_load_input
"""


def processing_report(cn, ident):
    samples = cn.execute("""
        SELECT event_id::text AS id,channel FROM voc.monitor_channel_trial ORDER BY created_at DESC LIMIT 15
    """).fetchall()
    if not ident and samples:
        ident = samples[0]["id"]
    result = {"samples": samples, "event": None}
    if not ident:
        return result
    row = cn.execute(f"""
        WITH inputs AS ({PROCESSING_SCOPE})
        SELECT i.event_id::text AS id,b.source_channel_type AS channel,
               to_jsonb(b) AS bronze,to_jsonb(s) AS silver,t.ticket_number,
               o.published_at::text AS request_at,
               (SELECT count(*) FROM public.ticket_event e JOIN public.event_type ty USING(event_type_id)
                WHERE e.ticket_id=t.ticket_id AND ty.code='assigned') AS assignment_count
        FROM inputs i LEFT JOIN voc.bronze_message b USING(event_id)
        LEFT JOIN voc.standardize_outbox o ON o.event_id=i.event_id AND o.target_schema_version=4
        LEFT JOIN voc.silver_message s ON s.event_id=i.event_id AND s.schema_version=4
        LEFT JOIN public.ticket t ON t.source_event_id=i.event_id
        WHERE i.event_id=%s
    """, (UUID(ident),)).fetchone()
    if not row:
        raise ValueError("실험용 이벤트를 찾을 수 없습니다.")
    row["deliveries"] = cn.execute("""
        SELECT topic,partition_id,kafka_offset,duplicate,recorded_at::text
        FROM voc.event_delivery WHERE event_id=%s ORDER BY recorded_at DESC LIMIT 30
    """, (ident,)).fetchall()
    row["counts"] = cn.execute("""
        SELECT count(*) AS kafka,
          count(*) FILTER (WHERE topic IN ('voc.raw.gmail','voc.raw.discord')) AS raw_observed,
          count(*) FILTER (WHERE topic='voc.standardize.request.v4') AS request_observed,
          count(*) FILTER (WHERE duplicate AND topic IN ('voc.raw.gmail','voc.raw.discord')) AS raw_duplicates,
          count(*) FILTER (WHERE duplicate AND topic='voc.standardized.v4') AS silver_duplicates
        FROM voc.event_delivery WHERE event_id=%s
    """, (ident,)).fetchone()
    row["reviews"] = cn.execute("""
        SELECT reason,topic,recorded_at::text FROM voc.review_event WHERE event_id=%s
        ORDER BY recorded_at DESC LIMIT 15
    """, (ident,)).fetchall()
    if row["bronze"]:
        b = row["bronze"]
        row["source_fields"] = fields({"raw":b["raw_payload_json"], "channel":b["source_channel_type"],
                                       "source_message_id":b["source_message_id"],
                                       "connection_id":b["source_connection_id"]})
    row["can_replay"] = bool(row["counts"]["raw_observed"])
    row["can_replay_flink"] = bool(row["counts"]["request_observed"])
    result["event"] = row
    return result


def processing_quality(cn):
    summary = cn.execute(f"""
        WITH inputs AS MATERIALIZED ({PROCESSING_SCOPE}),
        reviews AS (SELECT DISTINCT event_id FROM voc.review_event WHERE schema_version=4)
        SELECT count(*) AS captured,count(b.event_id) AS bronze,count(s.event_id) AS silver,
               count(r.event_id) FILTER (WHERE s.event_id IS NULL) AS review,
               count(i.event_id) FILTER (WHERE s.event_id IS NULL AND r.event_id IS NULL) AS pending,
               count(p.event_id) AS projection_issues
        FROM inputs i LEFT JOIN voc.bronze_message b USING(event_id)
        LEFT JOIN voc.silver_message s ON s.event_id=i.event_id AND s.schema_version=4
        LEFT JOIN reviews r ON r.event_id=i.event_id::text
        LEFT JOIN voc.ticket_projection_issue p ON p.event_id=i.event_id
    """).fetchone()
    reasons = cn.execute(f"""
        WITH inputs AS MATERIALIZED ({PROCESSING_SCOPE}),
        reasons AS (
            SELECT DISTINCT i.event_id,'정제 검토' AS stage,r.reason
            FROM inputs i JOIN voc.review_event r ON r.event_id=i.event_id::text WHERE r.schema_version=4
            UNION ALL
            SELECT i.event_id,'티켓 투영 보류',p.reason FROM inputs i JOIN voc.ticket_projection_issue p USING(event_id)
        )
        SELECT stage,reason,count(*) AS total,min(event_id::text) AS example_id
        FROM reasons GROUP BY stage,reason ORDER BY total DESC,stage,reason LIMIT 30
    """).fetchall()
    return {"summary": summary, "reasons": reasons}


def replay_processing(cn, data):
    ident = str(UUID(str(data.get("id", ""))))
    kind = data.get("kind", "raw")
    if kind not in ("raw", "flink"):
        raise ValueError("재전송 단계를 확인해 주세요.")
    topics = ["voc.raw.gmail", "voc.raw.discord"] if kind == "raw" else ["voc.standardize.request.v4"]
    delivery = cn.execute(f"""
        WITH inputs AS ({PROCESSING_SCOPE})
        SELECT topic,partition_id,kafka_offset FROM voc.event_delivery JOIN inputs USING(event_id)
        WHERE event_id=%s AND topic=ANY(%s) ORDER BY kafka_offset DESC LIMIT 1
    """, (ident, topics)).fetchone()
    if not delivery:
        raise ValueError("선택한 단계의 Kafka 기록을 찾을 수 없습니다.")
    envelope = broker_event(delivery, ident)
    if envelope is None:
        raise ValueError("기존 Kafka 레코드를 읽을 수 없습니다.")
    kafka = producer()
    confirmed = []
    kafka.produce(delivery["topic"], key=ident, value=json.dumps(envelope, ensure_ascii=False).encode(),
                  on_delivery=lambda error, message: confirmed.append((error, message)))
    kafka.flush(1.8)
    if not confirmed or confirmed[0][0]:
        raise ValueError("재전송 발행 확인을 받지 못했습니다. Kafka 관측 기록을 조회해 주세요.")
    message = confirmed[0][1]
    return {"id": ident, "topic": message.topic(), "partition": message.partition(), "offset": message.offset()}
