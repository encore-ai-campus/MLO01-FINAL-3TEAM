FROM python:3.12-slim
WORKDIR /app/src
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src:/app/src/backend
COPY workers/agent/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY workers/agent workers/agent
COPY backend/apps/skills backend/apps/skills
COPY backend/config/database.py backend/config/timing.py backend/config/embedding_settings.py backend/config/service_settings.py backend/config/
COPY backend/apps/chat/customer_policy.py backend/apps/chat/repository.py backend/apps/chat/original_column.py backend/apps/chat/
COPY backend/apps/semantic/__init__.py backend/apps/semantic/client.py backend/apps/semantic/chunking.py backend/apps/semantic/ticket_text.py backend/apps/semantic/
COPY backend/apps/tickets/delivery.py backend/apps/tickets/gmail_reply.py backend/apps/tickets/
USER 65532:65532
CMD ["python","-m","workers.agent"]
