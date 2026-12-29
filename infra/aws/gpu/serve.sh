#!/bin/bash
set -euo pipefail
cd /etc/vip-gpu
test -s inference.env
mountpoint -q /srv/models
mountpoint -q /opt/dlami/nvme
for n in {1..90}; do
    if [[ "$(tailscale ip -4 2>/dev/null)" == "$GPU_IP" ]];then break; fi
    sleep 2
done
test "$(tailscale ip -4)" = "$GPU_IP"
if ! mountpoint -q /var/lib/containerd && ! mountpoint -q /var/lib/docker;then
    bash scratch.sh
fi
mountpoint -q /var/lib/containerd && mountpoint -q /var/lib/docker || exit 1
if docker container inspect vip-gemma >/dev/null 2>&1;then
    test "$(docker inspect --format '{{.Config.Image}}' vip-gemma)" = "$image"
    # docker start preserves the previous command line. Never report a stale
    # container as a successful upgrade after changing the sequence limit.
    docker inspect --format '{{json .Args}}' vip-gemma | python3 -c '
import json, sys
args = json.load(sys.stdin)
if args[args.index("--max-num-seqs")+1] != "8":
    sys.exit("Recreate vip-gemma with --max-num-seqs 8 before starting")'
    exec docker start -a vip-gemma
fi
docker image inspect "$image" >/dev/null 2>&1 || docker pull --quiet "$image"
exec docker run --name vip-gemma --gpus all --shm-size 2g --env-file /etc/vip-gpu/inference.env \
    -e HF_HUB_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -v /srv/models:/root/.cache/huggingface \
    -v /etc/vip-gpu/tls.key:/tls/key:ro -v /etc/vip-gpu/tls.crt:/tls/crt:ro \
    -p "$GPU_IP:443:8000" "$image" --model "$model" --revision "$revision" --dtype half \
    --max-model-len 4096 --max-num-seqs 8 --gpu-memory-utilization 0.88 --compilation-config '{"mode":0,"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2]}' \
    --language-model-only --tool-call-parser gemma4 --enable-auto-tool-choice \
    --ssl-keyfile /tls/key --ssl-certfile /tls/crt --disable-uvicorn-access-log
