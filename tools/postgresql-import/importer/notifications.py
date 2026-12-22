from __future__ import annotations

import json
import uuid

from psycopg.types.json import Jsonb

from importer.common import ReadOnlySQLite, checksum, source_key, utc_datetime
from importer.report import ImportReport
from importer.target import Target

TABLE_ORDER = ("destinations", "destination_secret_bindings")


def _json_value(value: object) -> object:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _transform_row(
    source_table: str,
    row: dict[str, object],
) -> dict[str, object]:
    values = dict(row)
    for field in ("id", "tenant_id", "destination_id", "secret_reference"):
        if field in values and values[field] is not None:
            values[field] = str(uuid.UUID(str(values[field])))
    for field in ("masked_configuration", "provider_metadata"):
        if field in values:
            values[field] = _json_value(values[field])
    for field in ("enabled",):
        if field in values:
            values[field] = bool(values[field])
    for field in (
        "last_verified_at",
        "created_at",
        "updated_at",
    ):
        if values.get(field) is not None:
            values[field] = utc_datetime(values[field])[0]
    if source_table == "destination_secret_bindings":
        expected = {
            "id",
            "tenant_id",
            "destination_id",
            "ciphertext",
            "created_at",
            "updated_at",
        }
    else:
        expected = {
            "id",
            "tenant_id",
            "user_key",
            "name",
            "provider",
            "enabled",
            "secret_reference",
            "masked_configuration",
            "health_status",
            "provider_metadata",
            "last_verified_at",
            "last_error_code",
            "created_at",
            "updated_at",
        }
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
                existing = (
                    target.fetch_by_id(
                        "notifications",
                        source_table,
                        "id",
                        values["id"],
                    )
                    if target.mode == "apply"
                    else None
                )
                if existing is None and target.mode == "apply":
                    persisted_values = dict(values)
                    for field in (
                        "masked_configuration",
                        "provider_metadata",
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
                            f"target row conflicts for id {row.get('id')}"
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
                source_key(rows[-1]["id"]) if rows else None
            ),
            source_rows=table_report.source_rows,
            imported_rows=table_report.imported_rows,
            skipped_rows=table_report.skipped_rows,
            conflict_rows=table_report.conflict_rows,
            source_checksum=table_report.source_checksum,
            target_checksum=table_report.target_checksum,
        )
        target.commit()
