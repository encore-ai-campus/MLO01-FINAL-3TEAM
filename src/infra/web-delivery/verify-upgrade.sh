#!/usr/bin/env bash
# Only the isolated PostgreSQL service in the platform CI job may be used here.
set -euo pipefail
[[ "${DATABASE_URL:-}" == "postgresql://postgres:fixture@localhost/postgres" ]] || exit 2
base=${CI_BASE_SHA:?Missing PR base or pre-push commit}
[[ "$base" =~ ^[0-9a-f]{40}$ ]] && git cat-file -e "$base^{commit}" || exit 2
prior=$(mktemp -d "${TMPDIR:-/tmp}/vip-upgrade.XXXXXXXX")
trap 'rm -rf -- "$prior"' EXIT
prefix=src/backend/config/db_release
git archive "$base" "$prefix/platform.json" "$prefix/migrations" src/collector/schema-order.txt |
  tar -xf - -C "$prior"

target="${DATABASE_URL%/*}/vip_upgrade_ci"
psql -X -v ON_ERROR_STOP=1 "$DATABASE_URL" -c 'CREATE DATABASE vip_upgrade_ci'
# Restore the old bootstrap, never the PR's SQL or the PR's migration history.
while IFS= read -r file || [[ -n "$file" ]]; do
  [[ "$file" =~ ^[a-zA-Z0-9_/-]+[.]sql$ ]] || exit 2
  git show "$base:src/$file" | psql -X -v ON_ERROR_STOP=1 "$target" >/dev/null
done < "$prior/src/collector/schema-order.txt"
git show "$base:src/monitoring/schema.sql" |
  MONITOR_READER_PASSWORD=fixture-reader psql -X -v ON_ERROR_STOP=1 "$target" >/dev/null

# Cluster roles were created by verify-db-ci.sh. Schema ACLs are database-local.
psql -X -v ON_ERROR_STOP=1 "$target" -c 'GRANT USAGE ON SCHEMA voc TO voc, mcp_discord, mcp_gmail, mcp_notion'
PYTHONPATH=src/backend DATABASE_URL="$target" python src/infra/web-delivery/verify_upgrade.py "$prior/$prefix"
PYTHONPATH=src/backend DATABASE_URL="$target" python src/infra/web-delivery/verify_service_acl.py
