from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from models import (
    NotificationDelivery,
    NotificationDeliveryAttempt,
    NotificationOutboxEvent,
)
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession


ACTIVE_DELIVERY_STATUSES = ("queued", "retry_scheduled", "running")


@dataclass(frozen=True)
class DeliveryResult:
    provider_message_id: str
    provider_response: dict[str, object]


def utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def retry_delay_seconds(
    *,
    attempt_count: int,
    base_seconds: int,
    maximum_seconds: int,
    retry_after_seconds: int | None = None,
) -> int:
    exponential = min(
        maximum_seconds,
        base_seconds * (2 ** max(0, attempt_count - 1)),
    )
    if retry_after_seconds is None:
        return exponential
    return min(maximum_seconds, max(exponential, retry_after_seconds))


async def claim_next_delivery(
    db: AsyncSession,
    owner: str,
    *,
    now: datetime | None = None,
    lease_seconds: int = 120,
) -> NotificationDelivery | None:
    current = utc_now(now)
    expires = current + timedelta(seconds=lease_seconds)
    bind = db.get_bind()
    if bind.dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))

    expired_statement = select(NotificationDelivery).where(
        NotificationDelivery.status == "running",
        NotificationDelivery.lease_expires_at <= current,
        NotificationDelivery.attempt_count
        >= NotificationDelivery.max_attempts,
    )
    if bind.dialect.name == "postgresql":
        expired_statement = expired_statement.with_for_update(
            skip_locked=True
        )
    expired_rows = (await db.scalars(expired_statement)).all()
    for expired in expired_rows:
        db.add(
            NotificationDeliveryAttempt(
                id=uuid.uuid4(),
                delivery_id=expired.id,
                tenant_id=expired.tenant_id,
                attempt_number=expired.attempt_count,
                worker_id=expired.lease_owner or "unknown-worker",
                outcome="lease_expired",
                provider_message_id=None,
                provider_response={},
                error_code="lease_expired",
                error_message=(
                    "Worker lease expired after the final delivery attempt"
                ),
                retry_after_seconds=0,
                started_at=utc_now(expired.last_attempt_at),
                completed_at=current,
            )
        )
        expired.status = "dead_letter"
        expired.lease_owner = None
        expired.lease_expires_at = None
        expired.last_error_code = "lease_expired"
        expired.last_error_message = (
            "Delivery exhausted its attempts after a worker lease expired"
        )
        expired.dead_lettered_at = current
        expired.updated_at = current
    await db.flush()
    for outbox_event_id in {
        expired.outbox_event_id for expired in expired_rows
    }:
        await _reconcile_outbox(db, outbox_event_id, now=current)

    eligible = or_(
        and_(
            NotificationDelivery.status.in_(("queued", "retry_scheduled")),
            NotificationDelivery.available_at <= current,
        ),
        and_(
            NotificationDelivery.status == "running",
            NotificationDelivery.lease_expires_at <= current,
        ),
    )
    statement = (
        select(NotificationDelivery)
        .where(
            eligible,
            NotificationDelivery.attempt_count
            < NotificationDelivery.max_attempts,
        )
        .order_by(
            NotificationDelivery.available_at,
            NotificationDelivery.created_at,
            NotificationDelivery.id,
        )
        .limit(1)
    )
    if bind.dialect.name == "postgresql":
        statement = statement.with_for_update(skip_locked=True)
    row = await db.scalar(statement)
    if row is None:
        await db.commit()
        return None
    if row.status == "running":
        db.add(
            NotificationDeliveryAttempt(
                id=uuid.uuid4(),
                delivery_id=row.id,
                tenant_id=row.tenant_id,
                attempt_number=row.attempt_count,
                worker_id=row.lease_owner or "unknown-worker",
                outcome="lease_expired",
                provider_message_id=None,
                provider_response={},
                error_code="lease_expired",
                error_message="Worker lease expired before completion",
                retry_after_seconds=0,
                started_at=utc_now(row.last_attempt_at),
                completed_at=current,
            )
        )
    row.status = "running"
    row.lease_owner = owner
    row.lease_expires_at = expires
    row.attempt_count += 1
    row.last_attempt_at = current
    row.last_error_code = None
    row.last_error_message = None
    row.updated_at = current
    await db.commit()
    await db.refresh(row)
    return row


async def renew_delivery_lease(
    db: AsyncSession,
    delivery_id: uuid.UUID,
    owner: str,
    *,
    lease_seconds: int,
    now: datetime | None = None,
) -> bool:
    current = utc_now(now)
    result = await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.id == delivery_id,
            NotificationDelivery.status == "running",
            NotificationDelivery.lease_owner == owner,
        )
        .values(
            lease_expires_at=current + timedelta(seconds=lease_seconds),
            updated_at=current,
        )
    )
    await db.commit()
    return result.rowcount == 1


async def _reconcile_outbox(
    db: AsyncSession,
    outbox_event_id: uuid.UUID,
    *,
    now: datetime,
) -> None:
    event = await db.scalar(
        select(NotificationOutboxEvent)
        .where(NotificationOutboxEvent.id == outbox_event_id)
        .with_for_update()
    )
    if event is None:
        return
    statuses = (
        await db.scalars(
            select(NotificationDelivery.status).where(
                NotificationDelivery.outbox_event_id == outbox_event_id
            )
        )
    ).all()
    if not statuses:
        return
    if any(status in ACTIVE_DELIVERY_STATUSES for status in statuses):
        event.status = "pending"
        event.completed_at = None
    elif all(status == "succeeded" for status in statuses):
        event.status = "completed"
        event.completed_at = now
    elif any(status == "dead_letter" for status in statuses):
        event.status = "dead_letter"
        event.completed_at = now
    event.updated_at = now


