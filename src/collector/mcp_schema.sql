-- Retain existing source contracts and allow an MCP stream to have its own intake route.
DO $migration$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'voc.bronze_message'::regclass
                   AND conname = 'bronze_message_mcp_channel_check') THEN
        ALTER TABLE voc.bronze_message
            DROP CONSTRAINT bronze_message_source_channel_type_check,
            ADD CONSTRAINT bronze_message_mcp_channel_check CHECK (source_channel_type IN ('discord','gmail','mcp'));
        ALTER TABLE voc.silver_message
            DROP CONSTRAINT silver_message_source_channel_type_check,
            DROP CONSTRAINT silver_message_check,
            ADD CONSTRAINT silver_message_mcp_channel_check CHECK (source_channel_type IN ('discord','gmail','mcp')),
            ADD CONSTRAINT silver_message_channel_shape_check CHECK (CASE WHEN source_channel_type = 'discord' THEN
               source_channel_id IS NOT NULL AND title IS NULL AND source_metadata_json = '{}'::jsonb
               AND (source_conversation_id IS NOT NULL OR reply_to_message_id IS NOT NULL)
           WHEN source_channel_type = 'mcp' THEN
               source_channel_id IS NOT NULL AND sender_ref IS NOT NULL
               AND source_channel_name IS NULL AND reply_to_message_id IS NULL AND source_metadata_json = '{}'::jsonb
           ELSE source_channel_id IS NULL AND source_channel_name IS NULL AND reply_to_message_id IS NULL
               AND source_conversation_id IS NOT NULL AND jsonb_typeof(source_metadata_json) = 'object'
               AND source_metadata_json ?& ARRAY['label_ids','to_addresses']
               AND (source_metadata_json - ARRAY['label_ids','to_addresses']) = '{}'::jsonb
               AND jsonb_typeof(source_metadata_json->'label_ids') = 'array'
               AND jsonb_typeof(source_metadata_json->'to_addresses') = 'array'
               AND NOT jsonb_path_exists(source_metadata_json, '$.label_ids[*] ? (@.type() != "string")')
               AND NOT jsonb_path_exists(source_metadata_json, '$.to_addresses[*] ? (@.type() != "string")')
           END);
        ALTER TABLE voc.ticket_source_connection
            DROP CONSTRAINT ticket_source_connection_check,
            ADD CONSTRAINT ticket_source_connection_mcp_check
                CHECK ((source_channel_type = 'gmail' AND source_channel_id = '') OR
                       (source_channel_type IN ('discord','mcp') AND source_channel_id <> ''));
    END IF;
END;
$migration$;
