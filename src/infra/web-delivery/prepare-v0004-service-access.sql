-- Owner-operated preparation only. Never bundled into the automatic migration plan.
-- Run with psql -X -v ON_ERROR_STOP=1 as the owner of both objects.
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '15s';
SELECT pg_advisory_xact_lock(4220271);

DO $guard$
BEGIN
    IF (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='voc' AND pg_has_role(c.relowner,'USAGE')
          AND ((c.relname='notion_form_contact' AND c.relkind='r')
            OR (c.relname='notion_gmail_thread' AND c.relkind='v'))) <> 2 THEN
        RAISE EXCEPTION 'Expected V0004 table and view with effective ownership';
    END IF;
    IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('mcp_notion','mcp_gmail')
        AND rolcanlogin AND NOT rolsuper AND has_schema_privilege(oid,'voc','USAGE')
        AND has_database_privilege(oid,current_database(),'CONNECT')) <> 2 THEN
        RAISE EXCEPTION 'Expected both collector logins and schema access';
    END IF;
END $guard$;

GRANT SELECT, INSERT, UPDATE ON TABLE voc.notion_form_contact TO mcp_notion;
GRANT SELECT ON TABLE voc.notion_gmail_thread TO mcp_gmail;

DO $verify$
BEGIN
    IF NOT (has_table_privilege('mcp_notion','voc.notion_form_contact','SELECT')
        AND has_table_privilege('mcp_notion','voc.notion_form_contact','INSERT')
        AND has_table_privilege('mcp_notion','voc.notion_form_contact','UPDATE')
        AND has_table_privilege('mcp_gmail','voc.notion_gmail_thread','SELECT')) THEN
        RAISE EXCEPTION 'V0004 ACL verification failed';
    END IF;
END $verify$;
COMMIT;
