"""Tenant-owned watchlists and price alerts.

Revision ID: 0005_data
Revises: 0004_data
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

from app.config import settings

revision: str = "0005_data"
down_revision: str | Sequence[str] | None = "0004_data"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _legacy_rows_exist() -> bool:
    connection = op.get_bind()
    assets = connection.execute(
        sa.text("SELECT COUNT(*) FROM assets WHERE is_active IS TRUE")
    ).scalar_one()
    alerts = connection.execute(
        sa.text("SELECT COUNT(*) FROM price_alerts")
    ).scalar_one()
    return bool(assets or alerts)


def _require_confirmed_legacy_owner() -> None:
    if not settings.AUTH_ENABLED or not _legacy_rows_exist():
        return
    if not settings.LEGACY_CONFIG_OWNERSHIP_CONFIRMED:
        raise RuntimeError(
            "Legacy watchlist and price-alert ownership is ambiguous. "
            "Review LEGACY_CONFIG_OWNER_TENANT_ID and "
            "LEGACY_CONFIG_OWNER_USER_KEY, then set "
            "LEGACY_CONFIG_OWNERSHIP_CONFIRMED=true before migrating."
        )
    if (
        not settings.LEGACY_CONFIG_OWNER_TENANT_ID.strip()
        or settings.LEGACY_CONFIG_OWNER_USER_KEY.strip() == "default"
    ):
        raise RuntimeError(
            "Authenticated legacy migration requires an explicit owner. "
            "Set LEGACY_CONFIG_OWNER_TENANT_ID to the reviewed organization "
            "UUID and LEGACY_CONFIG_OWNER_USER_KEY to its registered user ID."
        )


def _create_watchlist_entries() -> None:
    inspector = inspect(op.get_bind())
    if "watchlist_entries" not in inspector.get_table_names():
        op.create_table(
            "watchlist_entries",
            sa.Column(
                "id",
                sa.Integer(),
                primary_key=True,
                autoincrement=True,
            ),
            sa.Column("tenant_id", sa.String(length=36), nullable=False),
            sa.Column("user_key", sa.String(length=120), nullable=False),
            sa.Column(
                "asset_id",
                sa.Integer(),
                sa.ForeignKey("assets.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.UniqueConstraint(
                "tenant_id",
                "user_key",
                "asset_id",
                name="uq_watchlist_entry_owner_asset",
            ),
        )
        op.create_index(
            "ix_watchlist_entries_tenant_id",
            "watchlist_entries",
            ["tenant_id"],
        )
        op.create_index(
            "ix_watchlist_entries_user_key",
            "watchlist_entries",
            ["user_key"],
        )
        op.create_index(
            "ix_watchlist_entries_asset_id",
            "watchlist_entries",
            ["asset_id"],
        )


def _add_price_alert_ownership() -> None:
    columns = {
        column["name"]
        for column in inspect(op.get_bind()).get_columns("price_alerts")
    }
    with op.batch_alter_table("price_alerts") as batch:
        if "tenant_id" not in columns:
            batch.add_column(
                sa.Column("tenant_id", sa.String(length=36), nullable=True)
            )
        if "user_key" not in columns:
            batch.add_column(
                sa.Column("user_key", sa.String(length=120), nullable=True)
            )

    op.get_bind().execute(
        sa.text(
            "UPDATE price_alerts "
            "SET tenant_id = COALESCE(tenant_id, :tenant_id), "
            "user_key = COALESCE(user_key, :user_key)"
        ),
        {
            "tenant_id": settings.legacy_config_owner_tenant_id,
            "user_key": settings.LEGACY_CONFIG_OWNER_USER_KEY.strip(),
        },
    )

    columns = {
        column["name"]: column
        for column in inspect(op.get_bind()).get_columns("price_alerts")
    }
    with op.batch_alter_table("price_alerts") as batch:
        if columns["tenant_id"]["nullable"]:
            batch.alter_column(
                "tenant_id",
                existing_type=sa.String(length=36),
                nullable=False,
            )
        if columns["user_key"]["nullable"]:
            batch.alter_column(
                "user_key",
                existing_type=sa.String(length=120),
                nullable=False,
            )

    indexes = {
        index["name"]
        for index in inspect(op.get_bind()).get_indexes("price_alerts")
    }
    if "ix_price_alerts_tenant_id" not in indexes:
        op.create_index(
            "ix_price_alerts_tenant_id",
            "price_alerts",
            ["tenant_id"],
        )
    if "ix_price_alerts_user_key" not in indexes:
        op.create_index(
            "ix_price_alerts_user_key",
            "price_alerts",
            ["user_key"],
        )


def _backfill_watchlist() -> None:
    op.get_bind().execute(
        sa.text(
            """
            INSERT INTO watchlist_entries (
                tenant_id, user_key, asset_id, created_at
            )
            SELECT
                CAST(:tenant_id AS VARCHAR(36)),
                CAST(:user_key AS VARCHAR(120)),
                assets.id,
                CURRENT_TIMESTAMP
            FROM assets
            WHERE assets.is_active IS TRUE
              AND NOT EXISTS (
                  SELECT 1
                  FROM watchlist_entries
                  WHERE watchlist_entries.tenant_id =
                        CAST(:tenant_id AS VARCHAR(36))
                    AND watchlist_entries.user_key =
                        CAST(:user_key AS VARCHAR(120))
                    AND watchlist_entries.asset_id = assets.id
              )
            """
        ),
        {
            "tenant_id": settings.legacy_config_owner_tenant_id,
            "user_key": settings.LEGACY_CONFIG_OWNER_USER_KEY.strip(),
        },
    )


def upgrade() -> None:
    _require_confirmed_legacy_owner()
    _create_watchlist_entries()
    _add_price_alert_ownership()
    _backfill_watchlist()


def downgrade() -> None:
    raise RuntimeError(
        "Tenant ownership is destructive to downgrade. "
        "Restore the verified pre-migration backup instead."
    )
