import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from config import settings
from database import Base


POSTGRESQL_STORAGE = settings.NOTIFICATION_DATABASE_URL.startswith(
    "postgresql"
)
SCHEMA = "notifications" if POSTGRESQL_STORAGE else None
TABLE_ARGS = {"schema": SCHEMA} if SCHEMA else {}


class NotificationDestination(Base):
    __tablename__ = "destinations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "name",
            name="uq_notification_destinations_tenant_name",
        ),
        Index(
            "idx_notification_destinations_tenant_provider",
            "tenant_id",
            "provider",
        ),
        TABLE_ARGS,
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(index=True)
    user_key: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(120))
    provider: Mapped[str] = mapped_column(String(30))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    secret_reference: Mapped[uuid.UUID] = mapped_column(unique=True)
    masked_configuration: Mapped[dict] = mapped_column(JSON)
    health_status: Mapped[str] = mapped_column(
        String(30),
        default="unverified",
    )
    provider_metadata: Mapped[dict] = mapped_column(JSON, default=dict)
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error_code: Mapped[str | None] = mapped_column(
        String(80),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    secret: Mapped["NotificationDestinationSecret"] = relationship(
        back_populates="destination",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )


class NotificationDestinationSecret(Base):
    __tablename__ = "destination_secret_bindings"
    __table_args__ = (
        Index(
            "idx_notification_destination_secrets_tenant",
            "tenant_id",
        ),
        TABLE_ARGS,
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(index=True)
    destination_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            f"{SCHEMA + '.' if SCHEMA else ''}destinations.id",
            ondelete="CASCADE",
        ),
        unique=True,
    )
    ciphertext: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    destination: Mapped[NotificationDestination] = relationship(
        back_populates="secret",
    )
