FROM python:3.12-slim
WORKDIR /app/src
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY infra/channel_probe/requirements.txt /tmp/probe-requirements.txt
COPY collector/requirements.txt /tmp/collector-requirements.txt
RUN pip install --no-cache-dir -r /tmp/probe-requirements.txt -r /tmp/collector-requirements.txt "cryptography>=46,<50"
COPY infra/channel_probe/ /app/src/infra/channel_probe/
COPY collector/ /app/src/collector/
