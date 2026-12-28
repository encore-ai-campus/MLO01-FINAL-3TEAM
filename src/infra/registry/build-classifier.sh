#!/usr/bin/env bash
set -euo pipefail
component=$1
revision=$2
image=$3
[[ "$revision" =~ ^[0-9a-f]{40}$ ]] || exit 2
arch=amd64
options=()
case "$component" in
  serving)
    context=src/ml/serving
    smoke='import server, torch, transformers; assert not torch.cuda.is_available(); assert any(r.path == "/v1/predict" for r in server.app.routes)'
    ;;
  model-init)
    context=src/ml/serving/model-init
    smoke='import fetch_model; assert callable(fetch_model.prepare_checkpoint)'
    ;;
  embedding)
    context=$(mktemp -d)
    trap 'rm -rf "$context"' EXIT
    cp src/ml/embedding-inference/{Dockerfile,requirements.txt,server.py,embedding_metrics.py} src/workers/embedding/encoder.py src/ml/serving/gpu_route.py "$context/"
    smoke='import server, encoder, embedding_metrics; assert callable(encoder.Encoder)'
    ;;
  training)
    context=.
    options=(-f src/ml/training/Dockerfile)
    smoke='from ml.training import workflow, datasets, offline_features; assert all(os.access(p, os.R_OK) for p in pathlib.Path("/app/src").rglob("*.py"))'
    ;;
  *) exit 2 ;;
esac

docker build ${options[@]+"${options[@]}"} --platform "linux/$arch" --provenance=false \
  --label "org.opencontainers.image.revision=$revision" \
  --label "org.opencontainers.image.source=https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM" \
  -t "$image" "$context"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" = "linux/$arch"
docker run --platform "linux/$arch" --rm --network none --read-only --tmpfs /tmp:rw,size=256m \
  --cap-drop ALL --security-opt no-new-privileges --entrypoint python "$image" -c \
  "import os, pathlib; assert os.getuid() == 10001; assert not list(pathlib.Path('/app').rglob('*.safetensors')); $smoke"

if [[ "$component" == serving ]]; then
  docker run -i --platform "linux/$arch" --rm --network none --read-only \
    --tmpfs /tmp:rw,size=256m --tmpfs /opt/model:rw,size=16m,mode=1777 \
    --cap-drop ALL --security-opt no-new-privileges \
    -e MODEL_PATH=/opt/model -e MODEL_DOMAIN_MAP=/opt/model/domains.json -e HF_HOME=/tmp/huggingface \
    --entrypoint python "$image" - < src/infra/registry/classifier_smoke.py
fi

if [[ "$component" == embedding ]]; then
  docker run --platform linux/amd64 --rm --network none --read-only --tmpfs /tmp:rw,size=128m \
    --cap-drop ALL --security-opt no-new-privileges \
    --mount "type=bind,src=$PWD/src/ml/embedding-inference/test_ticket_queries.py,dst=/app/test_ticket_queries.py,readonly" \
    --entrypoint python "$image" -B -m unittest test_ticket_queries
fi
