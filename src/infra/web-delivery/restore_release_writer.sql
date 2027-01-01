-- PostgreSQL 16+. DBA only, after restoring the database and cluster roles.
-- Never run this from an application, a PreSync Job or a migration.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '4s';
SET LOCAL statement_timeout = '30s';
SELECT pg_advisory_xact_lock(4220271);

DO $$
BEGIN
    IF current_setting('server_version_num')::int < 160000
       OR current_database() <> 'voc' OR pg_is_in_recovery()
       OR NOT EXISTS (SELECT FROM pg_database WHERE datname='voc' AND datdba='voc'::regrole)
       OR NOT EXISTS (SELECT FROM pg_namespace WHERE nspname='voc' AND nspowner='voc'::regrole)
    THEN RAISE EXCEPTION 'unexpected database or owner'; END IF;

    IF (SELECT count(*) FROM pg_roles
        WHERE rolname IN ('voc','vip_release_writer') AND rolcanlogin
          AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication)) <> 2
       OR EXISTS (SELECT FROM pg_auth_members WHERE roleid='vip_release_writer'::regrole)
       OR pg_has_role('vip_release_reader','voc','MEMBER')
    THEN RAISE EXCEPTION 'unsafe release roles'; END IF;

    -- Only the two existing NOLOGIN Agent owners may be upstream roles.
    -- Do not silently normalize existing unsafe grants.
    IF EXISTS (
        SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid
        WHERE m.member IN ('voc'::regrole,'vip_release_writer'::regrole)
          AND (m.admin_option OR m.set_option OR NOT m.inherit_option OR NOT (
              (m.member='vip_release_writer'::regrole AND r.rolname='voc')
              OR (r.rolname IN ('vip_ddl_voc_agent_call','vip_ddl_voc_agent_run')
                  AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                           OR r.rolbypassrls OR r.rolreplication)
                  AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid))
          ))
    ) THEN RAISE EXCEPTION 'unexpected inherited roles or membership options'; END IF;

    IF NOT EXISTS (SELECT FROM pg_auth_members
                   WHERE roleid='voc'::regrole AND member='vip_release_writer'::regrole)
    THEN
        GRANT voc TO vip_release_writer WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
    END IF;

    IF NOT pg_has_role('vip_release_writer','voc','USAGE')
       OR pg_has_role('vip_release_writer','voc','SET')
       OR NOT EXISTS (SELECT FROM pg_auth_members WHERE roleid='voc'::regrole
                     AND member='vip_release_writer'::regrole
                     AND inherit_option AND NOT (set_option OR admin_option))
       OR NOT has_schema_privilege('vip_release_writer','voc','CREATE')
       OR NOT has_column_privilege('vip_release_writer','public.permission','code','INSERT')
       OR NOT has_column_privilege('vip_release_writer','public.permission','name','INSERT')
       OR NOT has_column_privilege('vip_release_writer','public.permission','code','SELECT')
       OR EXISTS (SELECT FROM pg_class WHERE oid IN ('public.ticket'::regclass,
                  'voc.agent_handoff'::regclass,'voc.agent_call'::regclass,'voc.agent_run'::regclass)
                  AND NOT pg_has_role('vip_release_writer',relowner,'USAGE'))
       OR NOT EXISTS (SELECT FROM pg_proc WHERE oid=
           'voc.agent_step(uuid,uuid,uuid,bigint,uuid,uuid,text,text,uuid[])'::regprocedure
           AND pg_has_role('vip_release_writer',proowner,'USAGE'))
    THEN RAISE EXCEPTION 'release writer ownership or privileges incomplete'; END IF;
END $$;
COMMIT;
