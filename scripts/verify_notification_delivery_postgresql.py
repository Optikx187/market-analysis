#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app")

import database
from delivery_store import (
    DeliveryResult,
    claim_next_delivery,
    complete_delivery,
)
from models import (
    NotificationDelivery,
    NotificationDeliveryAttempt,
    NotificationOutboxEvent,
)
from sqlalchemy import delete, select


def outbox(
    event_id: uuid.UUID,
    tenant_id: uuid.UUID,
    now: datetime,
    destination_count: int,
) -> NotificationOutboxEvent:
    return NotificationOutboxEvent(
        id=event_id,
        tenant_id=tenant_id,
        user_key="postgresql-verification",
        source_event_id=str(uuid.uuid4()),
        event_type="analysis.recommendation.generated",
        event_payload={
            "expires_at": (now + timedelta(hours=1)).isoformat()
        },
        subject="PostgreSQL delivery verification",
        message="Deterministic verification event",
        deduplication_key=f"verification:{event_id}",
        deduplication_window_seconds=0,
        cooldown_seconds=0,
        routing_outcome="route",
        matched_rule_id=None,
        routing_reason="PostgreSQL verification",
        status="pending",
        destination_count=destination_count,
        created_at=now,
        updated_at=now,
        completed_at=None,
    )


def delivery(
    event_id: uuid.UUID,
    tenant_id: uuid.UUID,
    now: datetime,
    *,
    maximum_attempts: int = 3,
) -> NotificationDelivery:
    delivery_id = uuid.uuid4()
    return NotificationDelivery(
        id=delivery_id,
        outbox_event_id=event_id,
        tenant_id=tenant_id,
        destination_id=uuid.uuid4(),
        destination_name="PostgreSQL verification",
        provider="discord",
        status="queued",
        attempt_count=0,
        max_attempts=maximum_attempts,
        available_at=now,
        lease_owner=None,
        lease_expires_at=None,
        idempotency_key=f"verification:{delivery_id}",
        provider_message_id=None,
        provider_response={},
        last_error_code=None,
        last_error_message=None,
        last_attempt_at=None,
        completed_at=None,
        dead_lettered_at=None,
        replay_count=0,
        created_at=now,
        updated_at=now,
    )


async def claim(owner: str, now: datetime) -> NotificationDelivery | None:
    async with database.async_session() as session:
        return await claim_next_delivery(
            session,
            owner,
            now=now,
            lease_seconds=3,
        )


async def verify() -> None:
    now = datetime.now(timezone.utc)
    tenant_id = uuid.uuid4()
    parallel_event_id = uuid.uuid4()
    takeover_event_id = uuid.uuid4()
    parallel = [
        delivery(parallel_event_id, tenant_id, now),
        delivery(parallel_event_id, tenant_id, now),
    ]
    takeover = delivery(
        takeover_event_id,
        tenant_id,
        now,
        maximum_attempts=2,
    )
    async with database.async_session() as session:
        session.add(
            outbox(parallel_event_id, tenant_id, now, 2)
        )
        await session.flush()
        session.add_all(parallel)
        await session.commit()

    first, second = await asyncio.gather(
        claim("postgresql-worker-a", now),
        claim("postgresql-worker-b", now),
    )
    assert first is not None and second is not None
    assert first.id != second.id
    assert {first.id, second.id} == {row.id for row in parallel}
    for row, owner in (
        (first, "postgresql-worker-a"),
        (second, "postgresql-worker-b"),
    ):
        async with database.async_session() as session:
            await complete_delivery(
                session,
                row.id,
                owner,
                DeliveryResult(
                    provider_message_id=f"receipt:{owner}",
                    provider_response={"adapter": "postgresql-verification"},
                ),
                now=now + timedelta(seconds=1),
            )

    async with database.async_session() as session:
        session.add(
            outbox(takeover_event_id, tenant_id, now, 1)
        )
        await session.flush()
        session.add(takeover)
        await session.commit()
    killed = await claim("postgresql-worker-killed", now)
    assert killed is not None and killed.id == takeover.id
    recovered = await claim(
        "postgresql-worker-takeover",
        now + timedelta(seconds=4),
    )
    assert recovered is not None and recovered.id == takeover.id
    async with database.async_session() as session:
        await complete_delivery(
            session,
            recovered.id,
            "postgresql-worker-takeover",
            DeliveryResult(
                provider_message_id="receipt:takeover",
                provider_response={"adapter": "postgresql-verification"},
            ),
            now=now + timedelta(seconds=5),
        )

    async with database.async_session() as session:
        attempts = (
            await session.scalars(
                select(NotificationDeliveryAttempt)
                .where(
                    NotificationDeliveryAttempt.delivery_id == takeover.id
                )
                .order_by(NotificationDeliveryAttempt.attempt_number)
            )
        ).all()
        stored = await session.get(NotificationDelivery, takeover.id)
        assert stored is not None
        assert stored.status == "succeeded"
        assert stored.attempt_count == 2
        assert [attempt.outcome for attempt in attempts] == [
            "lease_expired",
            "succeeded",
        ]
        await session.execute(
            delete(NotificationOutboxEvent).where(
                NotificationOutboxEvent.tenant_id == tenant_id
            )
        )
        await session.commit()
    await database.engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())
    print(
        "Notification PostgreSQL worker verification passed: concurrent "
        "claims were exclusive and an expired lease was recovered."
    )
