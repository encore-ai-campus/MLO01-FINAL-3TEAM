#!/usr/bin/env bash
# Serve only the local, pinned model. No public interface, automatic downloads or telemetry.
set -euo pipefail
cd "${1:?usage: bash serve_local.sh /path/to/local-gemma}"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1
export HF_HUB_DISABLE_TELEMETRY=1 OMP_NUM_THREADS=4
export PATH="$PWD/venv/bin:$PATH"
if [[ -x "$PWD/compiler/bin/x86_64-conda-linux-gnu-gcc" ]]; then
    export CC="$PWD/compiler/bin/x86_64-conda-linux-gnu-gcc"
    export CXX="$PWD/compiler/bin/x86_64-conda-linux-gnu-g++"
    export PATH="$PWD/compiler/bin:$PATH"
fi
test -x venv/bin/vllm
echo 'cfbd3d2f1cd71bd471c37fe2bf8546d5028d41e5736f64e1ca6c6b8893125503  model/model.safetensors' | sha256sum -c -
exec venv/bin/vllm serve "$PWD/model" --served-model-name gemma-4-E4B-it \
    --host 127.0.0.1 --port 18317 --language-model-only --dtype bfloat16 \
    --max-model-len 4096 --max-num-seqs 1 --max-num-batched-tokens 512 \
    --cpu-offload-gb 4 --gpu-memory-utilization 0.84 --enforce-eager \
    --enable-prefix-caching --enable-auto-tool-choice --tool-call-parser gemma4
