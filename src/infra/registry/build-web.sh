#!/usr/bin/env bash
# One native-platform image, from tracked source only. The same tested image
# can later be pushed; the script itself never logs in or pushes.
set -euo pipefail
test "$#" = 3
sha=$1 arch=$2 tag=$3
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
case "$arch:$(uname -m)" in
  amd64:x86_64) ;;
  *) echo "Native architecture required" >&2; exit 2 ;;
esac
test "$(git rev-parse HEAD)" = "$sha"
context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
paths=(src/backend src/operator-console src/contracts/training-snapshot.json src/monitoring/grafana/dashboards)
if git cat-file -e "$sha:src/.dockerignore" 2>/dev/null; then
  paths+=(src/.dockerignore)
fi
# Reject tracked credentials or model files in the selected image context.
python3 - "$sha" <<'PY'
import re, subprocess, sys
names = subprocess.check_output(["git","ls-tree","-r","--name-only",sys.argv[1],"src/backend","src/operator-console","src/contracts/training-snapshot.json","src/monitoring/grafana/dashboards"],text=True).splitlines()
deny = re.compile(r"(^|/)(\.env(?:\.[^/]*)?|\.local|credentials(?:\.[^/]*)?|[^/]+\.(?:pem|key|p12|pfx|sqlite3|safetensors))($|/)",re.I)
if any(deny.search(name) for name in names):
    raise SystemExit("Refusing tracked sensitive-file pattern in image context")
PY
git archive "$sha" -- "${paths[@]}" | tar -xf - -C "$context"
cache=(--cache-to=type=inline --build-arg "VIP_DEPS_EPOCH=$(date -u +%G-W%V)")
if [[ -n "${VIP_WEB_CACHE_DIGEST:-}" ]]; then
  [[ "$VIP_WEB_CACHE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
  cache+=(--cache-from "type=registry,ref=ghcr.io/encore-ai-campus/mlo01-final-3team/vip-web@$VIP_WEB_CACHE_DIGEST")
fi
docker buildx build "${cache[@]}" --platform "linux/$arch" --load --provenance=false --sbom=false \
  --label "org.opencontainers.image.revision=$sha" \
  --label "org.opencontainers.image.source=https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM" \
  -f "$context/src/backend/Dockerfile" -t "$tag" "$context/src"
test "$(docker image inspect "$tag" --format '{{.Os}}/{{.Architecture}}')" = "linux/$arch"
test "$(docker image inspect "$tag" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "$sha"
docker run --rm --network none -e DJANGO_SECRET_KEY=ci-only --entrypoint python "$tag" manage.py check
# Exercise the worker and provider from the final image without touching live queues.
docker run --rm --network none -e DJANGO_SECRET_KEY=ci-only --entrypoint python "$tag" \
  manage.py test tests.test_aws_gpu tests.test_ticket_summary tests.test_softening_worker \
    tests.test_softening_routing tests.test_skill_routing tests.test_platform_workers tests.test_schema_preflight.StartupTests tests.test_web_timing
