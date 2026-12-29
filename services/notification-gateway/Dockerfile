FROM python:3.12-slim

WORKDIR /app

COPY services/notification-gateway/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY services/notification-gateway/main.py .
COPY services/notification-gateway/bot.py .
COPY services/notification-gateway/config.py .
COPY services/notification-gateway/credentials.py .
COPY services/notification-gateway/credential_store.py .
COPY services/notification-gateway/database.py .
COPY services/notification-gateway/destination_adapters.py .
COPY services/notification-gateway/destinations.py .
COPY services/notification-gateway/delivery.py .
COPY services/notification-gateway/delivery_store.py .
COPY services/notification-gateway/delivery_worker.py .
COPY services/notification-gateway/delivery_worker_healthcheck.py .
COPY services/notification-gateway/routing.py .
COPY services/notification-gateway/models.py .
COPY services/notification-gateway/migration_state.py .
COPY services/notification-gateway/event_contracts.py .
COPY services/notification-gateway/notification_templates.py .
COPY services/notification-gateway/service_auth.py .
COPY services/notification-gateway/alembic.ini .
COPY services/notification-gateway/migrations ./migrations
COPY schemas/events/v1 /app/schemas/events/v1

EXPOSE 8003

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8003"]
