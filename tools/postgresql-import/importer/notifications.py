from __future__ import annotations

import json
import uuid

from psycopg.types.json import Jsonb

from importer.common import ReadOnlySQLite, checksum, source_key, utc_datetime
from importer.report import ImportReport
from importer.target import Target

TABLE_ORDER = (
    "destinations",
    "destination_secret_bindings",
    "routing_policies",
    "routing_rules",
    "routing_rule_destinations",
    "routing_default_destinations",
    "outbox_events",
    "deliveries",
    "delivery_attempts",
)

TABLE_KEYS = {
    "destinations": ("id",),
    "destination_secret_bindings": ("id",),
    "routing_policies": ("tenant_id",),
    "routing_rules": ("id",),
    "routing_rule_destinations": (
        "rule_id",
        "destination_id",
        "tenant_id",
    ),
    "routing_default_destinations": ("tenant_id", "destination_id"),
    "outbox_events": ("id",),
    "deliveries": ("id",),
    "delivery_attempts": ("id",),
}

EXPECTED_COLUMNS = {
    "destinations": {
        "id", "tenant_id", "user_key", "name", "provider", "enabled",
        "secret_reference", "masked_configuration", "health_status",
        "provider_metadata", "last_verified_at", "last_error_code",
        "created_at", "updated_at",
    },
    "destination_secret_bindings": {
        "id", "tenant_id", "destination_id", "ciphertext", "created_at",
        "updated_at",
    },
    "routing_policies": {
        "tenant_id", "user_key", "unmatched_behavior", "timezone",
        "quiet_hours_start", "quiet_hours_end",
        "critical_bypass_quiet_hours", "cooldown_seconds",
        "deduplication_window_seconds", "created_at", "updated_at",
    },
    "routing_rules": {
        "id", "tenant_id", "user_key", "name", "priority", "enabled",
        "conditions", "cooldown_seconds", "deduplication_window_seconds",
        "created_at", "updated_at",
    },
    "routing_rule_destinations": {
        "rule_id", "destination_id", "tenant_id",
    },
    "routing_default_destinations": {"tenant_id", "destination_id"},
    "outbox_events": {
        "id", "tenant_id", "user_key", "source_event_id", "event_type",
        "event_payload", "subject", "message", "deduplication_key",
        "deduplication_window_seconds", "cooldown_seconds",
        "routing_outcome", "matched_rule_id", "routing_reason", "status",
        "destination_count", "created_at", "updated_at", "completed_at",
    },
    "deliveries": {
        "id", "outbox_event_id", "tenant_id", "destination_id",
        "destination_name", "provider", "status", "attempt_count",
        "max_attempts", "available_at", "lease_owner", "lease_expires_at",
        "idempotency_key", "provider_message_id", "provider_response",
        "last_error_code", "last_error_message", "last_attempt_at",
        "completed_at", "dead_lettered_at", "replay_count", "created_at",
        "updated_at",
    },
    "delivery_attempts": {
        "id", "delivery_id", "tenant_id", "attempt_number", "worker_id",
        "outcome", "provider_message_id", "provider_response", "error_code",
        "error_message", "retry_after_seconds", "started_at",
        "completed_at",
    },
}


