#!/usr/bin/env bash
# Runs only against a private Unix socket of a disposable, networkless database.
set -euo pipefail
unset DOCKER_CONTEXT DATABASE_URL VOC_LLM_PROVIDER AGENT_DEPLOYED OPENAI_BASE_URL
export DOCKER_HOST=unix:///var/run/docker.sock
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD"
socket_dir=$(mktemp -d)
mkdir -m 777 "$socket_dir/socket"
db=$(docker run --pull=never --rm --network none --tmpfs /var/lib/postgresql/data \
    -v "$socket_dir/socket:/var/run/postgresql" -e POSTGRES_HOST_AUTH_METHOD=trust \
    -d pgvector/pgvector:pg16)
cleanup() {
    docker stop -t 2 "$db" >/dev/null
    rmdir "$socket_dir/socket" "$socket_dir"
}
trap cleanup EXIT
for i in {1..60}; do
    docker inspect "$db" >/dev/null
    if docker exec "$db" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
    sleep .5
done

psql_local() {
    docker exec -i "$db" psql -h /var/run/postgresql -Xq -U postgres -d "$database" -v ON_ERROR_STOP=1 "$@"
}
init_schema() {
    python - "$socket_dir/socket" "$database" <<'PY'
import sys
import psycopg
from collector.pipeline import init_schema

with psycopg.connect(host=sys.argv[1], dbname=sys.argv[2], user="postgres", autocommit=True) as cn:
    with cn.transaction():
        init_schema(cn)
        assert cn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
PY
}

database=postgres
psql_local -c 'CREATE ROLE voc_live_classifier NOLOGIN; CREATE ROLE voc_agent_worker NOLOGIN; CREATE ROLE voc_agent_watch NOLOGIN; CREATE ROLE voc_agent_delivery NOLOGIN;'
if [[ ${AGENT_IMAGE_ONLY:-0} == 1 ]]; then
    : "${AGENT_TEST_IMAGE:?image required}"
    psql_local -c 'CREATE DATABASE worker_test'
    database=worker_test
    while read -r f; do
        psql_local < "$f"
    done < collector/schema-order.txt
    sed 's/^ROLLBACK;/COMMIT;/' collector/test_discord_form_intake.sql | psql_local
    python -m workers.agent.check_deployment "$socket_dir/socket"
    exit 0
fi
for mode in fresh legacy; do
    database=postgres
    psql_local -c "CREATE DATABASE $mode"
    psql_local -c "ALTER DATABASE $mode SET client_min_messages=warning"
    database=$mode
    if [[ $mode == legacy ]]; then
        while read -r f; do
            if [[ "$f" == collector/agent_schema.sql ]]; then break; fi
            psql_local < "$f"
        done < collector/schema-order.txt
    else
        init_schema
    fi
    sed 's/^ROLLBACK;/COMMIT;/' collector/test_discord_form_intake.sql | psql_local
    test "$(psql_local -Atc 'SELECT count(*) FROM ticket')" = 5
    init_schema
    init_schema
    for f in collector/test_agent_schema.sql collector/test_agent_intake.sql collector/test_message_analysis.sql collector/test_ticket_projection.sql; do
        psql_local < "$f"
        echo "OK $mode $f"
    done
    test "$(psql_local -Atc 'SELECT count(*) FROM ticket')" = 5
    PYTHONPATH="$PWD:$PWD/backend" python - "$socket_dir/socket" "$database" <<'PY'
import sys
import django
import psycopg
from django.conf import settings
from psycopg.rows import dict_row
from collector.silver import store_silver, REQUEST_ROWS

host, db = sys.argv[1:]
settings.configure(SECRET_KEY="fixture", USE_TZ=True, DATABASES={"default": {
    "ENGINE": "django.db.backends.postgresql", "HOST": host, "NAME": db, "USER": "postgres"}})
django.setup()
from apps.tickets.discord_form_intake import GUILD_ID, CHANNEL_ID, queue_submission

with psycopg.connect(host=host, dbname=db, user="postgres", row_factory=dict_row, autocommit=True) as cn:
    cn.execute("""INSERT INTO public.category(domain_id,name)
        SELECT domain_id,'배송' FROM public.company WHERE email_domain='discord-closure.test'""")
    ticket_ids = set()
    for message in ("881", "882"):
        payload = dict(thread="880", root="881", message=message, sender="883", name="fixture", category="배송",
                       title="첨부 문의" if message=="881" else "", content="", attachment_ids=["884"],
                       occurred_at="2026-12-21T05:00:00+00:00")
        event = queue_submission(payload)
        assert event == queue_submission(payload)
        with cn.transaction():
            row = cn.execute(REQUEST_ROWS + " AND o.event_id=%s", (event,)).fetchone()
            assert row["context"]["attachment_only"] and row["raw"]["content"] == ""
            # Flink's standardized output is independently verified by NormalizeMessageTest.
            record = dict(schema_version=4, event_id=event, company_id="discord-closure", channel="discord",
                          connection_id=GUILD_ID, source_message_id=message, source_conversation_id="880",
                          source_channel_id="880", source_channel_name=None, reply_to_message_id=None,
                          sender_ref="883", sender_display_name="fixture", message_kind="customer_inquiry",
                          title=None, body_text="[첨부파일]", body_version=1, occurred_at=None,
                          received_at=row["received_at"].strftime("%Y-%m-%dT%H:%M:%S.%fZ"), source_metadata={})
            store_silver(cn, record.copy())
            store_silver(cn, record.copy())
            matches = cn.execute("SELECT ticket_id FROM ticket_message WHERE source_event_id=%s", (event,)).fetchall()
            assert len(matches)==1, matches
            ticket_ids.add(matches[0]["ticket_id"])
    assert len(ticket_ids)==1
    from django.db import transaction
    with transaction.atomic():
        deletion = dict(event="thread_delete", thread="880", root="881", actor="883")
        event = queue_submission(deletion)
        assert event == queue_submission(deletion)
        from django.db import connection
        with connection.cursor() as cur:
            cur.execute("SELECT count(*) FROM voc.bronze_message WHERE event_id=%s", (event,))
            assert cur.fetchone() == (1,)
        transaction.set_rollback(True)
    print("OK", db, "attachment-only root + followup + replay + deletion")
PY
    docker exec -i -e MONITOR_READER_PASSWORD=disposable "$db" psql -h /var/run/postgresql -Xq -U postgres \
        -d "$database" -v ON_ERROR_STOP=1 < monitoring/schema.sql
    psql_local -c 'SET ROLE voc_monitor_reader; SELECT count(*) FROM voc_monitor.agent_metrics' > /dev/null
    if [[ $mode == fresh ]]; then
        database=postgres
        psql_local -c 'CREATE DATABASE worker_test TEMPLATE fresh'
        database=$mode
        PYTHONPATH="$PWD:$PWD/backend" python -m workers.agent.check_deployment "$socket_dir/socket"
    fi
    python -m workers.agent.check_recovery "$socket_dir/socket" "$database"
    PYTHONPATH="$PWD:$PWD/backend" python -m workers.agent.check_runtime "$socket_dir/socket" "$database"
done
