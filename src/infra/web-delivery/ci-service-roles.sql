-- Disposable PostgreSQL service only. No passwords or production credentials.
DO $fixture$
BEGIN
    IF current_database() <> 'vip_migration_ci' THEN
        RAISE EXCEPTION 'expected vip_migration_ci';
    END IF;
    CREATE ROLE voc LOGIN;
    CREATE ROLE mcp_discord LOGIN;
    CREATE ROLE mcp_gmail LOGIN;
    CREATE ROLE mcp_notion LOGIN;
    ALTER ROLE voc_live_classifier LOGIN;
END $fixture$;
GRANT USAGE ON SCHEMA voc TO voc, mcp_discord, mcp_gmail, mcp_notion;
CREATE ROLE vip_eval_writer LOGIN;
CREATE ROLE vip_eval_grafana LOGIN;
GRANT USAGE ON SCHEMA evaluation TO vip_eval_writer, vip_eval_grafana;
