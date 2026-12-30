#!/usr/bin/env bash
# Run after the platform bootstrap. These database names are reserved for this CI service.
set -euo pipefail
[[ "$DATABASE_URL" == "postgresql://postgres:fixture@localhost/postgres" ]] || exit 2
base=${DATABASE_URL%/*}
python - <<'PY'
from pathlib import Path
root = Path('src/collector')
actual = {'collector/'+f.name for f in root.glob('*.sql')
          if not f.name.startswith('test_') and f.name != 'engineer_role.sql'}
order = (root/'schema-order.txt').read_text().splitlines()
if actual - set(order) or len(set(order)) != len(order):
    raise SystemExit(f'Unregistered SQL or duplicate in schema-order.txt: {sorted(actual-set(order))}')
PY
for db in vip_migration_ci vip_feature_ci vip_operators_ci; do
  psql -X -v ON_ERROR_STOP=1 "$DATABASE_URL" -c "CREATE DATABASE $db"
done
while IFS= read -r file; do
  psql -X -v ON_ERROR_STOP=1 "$base/vip_migration_ci" -f "src/$file" >/dev/null
done < src/collector/schema-order.txt
MONITOR_READER_PASSWORD=fixture-reader psql -X -v ON_ERROR_STOP=1 "$base/vip_migration_ci" -f src/monitoring/schema.sql >/dev/null
psql -X -v ON_ERROR_STOP=1 "$base/vip_feature_ci" -f src/feature_store/schema.sql
psql -X -v ON_ERROR_STOP=1 "$base/vip_migration_ci" -f src/infra/web-delivery/ci-service-roles.sql
cd src/backend
DATABASE_URL="$base/vip_migration_ci" python -m config.db_release.exercise
DATABASE_URL="$base/vip_feature_ci" python -m config.db_release.runner ci feature_store
TICATS_OPERATOR_DATABASE_URL="$base/vip_operators_ci" python manage.py migrate platform_operators --database operators --noinput
DATABASE_URL="$base/vip_operators_ci" python -m config.db_release.runner ci operators
