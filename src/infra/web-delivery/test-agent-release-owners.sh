#!/usr/bin/env bash
# Disposable cluster only. No host socket, local DB credentials, or published port.
set -euo pipefail
cd "$(dirname "$0")/../../.."
p=$(docker run -d --rm --network none --tmpfs /var/lib/postgresql/data -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=voc pgvector/pgvector:pg16)
trap 'docker stop -t 1 "$p" >/dev/null' EXIT
for i in {1..30}; do docker exec "$p" pg_isready -h 127.0.0.1 -U postgres -d voc >/dev/null && break;sleep 1;done
test_psql() { docker exec -i "$p" psql -X -qAt -v ON_ERROR_STOP=1 -U postgres -d voc "$@"; }
test_psql <<'SQL'
CREATE ROLE voc LOGIN;
CREATE ROLE vip_release_writer LOGIN NOINHERIT;
CREATE ROLE vip_release_reader LOGIN NOINHERIT;
CREATE ROLE voc_agent_worker;
CREATE ROLE voc_agent_delivery;
CREATE ROLE voc_monitor_reader;
CREATE SCHEMA voc AUTHORIZATION voc;
CREATE SCHEMA voc_monitor AUTHORIZATION voc;
CREATE SCHEMA vip_release AUTHORIZATION voc;
GRANT USAGE, CREATE ON SCHEMA voc,vip_release TO vip_release_writer;
SET ROLE vip_release_writer;
CREATE TABLE vip_release.history(version text);
INSERT INTO vip_release.history VALUES ('V0008__agent_decision_v1.json');
RESET ROLE;
SET ROLE voc;
CREATE TABLE voc.agent_run(ticket_id uuid,run_id uuid,revision bigint,started_at timestamptz,decide_result text,decide_reason text,outcome text,reason_code text);
CREATE TABLE voc.agent_call(run_id uuid,ordinal bigint,started_at timestamptz,finished_at timestamptz,stage text,result_code text,tool_name text);
GRANT SELECT, UPDATE, INSERT ON voc.agent_call TO voc_agent_worker;
GRANT SELECT,UPDATE(decide_result,decide_reason) ON voc.agent_run TO voc_agent_worker;
GRANT SELECT(ticket_id) ON voc.agent_run TO voc_agent_delivery;
SQL
bootstrap=src/infra/web-delivery/agent_release_owners.sql
evidence=src/backend/config/db_release/agent_evidence_v1.sql
# A direct DDL attempt must fail before bootstrap and still fail for the reader.
expect_denied() {
    if test_psql -c "SET SESSION AUTHORIZATION $1; ALTER TABLE voc.agent_call ADD COLUMN forbidden text" 2> /dev/null; then
        echo "Unexpected ALTER by $1" >&2
        exit 1
    fi
}
expect_denied vip_release_writer
test_psql < "$bootstrap"
expect_denied vip_release_reader
{
    echo 'SET SESSION AUTHORIZATION vip_release_writer;'
    cat "$evidence"
    echo 'ALTER TABLE voc.agent_run ADD COLUMN test_only text;'
    echo 'SELECT * FROM voc_monitor.agent_decisions_calls LIMIT 0;'
} | test_psql
test_psql <<'SQL'
SET SESSION AUTHORIZATION voc;
ALTER TABLE voc.agent_run DROP COLUMN test_only;
SQL
result=$(test_psql <<'SQL'
SELECT has_table_privilege('voc_monitor_reader','voc_monitor.agent_decisions_calls','SELECT'),
       has_column_privilege('voc_agent_worker','voc.agent_call','decision_context','UPDATE'),
       has_column_privilege('voc_agent_delivery','voc.agent_run','ticket_id','SELECT'),
       pg_has_role('vip_release_writer','voc','USAGE'),
       pg_has_role('vip_release_writer','vip_ddl_voc_agent_call','SET');
SQL
)
[[ "$result" == "t|t|t|f|f" ]]
echo 'Agent owner inheritance and V0009 verified'