async def complete_delivery(
    db: AsyncSession,
    delivery_id: uuid.UUID,
    owner: str,
    result: DeliveryResult,
    *,
    now: datetime | None = None,
) -> None:
    current = utc_now(now)
    row = await db.scalar(
        select(NotificationDelivery)
        .where(
            NotificationDelivery.id == delivery_id,
            NotificationDelivery.status == "running",
            NotificationDelivery.lease_owner == owner,
        )
        .with_for_update()
    )
    if row is None:
        await db.rollback()
        raise RuntimeError("Notification delivery lease was lost")
    row.status = "succeeded"
    row.provider_message_id = result.provider_message_id
    row.provider_response = result.provider_response
    row.lease_owner = None
    row.lease_expires_at = None
    row.completed_at = current
    row.updated_at = current
    db.add(
        NotificationDeliveryAttempt(
            id=uuid.uuid4(),
            delivery_id=row.id,
            tenant_id=row.tenant_id,
            attempt_number=row.attempt_count,
            worker_id=owner,
            outcome="succeeded",
            provider_message_id=result.provider_message_id,
            provider_response=result.provider_response,
            error_code=None,
            error_message=None,
            retry_after_seconds=None,
            started_at=utc_now(row.last_attempt_at),
            completed_at=current,
        )
    )
    await _reconcile_outbox(db, row.outbox_event_id, now=current)
    await db.commit()


async def fail_delivery(
    db: AsyncSession,
    delivery_id: uuid.UUID,
    owner: str,
    *,
    error_code: str,
    error_message: str,
    retryable: bool,
    base_retry_seconds: int,
    maximum_retry_seconds: int,
    retry_after_seconds: int | None = None,
    provider_response: dict[str, object] | None = None,
    now: datetime | None = None,
) -> str:
    current = utc_now(now)
    row = await db.scalar(
        select(NotificationDelivery)
        .where(
            NotificationDelivery.id == delivery_id,
            NotificationDelivery.status == "running",
            NotificationDelivery.lease_owner == owner,
        )
        .with_for_update()
    )
    if row is None:
        await db.rollback()
        raise RuntimeError("Notification delivery lease was lost")
    can_retry = retryable and row.attempt_count < row.max_attempts
    delay = (
        retry_delay_seconds(
            attempt_count=row.attempt_count,
            base_seconds=base_retry_seconds,
            maximum_seconds=maximum_retry_seconds,
            retry_after_seconds=retry_after_seconds,
        )
        if can_retry
        else None
    )
    row.status = "retry_scheduled" if can_retry else "dead_letter"
    row.available_at = (
        current + timedelta(seconds=delay) if delay is not None else current
    )
    row.lease_owner = None
    row.lease_expires_at = None
    row.last_error_code = error_code[:100]
    row.last_error_message = error_message[:2000]
    row.provider_response = provider_response or {}
    row.dead_lettered_at = None if can_retry else current
    row.updated_at = current
    db.add(
        NotificationDeliveryAttempt(
            id=uuid.uuid4(),
            delivery_id=row.id,
            tenant_id=row.tenant_id,
            attempt_number=row.attempt_count,
            worker_id=owner,
            outcome=row.status,
            provider_message_id=None,
            provider_response=provider_response or {},
            error_code=row.last_error_code,
            error_message=row.last_error_message,
            retry_after_seconds=delay,
            started_at=utc_now(row.last_attempt_at),
            completed_at=current,
        )
    )
    await _reconcile_outbox(db, row.outbox_event_id, now=current)
    await db.commit()
    return row.status


async def replay_dead_letter(
    db: AsyncSession,
    delivery: NotificationDelivery,
    *,
    now: datetime | None = None,
) -> None:
    if delivery.status != "dead_letter":
        raise ValueError("Only dead-letter deliveries can be replayed")
    current = utc_now(now)
    event = await db.get(NotificationOutboxEvent, delivery.outbox_event_id)
    if event is None:
        raise ValueError("Notification event is unavailable")
    expires_at = datetime.fromisoformat(
        str(event.event_payload["expires_at"]).replace("Z", "+00:00")
    )
    if utc_now(expires_at) <= current:
        raise ValueError("Expired notification deliveries cannot be replayed")
    delivery.status = "queued"
    delivery.max_attempts += max(1, delivery.max_attempts)
    delivery.available_at = current
    delivery.lease_owner = None
    delivery.lease_expires_at = None
    delivery.last_error_code = None
    delivery.last_error_message = None
    delivery.dead_lettered_at = None
    delivery.completed_at = None
    delivery.replay_count += 1
    delivery.updated_at = current
    event.status = "pending"
    event.completed_at = None
    event.updated_at = current
    await db.commit()


async def delivery_counts(
    db: AsyncSession,
    tenant_id: uuid.UUID,
) -> dict[str, int]:
    rows = (
        await db.execute(
            select(NotificationDelivery.status, func.count())
            .where(NotificationDelivery.tenant_id == tenant_id)
            .group_by(NotificationDelivery.status)
        )
    ).all()
    return {str(status): int(count) for status, count in rows}
