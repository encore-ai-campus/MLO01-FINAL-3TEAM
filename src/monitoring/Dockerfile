FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir psycopg[binary]==3.3.9
COPY exporter.py runtime_snapshot.py .
ENTRYPOINT ["python", "exporter.py"]
