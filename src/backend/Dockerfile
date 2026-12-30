FROM python:3.12-slim
WORKDIR /app/backend
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# Refresh unpinned OS and Python packages on the first build of each UTC week.
ARG VIP_DEPS_EPOCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-kor tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/ .
COPY collector/mcp_client.py collector/mcp_reply.py ./collector/
COPY operator-console/ /app/operator-console/
COPY contracts/training-snapshot.json /app/contracts/
COPY monitoring/grafana/dashboards/ /app/monitoring/grafana/dashboards/
RUN DJANGO_SECRET_KEY=build-only-collectstatic python manage.py collectstatic --noinput
CMD ["uvicorn", "config.asgi:application", "--host", "0.0.0.0", "--port", "8000"]
