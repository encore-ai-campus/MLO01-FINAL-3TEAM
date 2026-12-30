-- Capture owner preflight requires table-level rights for registration and polling.
GRANT SELECT, INSERT, UPDATE ON voc.mcp_stream
    TO :"discord_role", :"gmail_role", :"notion_role";
