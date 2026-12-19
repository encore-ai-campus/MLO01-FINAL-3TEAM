FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1
ARG GATEWAY_DIR=/app
WORKDIR ${GATEWAY_DIR}
RUN pip install --no-cache-dir "psycopg[binary]==3.2.5" "prometheus-client==0.22.1"
COPY encoder.py worker.py intel_gateway.py ticket_batches.py ./
RUN useradd --create-home --uid 10001 embedding
USER embedding
CMD ["python", "worker.py"]
