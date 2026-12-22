"""Tenant notification routing policies and ordered rules.

Revision ID: 0002_notification_routing
Revises: 0001_notifications
"""

from collections.abc import Sequence

from alembic import op

from database import Base
import models  # noqa: F401

revision: str = "0002_notification_routing"
down_revision: str | Sequence[str] | None = "0001_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    schema = "notifications" if connection.dialect.name == "postgresql" else None
    op.create_index(
        "uq_notification_destinations_id_tenant",
        "destinations",
        ["id", "tenant_id"],
        unique=True,
        schema=schema,
        if_not_exists=True,
    )
    Base.metadata.create_all(bind=connection, checkfirst=True)


def downgrade() -> None:
    raise RuntimeError(
        "Notification routing policies are not downgraded in place. Restore "
        "the verified pre-migration backup instead."
    )
