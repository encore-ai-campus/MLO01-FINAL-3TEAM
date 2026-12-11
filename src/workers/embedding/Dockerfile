FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.9.1 \
    && pip install --no-cache-dir "sentence-transformers==5.1.2" "transformers==4.57.3" "psycopg[binary]==3.2.5"
COPY encoder.py worker.py ./
RUN useradd --create-home --uid 10001 embedding
USER embedding
CMD ["python", "worker.py"]
