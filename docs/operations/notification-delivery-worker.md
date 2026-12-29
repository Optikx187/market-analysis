# Notification delivery worker

The notification gateway persists accepted event envelopes before provider
delivery. `notification-delivery-worker` claims one destination delivery at a
time, commits its lease, and performs provider I/O outside the claim
transaction. API and analysis requests therefore do not wait for Discord,
Telegram, Slack, email, or SMS.

## Run and inspect

Apply notification migration `0003_notification_delivery` before starting the
gateway or worker:

```bash
./manage migrate
docker compose up -d notification-gateway notification-delivery-worker
docker compose logs notification-delivery-worker
```

The Settings page shows queue counts, delivery errors, provider receipts,
attempt history, and dead-letter replay controls. Users with
`notifications.read` can inspect workspace delivery history. Replay requires
`notifications.write`.

The worker container health check validates the expected migration revision
and database connectivity. The process exits if startup validation fails.

## Recommendation templates

The worker renders stored `analysis.recommendation.generated` events with
provider-safe `recommendation.v1` templates. Discord, Telegram, Slack, email,
and SMS have explicit character limits. The renderer only includes allowlisted
analysis fields, normalizes control characters, preserves the research
disclaimer, and expands relative dashboard links from `PUBLIC_BASE_URL`.

The Settings delivery detail shows the exact provider preview without sending
it. Delivery attempt metadata records the template version and whether the
provider limit shortened the message. Older `1.0.0` event envelopes without a
rich recommendation record remain renderable from their summary and signal
fields.

## Retry and recovery

Retryable network, timeout, HTTP 429, HTTP 5xx, and SMTP transport failures use
bounded exponential backoff. `Retry-After` is honored up to
`NOTIFICATION_RETRY_MAX_SECONDS`. Permanent configuration errors and exhausted
attempts become dead letters.

Each source event and destination pair has a stable idempotency key. Successful
deliveries are never reclaimed. If a process stops after claiming work,
another worker can claim it after `NOTIFICATION_DELIVERY_LEASE_SECONDS`; the
expired lease is preserved as an attempt receipt.

Use `deploy/compose.multi-worker.yml` with PostgreSQL for concurrent replicas:

```bash
NOTIFICATION_WORKER_REPLICAS=2 docker compose \
  -f docker-compose.yml \
  -f deploy/compose.multi-worker.yml \
  -f deploy/compose.postgresql.yml \
  up -d
```

SQLite is supported for the single-node profile only.

## Rollback

Stop the worker and gateway, then restore the verified pre-migration database
backup and prior images. Migration `0003_notification_delivery` intentionally
has no destructive downgrade because the outbox, provider receipts, and dead
letters are operational evidence.

Never remove volumes during rollback. Never use live provider credentials in
the sandbox profile; it forces deterministic fake delivery adapters.
Rolling back to the prior image restores the generic summary renderer; stored
event envelopes and delivery history require no data rollback.
