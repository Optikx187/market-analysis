"""Durable notification outbox, delivery leases, and receipts.

Revision ID: 0003_notification_delivery
Revises: 0002_notification_routing
"""

from collections.abc import Sequence

from alembic import op

from database import Base
import models  # noqa: F401

revision: str = "0003_notification_delivery"
down_revision: str | Sequence[str] | None = "0002_notification_routing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    raise RuntimeError(
        "Notification outbox and delivery history are not downgraded in "
        "place. Restore the verified pre-migration backup instead."
    )
