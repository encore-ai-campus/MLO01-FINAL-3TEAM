FROM tailscale/tailscale:v1.90.8 AS tailscale
FROM pytorch/pytorch:2.9.1-cuda12.8-cudnn9-runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false HF_HOME=/tmp/hf
WORKDIR /opt/vip
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscaled /usr/local/bin/
RUN python -m pip install --no-cache-dir 'runpod==2.5.0' 'requests[socks]>=2.32,<3' 'transformers==4.57.3' 'sentence-transformers==5.1.2' 'torch==2.9.1' && python -m pip check
COPY models/ models/
COPY voc_models/ voc_models/
COPY encoder.py gpu_worker.py tailnet.py ./
ENTRYPOINT ["python", "-B", "gpu_worker.py"]
