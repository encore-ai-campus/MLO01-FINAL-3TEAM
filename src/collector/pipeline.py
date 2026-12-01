import json
import os
import time
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from confluent_kafka import Consumer, KafkaError, KafkaException, Producer
from confluent_kafka.admin import AdminClient, AlterConfigOpType, ConfigEntry, ConfigResource, NewTopic, ResourceType

from .events import (
    COMPANY, DISCORD_CHANNEL, ROOT, TEAM_DISCORD_CHANNEL, TEAM_DISCORD_GUILD, TEAM_FORM_CATEGORIES,
    archive_path, atomic_json, event_id, source_body_changed, team_category_file,
)
from .spool import CaptureStore
from .silver import REQUEST_ROWS, VERSION, SilverError, known_root, store_silver

BROKERS = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
RAW = ("voc.raw.discord", "voc.raw.gmail")
REQUEST = "voc.standardize.request.v4"
STANDARD = "voc.standardized.v4"
REVIEW = "voc.standardize.review.v4"
MAX_BYTES = 64 * 1024 * 1024


def db():
    return psycopg.connect(os.environ.get("DATABASE_URL", "postgresql://voc@postgres/voc"),
                           password=Path("/run/secrets/postgres_password").read_text().strip(),
                           row_factory=dict_row, autocommit=True)


def init():
    with db() as cn, cn.transaction():
        manifest = Path(__file__).with_name("schema-order.txt")
        for script in manifest.read_text(encoding="utf-8").splitlines():
            cn.execute((manifest.parent.parent / script).read_text(encoding="utf-8"))
    admin = AdminClient({"bootstrap.servers": BROKERS})
    topics = (*RAW, REQUEST, STANDARD, REVIEW)
    jobs = admin.create_topics([NewTopic(topic, 1, 1, config={"max.message.bytes": str(MAX_BYTES)})
                                for topic in topics])
    existing = []
    for topic, job in jobs.items():
        try:
            job.result()
        except KafkaException as exc:
            if exc.args[0].code() != KafkaError.TOPIC_ALREADY_EXISTS:
                raise
            limit = ConfigEntry("max.message.bytes", str(MAX_BYTES), incremental_operation=AlterConfigOpType.SET)
            existing.append(ConfigResource(ResourceType.TOPIC, topic, incremental_configs=[limit]))
    if existing:
        for change in admin.incremental_alter_configs(existing).values():
            change.result()
    print("PostgreSQL schema and Kafka topics ready", flush=True)


def producer():
    return Producer({"bootstrap.servers":BROKERS, "enable.idempotence":True, "acks":"all",
                     "message.max.bytes":MAX_BYTES, "delivery.timeout.ms":20000})


def send(kafka, topic, key, value):
    delivered = []
    kafka.produce(topic, key=key, value=json.dumps(value,ensure_ascii=False,separators=(",",":")).encode(),
                  on_delivery=lambda error, _: delivered.append(error))
    kafka.flush(25)
    if not delivered or delivered[0]:
        raise RuntimeError(f"Kafka delivery failed: {topic}, {delivered}")


def migrate_capture():
    store = CaptureStore(ROOT)
    count = 0
    with db() as cn, cn.transaction(), cn.cursor(name="capture_migration") as cursor:
        cursor.execute("""SELECT event_id, source_company_id AS company_id, source_channel_type AS channel,
                                 source_connection_id AS connection_id, source_message_id,
                                 received_at FROM voc.bronze_message""")
        while rows := cursor.fetchmany(500):
            store.confirm_bronze(rows)
            count += len(rows)
    print(f"기존 Bronze 수신 확인 {count}건", flush=True)


def publish_next(store, root, kafka):
    event = store.pending()
    if event is None:
        return False
    atomic_json(archive_path(root, event), event["raw"])
    send(kafka, "voc.raw." + event["channel"], event["event_id"], event)
    store.published(event["event_id"])
    return True


