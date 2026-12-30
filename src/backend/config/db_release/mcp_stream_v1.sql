-- Operator intent survives worker restarts. Native routes keep their original ticket identity.
CREATE TABLE IF NOT EXISTS voc.mcp_stream (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_company_id text NOT NULL,
    source_connection_id text NOT NULL,
    stream text NOT NULL,
    provider text NOT NULL,
    route_type text NOT NULL DEFAULT 'mcp',
    route_connection text NOT NULL,
    route_channel text NOT NULL,
    enabled boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 0,
    state text NOT NULL DEFAULT 'off' CHECK (state IN
        ('pending','connecting','collecting','reconnecting','auth_error','quota','rate_limit','failed','stopping','off')),
    heartbeat timestamptz,
    last_collected_at timestamptz,
    UNIQUE (source_company_id, source_connection_id, stream)
);
CREATE UNIQUE INDEX IF NOT EXISTS mcp_native_owner ON voc.mcp_stream
    (source_company_id,route_type,route_connection,route_channel) WHERE route_type <> 'mcp';
