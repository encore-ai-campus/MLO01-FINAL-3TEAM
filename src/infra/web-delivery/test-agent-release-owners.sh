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
ALTER DATABASE voc OWNER TO voc;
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
CREATE TABLE public.permission(code text UNIQUE, name text);
CREATE TABLE public.ticket(agent_question_count integer CHECK (agent_question_count BETWEEN 0 AND 5));
CREATE TABLE voc.agent_handoff(question_count integer CHECK (question_count BETWEEN 0 AND 5));
CREATE FUNCTION voc.agent_step(worker uuid,tenant uuid,target uuid,rev bigint,token uuid,
    execution uuid,action text,content text DEFAULT NULL,ids uuid[] DEFAULT '{}')
RETURNS text LANGUAGE sql AS 'SELECT NULL::text';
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

restore=src/infra/web-delivery/restore_release_writer.sql
# Simulate a restore with role drift. All checks must fail before commit.
expect_restore_denied() {
    local result
    if result=$(test_psql < "$restore" 2>&1); then
        echo "Unexpected restore success ($1)" >&2
        exit 1
    fi
    [[ "$result" == *"$1"* ]] || { echo "$result" >&2; exit 1; }
}
test_psql -c 'ALTER DATABASE voc OWNER TO postgres'
expect_restore_denied 'unexpected database or owner'
test_psql -c 'ALTER DATABASE voc OWNER TO voc; ALTER ROLE voc CREATEROLE'
expect_restore_denied 'unsafe release roles'
test_psql -c 'ALTER ROLE voc NOCREATEROLE; GRANT vip_release_writer TO vip_release_reader'
expect_restore_denied 'unsafe release roles'
test_psql -c 'REVOKE vip_release_writer FROM vip_release_reader; GRANT pg_read_all_data TO voc'
expect_restore_denied 'unexpected inherited roles'
test_psql -c 'REVOKE pg_read_all_data FROM voc; GRANT voc TO vip_release_writer WITH INHERIT TRUE, SET TRUE'
expect_restore_denied 'unexpected inherited roles'
test_psql -c 'GRANT voc TO vip_release_writer WITH INHERIT TRUE, SET FALSE, ADMIN TRUE'
expect_restore_denied 'unexpected inherited roles'
test_psql -c 'REVOKE voc FROM vip_release_writer; ALTER TABLE public.ticket OWNER TO postgres'
expect_restore_denied 'release writer ownership or privileges incomplete'
[[ "$(test_psql -c "SELECT pg_has_role('vip_release_writer','voc','MEMBER')")" == f ]]
test_psql -c 'ALTER TABLE public.ticket OWNER TO voc; GRANT voc TO vip_release_reader'
expect_restore_denied 'unsafe release roles'
test_psql -c 'REVOKE voc FROM vip_release_reader'
test_psql < "$restore"
test_psql < "$restore"
expect_denied vip_release_reader
{
    echo 'SET SESSION AUTHORIZATION vip_release_writer;'
    cat src/backend/config/db_release/{ticket_read_all_v1,agent_question_limit_v1}.sql
    echo "INSERT INTO public.ticket VALUES (10); INSERT INTO voc.agent_handoff VALUES (10);"
} | test_psql
result=$(test_psql <<'SQL'
SET ROLE voc;
CREATE TABLE voc.future_object(id int);
RESET ROLE;
SET SESSION AUTHORIZATION vip_release_writer;
ALTER TABLE voc.future_object ADD COLUMN later text;
SELECT inherit_option, set_option, admin_option,
       pg_has_role('vip_release_reader','voc','MEMBER'),
       (SELECT count(*) FROM public.permission WHERE code='ticket.read.all')
FROM pg_auth_members WHERE roleid='voc'::regrole AND member='vip_release_writer'::regrole;
SQL
)
[[ "$result" == "t|f|f|f|1" ]]
echo 'Release writer restore, rollback, inherited DDL, V0010 and V0011 verified'
