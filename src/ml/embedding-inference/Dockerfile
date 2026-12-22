FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false HF_HOME=/tmp/hf
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu 'torch==2.9.1+cpu' && pip install --no-cache-dir -r requirements.txt
COPY --chmod=0644 encoder.py gpu_route.py server.py embedding_metrics.py ./
USER 10001:10001
EXPOSE 8080
CMD ["python", "server.py"]
