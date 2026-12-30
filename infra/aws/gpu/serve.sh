#!/bin/bash
set -euo pipefail
cd /etc/vip-gpu
test -s inference.env
test -s vip_model_compat.py
mountpoint -q /srv/models
mountpoint -q /opt/dlami/nvme
test "$model" = 'xbill9/gemma-4-26B-A4B-it-qat-q4_0-w4a16-ct'
test "$revision" = '2096d38dad51a19b8e982b44241c47102a8bbb00'
weights=/srv/models/gemma-26b
test "$(cat "$weights/verified")" = "$revision"
test -s "$weights/model/config.json"
test -s "$weights/model/model.safetensors.index.json"
for n in {1..90}; do
    if [[ "$(tailscale ip -4 2>/dev/null)" == "$GPU_IP" ]]; then break; fi
    sleep 2
done
test "$(tailscale ip -4)" = "$GPU_IP"
if ! mountpoint -q /var/lib/containerd && ! mountpoint -q /var/lib/docker; then
    bash scratch.sh
fi
mountpoint -q /var/lib/containerd && mountpoint -q /var/lib/docker || exit 1
if docker container inspect vip-gemma >/dev/null 2>&1; then
    test "$(docker inspect --format '{{.Config.Image}}' vip-gemma)" = "$image"
    # Docker retains argv on restart. Refuse a previous model or launch profile.
    docker inspect --format '{{json .Args}}' vip-gemma | python3 -c '
import json, sys
args = json.load(sys.stdin)
expected = {"--model": "/weights", "--served-model-name": sys.argv[1],
            "--max-num-seqs": "8", "--max-model-len": "4096",
            "--middleware": "vip_model_compat.LegacyModel"}
if any(k not in args or args[args.index(k) + 1] != v for k,v in expected.items()):
    sys.exit("Recreate vip-gemma using the current model configuration")' "$model"
    exec docker start -a vip-gemma
fi
docker image inspect "$image" >/dev/null 2>&1 || docker pull --quiet "$image"
exec docker run --name vip-gemma --gpus all --shm-size 2g --env-file /etc/vip-gpu/inference.env \
    -e HF_HUB_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -e TRANSFORMERS_OFFLINE=1 \
    -v "$weights/model:/weights:ro" -e PYTHONPATH=/opt/vip \
    -v /etc/vip-gpu/vip_model_compat.py:/opt/vip/vip_model_compat.py:ro \
    -v /etc/vip-gpu/tls.key:/tls/key:ro -v /etc/vip-gpu/tls.crt:/tls/crt:ro \
    -p "$GPU_IP:443:8000" "$image" --model /weights --served-model-name "$model" --dtype half \
    --max-model-len 4096 --max-num-seqs 8 --gpu-memory-utilization 0.88 \
    --compilation-config '{"mode":0,"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2]}' \
    --language-model-only --tool-call-parser gemma4 --enable-auto-tool-choice \
    --middleware vip_model_compat.LegacyModel \
    --ssl-keyfile /tls/key --ssl-certfile /tls/crt --disable-uvicorn-access-log
