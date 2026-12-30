#!/usr/bin/env bash
set -euo pipefail
context="$RUNNER_TEMP/mcp"
if [[ "${GITHUB_EVENT_NAME}" == push ]]; then
  actual=$(python3 src/infra/registry/forms_gateway.py fingerprint)
  [[ "$actual" == "$INPUTS_HASH" ]] || { echo 'MCP build context changed' >&2; exit 1; }
fi
docker build --platform linux/amd64 --provenance=false \
  --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
  --label "org.opencontainers.image.revision=$GITHUB_SHA" -t local/mcp:tested "$context"
docker run --rm --network none --entrypoint python local/mcp:tested \
  -c 'import collector.mcp_preflight, collector.mcp_health, collector.mcp_source, collector.mcp_discord_forms'
# Mount the reply client and its tests read-only. The server under test is in the image.
docker run --rm --network none --entrypoint python \
  -v "$PWD/src/collector/mcp_reply.py:/app/src/collector/mcp_reply.py:ro" \
  -v "$PWD/src/collector/test_mcp_reply.py:/app/src/collector/test_mcp_reply.py:ro" \
  local/mcp:tested -m unittest collector.test_collection collector.test_mcp_reply.DiscordExecution