def publish_spool():
    store = CaptureStore(ROOT)
    kafka = producer()
    while True:
        if not publish_next(store, ROOT, kafka):
            time.sleep(.5)


def publish_team_categories(cn):
    rows = cn.execute("""
        SELECT c.name, min(c.category_id::text) AS identifier
        FROM voc.ticket_source_connection src
        JOIN public.company org USING (company_id)
        JOIN public.category c ON c.domain_id=org.domain_id
        LEFT JOIN public.ticket_category_team_route r
          ON (r.company_id,r.domain_id,r.category_id)=(org.company_id,c.domain_id,c.category_id)
        WHERE (src.source_company_id,src.source_channel_type,src.source_connection_id,src.source_channel_id)
              =(%s,'discord',%s,%s) AND c.name=ANY(%s)
        GROUP BY c.name HAVING count(*)=1 AND count(r.team_id)=1
    """, (COMPANY, TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL, list(TEAM_FORM_CATEGORIES))).fetchall()
    choices = {row["name"]: row["identifier"] for row in rows}
    categories = {name: choices[name] for name in TEAM_FORM_CATEGORIES if name in choices}
    atomic_json(team_category_file(ROOT, COMPANY), {"updated": time.time(), "categories": categories}, replace=True)


def resolve_team_form_category(cn, event):
    context = event["context"]
    label = context.get("form_category_id")
    if ((event["channel"], event["connection_id"], context.get("form_parent"))
            != ("discord", TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL)
            or label not in TEAM_FORM_CATEGORIES):
        return context
    rows = cn.execute("""
        SELECT category.category_id::text AS identifier
        FROM voc.ticket_source_connection route
        JOIN public.company company USING (company_id)
        JOIN public.category category USING (domain_id)
        WHERE (route.source_company_id,route.source_channel_type,route.source_connection_id,route.source_channel_id)
              =(%s,'discord',%s,%s)
          AND category.name=%s
        LIMIT 2
        """, (event["company_id"], TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL, label)).fetchall()
    if len(rows) != 1:
        return context  # Existing projection records the missing or ambiguous form category.
    return {**context, "form_category_id": rows[0]["identifier"]}


def store_bronze(cn, topic, event):
    channel = event["channel"]
    fields = [event[k] for k in ("company_id","channel","connection_id","source_message_id")]
    if not all(isinstance(x,str) and x for x in fields) or channel not in ("discord","gmail"):
        raise ValueError("invalid source identity")
    if (topic != "voc.raw." + channel or event_id(*fields) != event["event_id"]
            or not isinstance(event["raw"], dict) or not isinstance(event["context"], dict)
            or not isinstance(event["origin"], str) or not isinstance(event["received_at"], str)):
        raise ValueError("invalid envelope")
    values = (event["event_id"], *fields, event["origin"], event["received_at"],
              Jsonb(resolve_team_form_category(cn, event)), Jsonb(event["raw"]))
    saved = cn.execute("""WITH saved AS (
        INSERT INTO voc.bronze_message
          (event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,origin,received_at,context_json,raw_payload_json)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (event_id) DO NOTHING RETURNING event_id)
        INSERT INTO voc.standardize_outbox(event_id, target_schema_version) SELECT event_id, 4 FROM saved""",values)
    if not saved.rowcount:
        first = cn.execute("SELECT raw_payload_json FROM voc.bronze_message WHERE event_id=%s", (event["event_id"],)).fetchone()
        if source_body_changed(channel, first["raw_payload_json"], event["raw"]):
            raise SilverError("source body differs from first Bronze record")
    return bool(saved.rowcount)


def relay(cn, kafka):
    with cn.transaction():
        row = cn.execute(REQUEST_ROWS + """ AND o.published_at IS NULL ORDER BY o.queued_at,o.event_id
                                            LIMIT 1 FOR UPDATE OF o SKIP LOCKED""").fetchone()
        if not row:
            return False
        row["known_conversation_root"] = known_root(cn, row)
        row["received_at"] = row["received_at"].isoformat()
        send(kafka, REQUEST, row["event_id"], row)
        cn.execute("UPDATE voc.standardize_outbox SET published_at=now() WHERE event_id=%s AND target_schema_version=%s",
                   (row["event_id"], VERSION))
        return True


