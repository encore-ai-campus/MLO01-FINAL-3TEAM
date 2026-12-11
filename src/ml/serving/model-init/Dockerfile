FROM python:3.12-slim-bookworm

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR=false

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY fetch_model.py .

USER 10001:10001
ENTRYPOINT ["python", "/app/fetch_model.py"]
