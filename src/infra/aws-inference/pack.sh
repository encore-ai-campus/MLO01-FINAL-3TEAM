#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
out=${1:?absolute staging directory}
[[ "$out" == /* ]]
mkdir -p "$out/voc_models"
cp ticket_gpu.py weights.sha256 ../../workers/embedding/encoder.py ../../../infra/aws/ticket-gpu/runtime/{vip-ticket.service,activate.sh} "$out/"
cp ../../ml/serving/voc_models/*.py "$out/voc_models/"