def add_review(cn, msg, ident, reason):
    cn.execute("""INSERT INTO voc.review_event(topic,partition_id,kafka_offset,event_id,reason,schema_version)
                  VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
               (msg.topic(),msg.partition(),msg.offset(),ident,reason,VERSION))


def store_message(cn, msg):
    ident = None
    try:
        record = json.loads(msg.value())
        if not isinstance(record,dict):
            raise ValueError("invalid event JSON")
        candidate = record.get("event_id")
        if isinstance(candidate, str) and len(candidate) == 36:
            ident = str(UUID(candidate))
        with cn.transaction():
            stored = None
            body_version = None
            if msg.topic() in RAW:
                stored = store_bronze(cn,msg.topic(),record)
            elif msg.topic() == REVIEW:
                reason = record.get("error")
                if (record.keys() != {"event_id", "schema_version", "error"} or record["schema_version"] != VERSION
                        or not isinstance(reason, str) or not 0 < len(reason) <= 96):
                    raise SilverError("invalid v4 review record")
                add_review(cn, msg, ident, reason)
            elif msg.topic() == STANDARD:
                stored = store_silver(cn, record)
                body_version = record["body_version"]
            elif msg.topic() == REQUEST:
                version = record.get("body_version")
                if ident and type(version) is int and 0 < version <= 2147483647:
                    cn.execute("""
                        INSERT INTO voc.event_delivery(event_id,topic,partition_id,kafka_offset,body_version,duplicate)
                        SELECT event_id,%s,%s,%s,%s,false FROM voc.standardize_outbox
                        WHERE event_id=%s AND target_schema_version=4 AND body_version >= %s
                        ON CONFLICT DO NOTHING
                    """, (msg.topic(), msg.partition(), msg.offset(), version, ident, version))
            else:
                raise ValueError("unexpected topic")
            if stored is not None:
                cn.execute("""
                    INSERT INTO voc.event_delivery(event_id, topic, partition_id, kafka_offset, body_version, duplicate)
                    VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
                """, (record["event_id"], msg.topic(), msg.partition(), msg.offset(), body_version, not stored))
    except (ValueError, KeyError, TypeError, psycopg.DataError, psycopg.IntegrityError) as error:
        # Malformed inputs are durably accounted for before the Kafka offset advances.
        # Never include the raw payload or driver diagnostics containing personal data.
        with cn.transaction():
            reason = str(error) if isinstance(error, SilverError) else "invalid input: " + type(error).__name__
            add_review(cn,msg,ident,reason)


def run_db():
    consumer = Consumer({"bootstrap.servers":BROKERS,"group.id":"encore-bronze-silver-v1",
                         "auto.offset.reset":"earliest","enable.auto.commit":False,
                         "fetch.max.bytes":MAX_BYTES, "max.partition.fetch.bytes":MAX_BYTES})
    consumer.subscribe([*RAW, REQUEST, STANDARD, REVIEW])
    kafka = producer()
    try:
        with db() as cn:
            next_refresh = 0
            while True:
                if DISCORD_CHANNEL == TEAM_DISCORD_CHANNEL and time.monotonic() >= next_refresh:
                    try:
                        publish_team_categories(cn)
                    except OSError as exc:
                        # Losing the form catalog must not stop Bronze or Silver deliveries.
                        print(f"Discord form catalog write failed: {type(exc).__name__}", flush=True)
                    next_refresh = time.monotonic() + 15
                msg = consumer.poll(.25)
                if msg:
                    if msg.error():
                        raise KafkaException(msg.error())
                    store_message(cn,msg)
                    consumer.commit(message=msg,asynchronous=False)
                relay(cn,kafka)
    finally:
        consumer.close()
