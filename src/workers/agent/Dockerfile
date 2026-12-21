FROM python:3.12-slim
WORKDIR /app/src
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src:/app/src/backend
COPY workers/agent/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY workers/agent workers/agent
COPY backend/apps/skills backend/apps/skills
COPY backend/apps/tickets/delivery.py backend/apps/tickets/gmail_reply.py backend/apps/tickets/
USER 65532:65532
CMD ["python","-m","workers.agent"]
