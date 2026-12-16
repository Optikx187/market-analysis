"""Tenant-owned notification destinations and encrypted secret bindings.

Revision ID: 0001_notifications
Revises:
"""

from collections.abc import Sequence

from alembic import op

from database import Base
import models  # noqa: F401

revision: str = "0001_notifications"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("CREATE SCHEMA IF NOT EXISTS notifications")
    Base.metadata.create_all(bind=connection, checkfirst=True)


def downgrade() -> None:
    raise RuntimeError(
        "Notification destination secrets and verification history are not "
        "downgraded in place. Restore the verified pre-migration backup instead."
    )
