-- Run as the mcp_stream owner after bootstrap or V0007.
GRANT SELECT ON voc.mcp_stream TO :"web_role";
GRANT UPDATE (enabled, revision, state) ON voc.mcp_stream TO :"web_role";
