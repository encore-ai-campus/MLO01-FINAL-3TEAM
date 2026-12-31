-- DBA-only, PostgreSQL 16+. One-time bootstrap, never run by the web hook.
-- Fail closed if either table has moved or a reserved role already exists.
BEGIN;
SET LOCAL lock_timeout = '4s';
SET LOCAL statement_timeout = '30s';
SET LOCAL search_path = pg_catalog;
SELECT pg_advisory_xact_lock(4220271);
DO $$
BEGIN
    IF current_database() <> 'voc' OR pg_is_in_recovery()
       OR NOT EXISTS (SELECT FROM vip_release.history WHERE version = 'V0008__agent_decision_v1.json')
       OR pg_has_role('vip_release_writer', 'voc', 'USAGE')
       OR EXISTS (SELECT FROM pg_auth_members WHERE roleid='vip_release_writer'::regrole)
       OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname='vip_release_writer'
                      AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication))
    THEN RAISE EXCEPTION 'unexpected release role or database'; END IF;
END $$;

CREATE ROLE vip_ddl_voc_agent_call NOLOGIN NOINHERIT;
CREATE ROLE vip_ddl_voc_agent_run NOLOGIN NOINHERIT;
GRANT USAGE ON SCHEMA voc TO vip_ddl_voc_agent_call, vip_ddl_voc_agent_run;
GRANT vip_ddl_voc_agent_call, vip_ddl_voc_agent_run TO voc, vip_release_writer
    WITH INHERIT TRUE, SET FALSE;
GRANT USAGE, CREATE ON SCHEMA voc_monitor TO vip_release_writer;

LOCK TABLE voc.agent_run, voc.agent_call IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF (SELECT count(*) FROM pg_class WHERE oid IN ('voc.agent_run'::regclass,'voc.agent_call'::regclass)
        AND relowner='voc'::regrole AND relkind='r' AND NOT relrowsecurity AND NOT relispartition) <> 2
    THEN RAISE EXCEPTION 'unexpected Agent relation or owner'; END IF;
END $$;
ALTER TABLE voc.agent_call OWNER TO vip_ddl_voc_agent_call;
ALTER TABLE voc.agent_run OWNER TO vip_ddl_voc_agent_run;
DO $$
DECLARE
    tbl regclass;
    usr name;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['voc.agent_call'::regclass,'voc.agent_run'::regclass] LOOP
        FOREACH usr IN ARRAY ARRAY['voc','vip_release_writer'] LOOP
            IF NOT pg_has_role(usr,(SELECT relowner FROM pg_class WHERE oid=tbl),'USAGE')
               OR NOT has_table_privilege(usr,tbl,'SELECT')
            THEN RAISE EXCEPTION 'ownership not effective for % on %', usr,tbl; END IF;
        END LOOP;
    END LOOP;
    IF NOT has_schema_privilege('vip_release_writer','voc_monitor','USAGE')
       OR NOT has_schema_privilege('vip_release_writer','voc_monitor','CREATE')
       OR NOT has_table_privilege('voc_agent_worker','voc.agent_call','UPDATE')
       OR NOT has_column_privilege('voc_agent_worker','voc.agent_run','decide_result','UPDATE')
       OR NOT has_column_privilege('voc_agent_worker','voc.agent_run','decide_reason','UPDATE')
       OR NOT has_column_privilege('voc_agent_delivery','voc.agent_run','ticket_id','SELECT')
       OR pg_has_role('vip_release_reader','vip_ddl_voc_agent_run','USAGE')
       OR pg_has_role('vip_release_reader','vip_ddl_voc_agent_call','USAGE')
    THEN RAISE EXCEPTION 'release or service grant mismatch'; END IF;
END $$;
COMMIT;
