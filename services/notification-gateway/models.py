import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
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
        UniqueConstraint(
            "id",
            "tenant_id",
            name="uq_notification_destinations_id_tenant",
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


class NotificationRoutingPolicy(Base):
    __tablename__ = "routing_policies"
    __table_args__ = (TABLE_ARGS,)

    tenant_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_key: Mapped[str] = mapped_column(String(128))
    unmatched_behavior: Mapped[str] = mapped_column(
        String(30),
        default="drop",
    )
    timezone: Mapped[str] = mapped_column(String(80), default="UTC")
    quiet_hours_start: Mapped[str | None] = mapped_column(
        String(5),
        nullable=True,
    )
    quiet_hours_end: Mapped[str | None] = mapped_column(
        String(5),
        nullable=True,
    )
    critical_bypass_quiet_hours: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
    )
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=0)
    deduplication_window_seconds: Mapped[int] = mapped_column(
        Integer,
        default=300,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationRoutingRule(Base):
    __tablename__ = "routing_rules"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "name",
            name="uq_notification_routing_rules_tenant_name",
        ),
        UniqueConstraint(
            "tenant_id",
            "priority",
            name="uq_notification_routing_rules_tenant_priority",
        ),
        UniqueConstraint(
            "id",
            "tenant_id",
            name="uq_notification_routing_rules_id_tenant",
        ),
        Index(
            "idx_notification_routing_rules_tenant_order",
            "tenant_id",
            "priority",
        ),
        TABLE_ARGS,
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(index=True)
    user_key: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(120))
    priority: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    conditions: Mapped[dict] = mapped_column(JSON, default=dict)
    cooldown_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    deduplication_window_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationRoutingRuleDestination(Base):
    __tablename__ = "routing_rule_destinations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["rule_id", "tenant_id"],
            [
                f"{SCHEMA + '.' if SCHEMA else ''}routing_rules.id",
                f"{SCHEMA + '.' if SCHEMA else ''}routing_rules.tenant_id",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["destination_id", "tenant_id"],
            [
                f"{SCHEMA + '.' if SCHEMA else ''}destinations.id",
                f"{SCHEMA + '.' if SCHEMA else ''}destinations.tenant_id",
            ],
            ondelete="CASCADE",
        ),
        TABLE_ARGS,
    )

    rule_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    destination_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)


class NotificationRoutingDefaultDestination(Base):
    __tablename__ = "routing_default_destinations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id"],
            [
                f"{SCHEMA + '.' if SCHEMA else ''}"
                "routing_policies.tenant_id",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["destination_id", "tenant_id"],
            [
                f"{SCHEMA + '.' if SCHEMA else ''}destinations.id",
                f"{SCHEMA + '.' if SCHEMA else ''}destinations.tenant_id",
            ],
            ondelete="CASCADE",
        ),
        TABLE_ARGS,
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    destination_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)


class NotificationOutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "source_event_id",
            name="uq_notification_outbox_source_event",
        ),
        UniqueConstraint(
            "id",
            "tenant_id",
            name="uq_notification_outbox_id_tenant",
        ),
        Index(
            "idx_notification_outbox_tenant_status",
            "tenant_id",
            "status",
            "created_at",
        ),
        Index(
            "idx_notification_outbox_deduplication",
            "tenant_id",
            "deduplication_key",
            "created_at",
        ),
        TABLE_ARGS,
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(index=True)
    user_key: Mapped[str] = mapped_column(String(128))
    source_event_id: Mapped[str] = mapped_column(String(200))
    event_type: Mapped[str] = mapped_column(String(160))
    event_payload: Mapped[dict] = mapped_column(JSON)
    subject: Mapped[str | None] = mapped_column(String(300), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    deduplication_key: Mapped[str] = mapped_column(String(300))
    deduplication_window_seconds: Mapped[int] = mapped_column(Integer)
    cooldown_seconds: Mapped[int] = mapped_column(Integer)
    routing_outcome: Mapped[str] = mapped_column(String(30))
    matched_rule_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    routing_reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30))
    destination_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class NotificationDelivery(Base):
    __tablename__ = "deliveries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["outbox_event_id", "tenant_id"],
            [
                f"{SCHEMA + '.' if SCHEMA else ''}outbox_events.id",
                f"{SCHEMA + '.' if SCHEMA else ''}outbox_events.tenant_id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name="uq_notification_delivery_idempotency",
        ),
        UniqueConstraint(
            "id",
            "tenant_id",
            name="uq_notification_deliveries_id_tenant",
        ),
        Index(
            "idx_notification_deliveries_claim",
            "status",
            "available_at",
            "lease_expires_at",
            "created_at",
        ),
        Index(
            "idx_notification_deliveries_tenant_status",
            "tenant_id",
            "status",
            "created_at",
        ),
        TABLE_ARGS,
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    outbox_event_id: Mapped[uuid.UUID] = mapped_column(index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(index=True)
    destination_id: Mapped[uuid.UUID] = mapped_column(index=True)
    destination_name: Mapped[str] = mapped_column(String(120))
    provider: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(30))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(
        String(200),
        nullable=True,
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(400))
    provider_message_id: Mapped[str | None] = mapped_column(
        String(300),
        nullable=True,
    )
    provider_response: Mapped[dict] = mapped_column(JSON, default=dict)
    last_error_code: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )
    last_error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    dead_lettered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    replay_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationDeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["delivery_id", "tenant_id"],
            [
                f"{SCHEMA + '.' if SCHEMA else ''}deliveries.id",
                f"{SCHEMA + '.' if SCHEMA else ''}deliveries.tenant_id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "delivery_id",
            "attempt_number",
            name="uq_notification_delivery_attempt_number",
        ),
        Index(
            "idx_notification_delivery_attempts_tenant",
            "tenant_id",
            "completed_at",
        ),
        TABLE_ARGS,
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    delivery_id: Mapped[uuid.UUID] = mapped_column(index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(index=True)
    attempt_number: Mapped[int] = mapped_column(Integer)
    worker_id: Mapped[str] = mapped_column(String(200))
    outcome: Mapped[str] = mapped_column(String(30))
    provider_message_id: Mapped[str | None] = mapped_column(
        String(300),
        nullable=True,
    )
    provider_response: Mapped[dict] = mapped_column(JSON, default=dict)
    error_code: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_after_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
