# Internal service authentication contract

## Boundary

Only frontend/nginx publishes a host port. It authenticates to backends as
`edge`; browsers never receive the edge token. Backend `/health` and `/ready`
routes remain unauthenticated for container orchestration. All other backend
paths require both:

- `X-Service-Identity`
- `X-Internal-Service-Token`

Tokens are compared in constant time. Missing identities, callers outside the
service allowlist, missing/weak startup configuration, and invalid tokens fail
closed.

| Receiver | Allowed callers |
| --- | --- |
| data-ingestion | edge, quant-engine, portfolio-engine |
| quant-engine | edge, portfolio-engine |
| portfolio-engine | edge, data-ingestion, quant-engine, notification-gateway |
| notification-gateway | edge, quant-engine |

The decrypted credential endpoint further limits callers to data-ingestion and
notification-gateway.

## Rotation

Each identity has an independent environment value:

- `EDGE_INTERNAL_TOKEN`
- `DATA_INGESTION_INTERNAL_TOKEN`
- `QUANT_ENGINE_INTERNAL_TOKEN`
- `PORTFOLIO_ENGINE_INTERNAL_TOKEN`
- `NOTIFICATION_GATEWAY_INTERNAL_TOKEN`

Values accept comma-separated `current,previous` tokens. To rotate without
downtime:

1. Deploy `new,old` to every receiver and caller.
2. Confirm authenticated readiness and negative cross-service tests.
3. Deploy `new` only.

Tokens must be at least 32 characters and must come from deployment secret
storage. Do not log them or place them in URLs.

## Request and browser boundaries

- Backend request bodies default to 1 MiB and are capped at 10 MiB by
  configuration.
- nginx applies a 1 MiB body limit and bounded proxy timeouts.
- CORS origins must be exact HTTP(S) origins. Wildcards, paths, query strings,
  fragments, and embedded credentials are rejected.
- Health responses contain only service name and status.

## Migration and rollback

Run `manage install` or `python scripts/setup.py` to add missing service
tokens to an existing `.env`, then restart the full Compose project. Do not
enable required mode one service at a time because callers and receivers must
rotate together.

For isolated source development only,
`INTERNAL_SERVICE_AUTH_MODE=development-disabled` restores the prior direct
API behavior. Compose defaults to `required`, and multi-worker startup rejects
the compatibility mode. Rollback must preserve edge-only port publishing and
must never expose backend ports to compensate for an authentication error.
