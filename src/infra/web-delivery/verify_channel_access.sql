-- Disposable platform CI databases only. Roll back the fixture roles and ACLs.
\set ON_ERROR_STOP on
BEGIN;
\set web_role ci_channel_web
\set discord_role ci_channel_discord
\set gmail_role ci_channel_gmail
\set notion_role ci_channel_notion
CREATE ROLE ci_channel_web NOLOGIN;
CREATE ROLE ci_channel_discord NOLOGIN;
CREATE ROLE ci_channel_gmail NOLOGIN;
CREATE ROLE ci_channel_notion NOLOGIN;
GRANT USAGE ON SCHEMA voc TO ci_channel_web, ci_channel_discord, ci_channel_gmail, ci_channel_notion;
\ir channel_web_grants.sql
\ir channel_collector_grants.sql
\ir channel_intake_grants.sql
\ir channel_web_grants.sql
\ir channel_collector_grants.sql
\ir channel_intake_grants.sql

SET LOCAL ROLE ci_channel_web;
SELECT enabled FROM voc.mcp_stream LIMIT 0 FOR SHARE;
UPDATE voc.mcp_stream SET enabled=enabled, revision=revision, state=state WHERE false;
DO $$
BEGIN
    IF has_table_privilege('voc.mcp_stream', 'INSERT,UPDATE,DELETE,TRUNCATE')
       OR EXISTS (SELECT FROM pg_attribute WHERE attrelid='voc.mcp_stream'::regclass
                  AND attnum>0 AND NOT attisdropped
                  AND attname NOT IN ('enabled','revision','state')
                  AND has_column_privilege('voc.mcp_stream', attnum, 'UPDATE')) THEN
        RAISE EXCEPTION 'Excessive channel web permissions';
    END IF;
END $$;
RESET ROLE;
DO $$
DECLARE
    account text;
    operation text;
BEGIN
    FOREACH account IN ARRAY ARRAY['ci_channel_gmail','ci_channel_notion','ci_channel_discord'] LOOP
        FOREACH operation IN ARRAY ARRAY['SELECT','INSERT','UPDATE'] LOOP
            IF NOT has_table_privilege(account, 'voc.mcp_stream', operation)
               OR NOT has_table_privilege('ci_channel_notion', 'voc.notion_form_contact', operation) THEN
                RAISE EXCEPTION 'Missing collector permission for % (%)', account, operation;
            END IF;
        END LOOP;
        IF has_table_privilege(account, 'voc.notion_gmail_thread', 'SELECT') <> (account='ci_channel_gmail')
           OR has_table_privilege(account, 'voc.notion_form_contact', 'SELECT,INSERT,UPDATE') <> (account='ci_channel_notion')
           OR has_table_privilege(account, 'voc.mcp_stream', 'DELETE,TRUNCATE') THEN
            RAISE EXCEPTION 'Unexpected collector access for %', account;
        END IF;
    END LOOP;
END $$;
ROLLBACK;
