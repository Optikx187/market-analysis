# PostgreSQL durable-state contract

Issue [#90](https://github.com/Optikx187/market-analysis/issues/90)
defines the relational boundary that later service-specific PostgreSQL
conversions must implement. It does not migrate production data or change the
current SQLite runtime.

## Decisions

- [ADR 0001: Logical schemas and ownership](adr-0001-logical-schemas.md)
- [ADR 0002: Identifiers, tenancy, and time](adr-0002-identifiers-tenancy-time.md)
- [ADR 0003: Financial precision and rounding](adr-0003-financial-precision.md)
- [ADR 0004: Indexing, retention, and partitioning](adr-0004-indexing-retention-partitioning.md)

## Executable contract

- [`contracts/postgresql/schema.sql`](../../../contracts/postgresql/schema.sql)
  is a non-runtime PostgreSQL 16 DDL prototype.
- [`contracts/postgresql/verify.sql`](../../../contracts/postgresql/verify.sql)
  checks exact decimals, UTC timestamps, uniqueness, tenancy keys, and
  representative index eligibility.
- [`contracts/postgresql/financial-fields.json`](../../../contracts/postgresql/financial-fields.json)
  maps every currently persisted SQLAlchemy `Float` field to a durable decimal
  domain and conversion rule.

Run the prototype against an isolated PostgreSQL 16 container:

```bash
python scripts/verify_postgresql_contract.py
```

The verifier does not publish a host port, does not use application
credentials, and always removes its container. It is a contract check, not a
production migration.

## Boundary for later tickets

Issues #91 through #94 implement service conversion and read-only,
checkpointed import/reconciliation. Issue #95 owns PostgreSQL maintenance,
backup, and restore policy. They must preserve these decisions or supersede
them with a reviewed ADR. In particular:

- application-generated UUIDv7 identifiers must not be replaced by local
  sequence identifiers;
- durable financial values must not be persisted as binary floating point;
- market-data identity must use canonical instruments plus provider mappings,
  not ticker strings alone;
- tenant-owned rows must carry `tenant_id` and the relevant owner key;
- candle writes must preserve the declared natural uniqueness boundary;
- live-order authorization must remain synchronous and fail closed rather than
  depend on the future event broker.

The import implementation is `tools/postgresql-import/`, exposed through
`manage import-postgresql`. Dry-run mode writes no domain records. Apply mode
requires a verified backup, records stable mappings and table checkpoints in
`operations`, preserves unsupported alert rows explicitly, and never changes
runtime storage flags. Cutover requires a reconciled report and remains an
operator-controlled step.

The quant-engine `0003_research` migration adds durable scanner
configuration, runs, expiring worker leases, opportunity actions, and
notification receipts. The API owns no scheduler loop. Dedicated
`quant-scanner-worker` replicas use PostgreSQL row locking with
`SKIP LOCKED`; the SQLite transition profile uses serialized
`BEGIN IMMEDIATE` claims for a simple single-host installation. Research
import preserves this scanner state during a later PostgreSQL cutover.
The additive `0004_research` migration records scanner-worker heartbeats and
current lease correlation so multi-worker health remains visible across API
and worker restarts.
The additive `0005_research` migration makes analysis definitions/versioned
schemas, user selections, normalized research events, evidence, lineage, and
expiry durable without coupling modules to notification or execution code.
The additive `0006_research` migration stores immutable multi-horizon
recommendation records with audience, strategy/module/data lineage, expiry,
trade-plan assumptions, rationale, and delivery state. Current records are a
query-time projection: a newer record supersedes an older record for the same
module, asset, and horizon, while expiry prevents stale records from being
presented as current. PostgreSQL and SQLite use the same contract.
The additive `0007_research` migration adds structured tenant analysis
subscriptions and immutable scheduled-job evidence. Selection updates are
revisioned, disabled subscriptions stop producing jobs without removing prior
runs or jobs, and each job freezes tenant, user, module version, watchlist
scope, asset classes, horizons, thresholds, and schedule context.

Rollback disables subscription schedules first, then returns the application
to the prior image while retaining the additive columns and immutable job
table. Do not downgrade the research schema or delete job history; use the
verified pre-migration backup only when a full database restoration is
required.

The operations implementation is `tools/postgresql-operations/`, exposed
through the `manage postgres-*` commands. It provides extension-free logical
backup manifests, isolated restore drills, growth and active-query reporting,
allowlisted `VACUUM (ANALYZE)`, and dry-run-first bounded candle retention.
Retention apply requires a fresh backup whose revisions and exact table counts
still match the active database. Trade, order, fill, journal, live-execution,
and import evidence is not in a deletion path. Aurora backup/PITR remains an
additional recovery layer rather than a substitute for logical restore and
application reconciliation.