def _json_value(value: object) -> object:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _transform_row(
    source_table: str,
    row: dict[str, object],
) -> dict[str, object]:
    values = dict(row)
    for field in (
        "id",
        "tenant_id",
        "destination_id",
        "secret_reference",
        "rule_id",
        "outbox_event_id",
        "delivery_id",
        "matched_rule_id",
    ):
        if field in values and values[field] is not None:
            values[field] = str(uuid.UUID(str(values[field])))
    for field in (
        "masked_configuration",
        "provider_metadata",
        "conditions",
        "event_payload",
        "provider_response",
    ):
        if field in values:
            values[field] = _json_value(values[field])
    for field in ("enabled", "critical_bypass_quiet_hours"):
        if field in values:
            values[field] = bool(values[field])
    for field in (
        "last_verified_at",
        "available_at",
        "lease_expires_at",
        "last_attempt_at",
        "completed_at",
        "dead_lettered_at",
        "started_at",
        "created_at",
        "updated_at",
    ):
        if values.get(field) is not None:
            values[field] = utc_datetime(values[field])[0]
    expected = EXPECTED_COLUMNS[source_table]
    unexpected = set(values) - expected
    if unexpected:
        raise ValueError(
            f"unexpected columns: {', '.join(sorted(unexpected))}"
        )
    missing = expected - set(values)
    if missing:
        raise ValueError(f"missing columns: {', '.join(sorted(missing))}")
    return values


def import_notifications(
    source: ReadOnlySQLite,
    target: Target,
    report: ImportReport,
) -> None:
    source_tables = set(source.tables())
    unexpected = source_tables - set(TABLE_ORDER)
    if unexpected:
        report.decisions.append(
            "Notification source has unmapped tables: "
            + ", ".join(sorted(unexpected))
        )
    missing = set(TABLE_ORDER) - source_tables
    if missing:
        report.errors.append(
            "Notification source is missing tables: "
            + ", ".join(sorted(missing))
        )
        return
    for source_table in TABLE_ORDER:
        rows = source.rows(source_table)
        table_report = report.table("notifications", source_table)
        table_report.source_rows = len(rows)
        table_report.source_checksum = checksum(rows)
        transformed_rows: list[dict[str, object]] = []
        for row in rows:
            try:
                values = _transform_row(source_table, row)
                transformed_rows.append(values)
                key_values = {
                    column: values[column]
                    for column in TABLE_KEYS[source_table]
                }
                existing = (
                    target.fetch_by_columns(
                        "notifications",
                        source_table,
                        key_values,
                    )
                    if target.mode == "apply"
                    else None
                )
                if existing is None and target.mode == "apply":
                    persisted_values = dict(values)
                    for field in (
                        "masked_configuration",
                        "provider_metadata",
                        "conditions",
                        "event_payload",
                        "provider_response",
                    ):
                        if field in persisted_values:
                            persisted_values[field] = Jsonb(
                                persisted_values[field]
                            )
                    target.insert(
                        "notifications",
                        source_table,
                        persisted_values,
                    )
                    table_report.imported_rows += 1
                elif existing is None:
                    table_report.imported_rows += 1
                else:
                    comparable = {
                        key: existing[key]
                        for key in values
                        if key in existing
                    }
                    if checksum(comparable) != checksum(values):
                        raise ValueError(
                            "target row conflicts for key "
                            f"{source_key(key_values)}"
                        )
                    table_report.skipped_rows += 1
            except (KeyError, TypeError, ValueError) as error:
                target.rollback()
                table_report.conflict_rows += 1
                report.errors.append(
                    f"notifications.{source_table} row "
                    f"{row.get('id')}: {error}"
                )
        table_report.target_checksum = checksum(transformed_rows)
        if target.mode == "apply":
            target_count = target.count("notifications", source_table)
            if target_count != len(rows):
                report.errors.append(
                    f"notifications.{source_table} target count mismatch: "
                    f"source={len(rows)}, target={target_count}"
                )
        target.update_progress(
            source_store="notifications",
            source_table=source_table,
            status="failed" if table_report.conflict_rows else "completed",
            last_source_key=(
                source_key(
                    {
                        column: rows[-1][column]
                        for column in TABLE_KEYS[source_table]
                    }
                )
                if rows
                else None
            ),
            source_rows=table_report.source_rows,
            imported_rows=table_report.imported_rows,
            skipped_rows=table_report.skipped_rows,
            conflict_rows=table_report.conflict_rows,
            source_checksum=table_report.source_checksum,
            target_checksum=table_report.target_checksum,
        )
        target.commit()
