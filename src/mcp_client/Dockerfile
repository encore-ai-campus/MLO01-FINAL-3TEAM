FROM python:3.12-slim
WORKDIR /app/src
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY infra/channel_probe/requirements.txt /tmp/probe.txt
COPY collector/requirements.txt /tmp/collector.txt
RUN pip install --no-cache-dir -r /tmp/probe.txt -r /tmp/collector.txt cryptography==51.0.1
COPY infra/channel_probe/__main__.py infra/channel_probe/artifacts.py infra/channel_probe/normalize.py infra/channel_probe/providers.py infra/channel_probe/test_probe.py /app/src/infra/channel_probe/
COPY collector/__main__.py collector/events.py collector/pipeline.py collector/silver.py collector/sources.py collector/discord_forms.py collector/spool.py collector/sqlite_spool.py collector/capture_migration.py collector/capture_schema.sql collector/standardize_queue_schema.sql collector/postgres_queue.py collector/test_collection.py collector/schema.sql /app/src/collector/
COPY collector/mcp_mapping.py /app/src/collector/
COPY collector/gmail_metadata.py /app/src/collector/
COPY collector/capture_owner.py collector/mcp_tls.py collector/mcp_health.py collector/mcp_preflight.py /app/src/collector/
COPY collector/mcp-discord-forms.example.json collector/mcp_discord_forms.py collector/mcp_alerts.py collector/mcp_runtime.py collector/mcp_control.py collector/mcp_audit.py collector/mcp_webhook.py /app/src/collector/
COPY collector/mcp_auth.py collector/mcp_client.py collector/mcp_connector.py collector/mcp_profiles.py collector/mcp_source.py collector/mcp_schema.sql /app/src/collector/
COPY collector/mcp_gmail.py collector/mcp_notion.py collector/notion_oauth.py collector/discord_mcp_server.py /app/src/collector/
COPY collector/ticket_schema.sql collector/ticket_recontact_schema.sql collector/ticket_recontact_activation.sql collector/training_schema.sql collector/channel_intake_schema.sql collector/settings_schema.sql collector/followup_schema.sql /app/src/collector/
COPY collector/retraining_schema.sql collector/model_policy_schema.sql /app/src/collector/
COPY collector/schema-order.txt collector/rename_schema.sql collector/classifier_recontact_grants.sql /app/src/collector/
COPY collector/knowledge_schema.sql collector/embedding_schema.sql collector/agent_schema.sql collector/agent_intake.sql collector/agent_worker.sql /app/src/collector/
COPY workers/classification/schema.sql /app/src/workers/classification/
COPY collector/experiment.py collector/experiment_data.py collector/experiment_stages.py collector/validation.py /app/src/collector/
ENTRYPOINT ["python", "-m", "collector"]
