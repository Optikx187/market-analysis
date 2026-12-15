# Tenant-owned configuration

Watchlist entries and price alerts belong to one organization and one user.
The asset catalog and market candles remain shared so identical provider data
is not duplicated for every workspace.

## Authorization matrix

| Route family | Read permission | Write permission | Ownership filter |
| --- | --- | --- | --- |
| `/api/assets` and watchlist-derived status, quality, earnings, import/export | `watchlist.read` | `watchlist.write` | `tenant_id` + `user_key` |
| `/api/price-alerts` | `price_alerts.read` | `price_alerts.write` | `tenant_id` + `user_key` |
| `/api/candles`, `/api/quotes`, `/api/symbols` | Shared market-data access | Not applicable | Global asset/candle catalog |

Authenticated edge requests must carry a bearer token and
`X-Organization-Id`. Data ingestion asks portfolio-engine to verify the token,
active membership, and required permission before querying owned records.
`viewer` has read access; the other current organization roles have read/write
access. Missing memberships and cross-organization identifiers are denied.

Authenticated quant-engine and portfolio-engine calls carry explicit
`X-Organization-Id` and `X-User-Key` headers. Their trusted scoped service
identities are limited to read access for this resource family. In
auth-disabled single-operator mode, only `PORTFOLIO_TENANT_ID` and user
`default` are accepted.

## Migration and rollback

Migration `0005_data` creates tenant-owned watchlist rows and adds ownership
columns to price alerts. Existing active assets and alerts are ambiguous in an
authenticated installation, so the upgrade fails until an operator reviews:

```dotenv
LEGACY_CONFIG_OWNER_TENANT_ID=<organization UUID>
LEGACY_CONFIG_OWNER_USER_KEY=<user key>
LEGACY_CONFIG_OWNERSHIP_CONFIRMED=true
```

Keep confirmation false until the owner is verified. Back up the database
before migration. Ownership cannot be removed without losing isolation
information; rollback requires restoring that verified pre-migration backup.
