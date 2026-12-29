from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

from config import settings
from database import get_db
from delivery_store import replay_dead_letter
from destinations import Audience, _read_audience, _write_audience
from event_contracts import EventContractConsumer
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from models import (
    NotificationDelivery,
    NotificationDeliveryAttempt,
    NotificationOutboxEvent,
)
from notification_templates import render_notification
from pydantic import BaseModel, Field
from routing import RoutingPreviewEvent, evaluate_routing
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


router = APIRouter(tags=["notification-delivery"])
_event_consumer = EventContractConsumer()


class OutboxEnqueueRequest(BaseModel):
    event: dict[str, Any]


class OutboxEnqueueResponse(BaseModel):
    event_id: uuid.UUID
    source_event_id: str
    status: str
    routing_outcome: str
    destination_count: int
    deduplicated: bool
    reason: str


class DeliveryAttemptResponse(BaseModel):
    attempt_number: int
    worker_id: str
    outcome: str
    provider_message_id: str | None
    provider_response: dict[str, object]
    error_code: str | None
    error_message: str | None
    retry_after_seconds: int | None
    started_at: datetime
    completed_at: datetime


class DeliveryResponse(BaseModel):
    id: uuid.UUID
    outbox_event_id: uuid.UUID
    source_event_id: str
    event_type: str
    destination_id: uuid.UUID
    destination_name: str
    provider: str
    status: str
    attempt_count: int
    max_attempts: int
    available_at: datetime
    lease_owner: str | None
    lease_expires_at: datetime | None
    provider_message_id: str | None
    provider_response: dict[str, object]
    last_error_code: str | None
    last_error_message: str | None
    replay_count: int
    created_at: datetime
    updated_at: datetime
    attempts: list[DeliveryAttemptResponse] = Field(default_factory=list)


class DeliveryOperationsResponse(BaseModel):
    counts: dict[str, int]
    deliveries: list[DeliveryResponse]
    has_more: bool
    next_cursor: uuid.UUID | None


class DeliveryPreviewResponse(BaseModel):
    provider: str
    template_version: str
    subject: str
    message: str
    truncated: bool
    character_count: int


def _internal_audience(request: Request, event: dict[str, Any]) -> Audience:
    identity = request.headers.get("X-Service-Identity", "").strip()
    if identity != "quant-engine":
        raise HTTPException(403, "Only quant-engine can enqueue notifications")
    try:
        tenant_id = uuid.UUID(str(event["tenant_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(422, "Event tenant_id is invalid") from exc
    audience = event.get("audience")
    user_keys = (
        audience.get("user_keys", [])
        if isinstance(audience, dict)
        else []
    )
    user_key = (
        str(user_keys[0]).strip()
        if isinstance(user_keys, list) and user_keys
        else "default"
    )
    if not user_key:
        raise HTTPException(422, "Event audience user key is invalid")
    return Audience(tenant_id=tenant_id, user_key=user_key)


def _routing_event(event: dict[str, Any]) -> RoutingPreviewEvent:
    payload = event.get("payload")
    payload_data = (
        payload.get("data", {})
        if isinstance(payload, dict)
        else {}
    )
    subject = event.get("subject")
    subject = subject if isinstance(subject, dict) else {}
    metadata = event.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    raw_tags = metadata.get("tags")
    tags = []
    if isinstance(raw_tags, dict):
        tags = sorted(
            {
                str(key).strip().lower()
                for key in raw_tags
                if str(key).strip()
            }
            | {
                f"{key}:{value}".strip().lower()
                for key, value in raw_tags.items()
                if str(key).strip() and str(value).strip()
            }
        )
    return RoutingPreviewEvent(
        event_type=str(event["event_type"]),
        analysis_module=(
            str(payload_data["module_key"])
            if payload_data.get("module_key")
            else None
        ),
        severity=str(event.get("severity", "info")),
        ticker=(
            str(subject["symbol"])
            if subject.get("symbol")
            else str(payload_data["ticker"])
            if payload_data.get("ticker")
            else None
        ),
        tags=tags,
        strategy=(
            str(payload_data["strategy"])
            if payload_data.get("strategy")
            else None
        ),
        horizon=(
            str(payload_data["horizon"])
            if payload_data.get("horizon")
            else None
        ),
        occurred_at=datetime.fromisoformat(
            str(event["occurred_at"]).replace("Z", "+00:00")
        ),
        deduplication_key=str(event["deduplication_key"]),
    )


def _message(event: dict[str, Any]) -> tuple[str | None, str]:
    summary = event.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    title = str(summary.get("title") or event["event_type"])
    body = str(summary.get("body") or title)
    disclaimer = str(summary.get("disclaimer") or "").strip()
    raw_deep_links = event.get("deep_links")
    deep_links = raw_deep_links if isinstance(raw_deep_links, list) else []
    links = []
    for item in deep_links:
        if (
            not isinstance(item, dict)
            or not item.get("label")
            or not item.get("url")
        ):
            continue
        raw_url = str(item["url"])
        url = (
            raw_url
            if urlparse(raw_url).scheme
            else urljoin(
                f"{settings.public_base_url}/",
                raw_url,
            )
        )
        links.append(f"{item['label']}: {url}")
    parts = [body]
    if disclaimer:
        parts.append(disclaimer)
    parts.extend(links)
    return title[:300], "\n\n".join(parts)


async def _existing_event(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    source_event_id: str,
) -> NotificationOutboxEvent | None:
    return await db.scalar(
        select(NotificationOutboxEvent).where(
            NotificationOutboxEvent.tenant_id == tenant_id,
            NotificationOutboxEvent.source_event_id == source_event_id,
        )
    )


def _enqueue_response(
    row: NotificationOutboxEvent,
    *,
    deduplicated: bool,
) -> OutboxEnqueueResponse:
    return OutboxEnqueueResponse(
        event_id=row.id,
        source_event_id=row.source_event_id,
        status=row.status,
        routing_outcome=row.routing_outcome,
        destination_count=row.destination_count,
        deduplicated=deduplicated,
        reason=row.routing_reason,
    )


async def enqueue_event(
    event: dict[str, Any],
    audience: Audience,
    db: AsyncSession,
) -> OutboxEnqueueResponse:
    source_event_id = str(event["event_id"])
    existing = await _existing_event(db, audience.tenant_id, source_event_id)
    if existing is not None:
        return _enqueue_response(existing, deduplicated=True)

    routing_event = _routing_event(event)
    decision = await evaluate_routing(routing_event, audience, db)
    now = datetime.now(timezone.utc)
    recent_duplicate: NotificationOutboxEvent | None = None
    if decision.deduplication_window_seconds > 0:
        recent_duplicate = await db.scalar(
            select(NotificationOutboxEvent)
            .where(
                NotificationOutboxEvent.tenant_id == audience.tenant_id,
                NotificationOutboxEvent.deduplication_key
                == decision.deduplication_key,
                NotificationOutboxEvent.created_at
                >= now
                - timedelta(
                    seconds=decision.deduplication_window_seconds
                ),
                NotificationOutboxEvent.routing_outcome == "route",
            )
            .order_by(NotificationOutboxEvent.created_at.desc())
            .limit(1)
        )
    if recent_duplicate is not None:
        return _enqueue_response(recent_duplicate, deduplicated=True)

    outcome = decision.outcome
    reason = decision.reason
    expires_at = datetime.fromisoformat(
        str(event["expires_at"]).replace("Z", "+00:00")
    )
    if expires_at <= now:
        outcome = "suppressed"
        reason += "; event expired before enqueue"
    if outcome == "route" and decision.cooldown_seconds > 0:
        matched_rule_condition = (
            NotificationOutboxEvent.matched_rule_id
            == decision.matched_rule_id
            if decision.matched_rule_id is not None
            else NotificationOutboxEvent.matched_rule_id.is_(None)
        )
        recent_route = await db.scalar(
            select(NotificationOutboxEvent.id)
            .where(
                NotificationOutboxEvent.tenant_id == audience.tenant_id,
                NotificationOutboxEvent.event_type
                == routing_event.event_type,
                matched_rule_condition,
                NotificationOutboxEvent.routing_outcome == "route",
                NotificationOutboxEvent.created_at
                >= now - timedelta(seconds=decision.cooldown_seconds),
            )
            .limit(1)
        )
        if recent_route is not None:
            outcome = "suppressed"
            reason += "; suppressed by route cooldown"

    subject, message = _message(event)
    status = {
        "route": "pending",
        "drop": "dropped",
        "suppressed": "suppressed",
    }[outcome]
    event_id = uuid.uuid4()
    row = NotificationOutboxEvent(
        id=event_id,
        tenant_id=audience.tenant_id,
        user_key=audience.user_key,
        source_event_id=source_event_id,
        event_type=routing_event.event_type,
        event_payload=event,
        subject=subject,
        message=message,
        deduplication_key=decision.deduplication_key,
        deduplication_window_seconds=decision.deduplication_window_seconds,
        cooldown_seconds=decision.cooldown_seconds,
        routing_outcome=outcome,
        matched_rule_id=decision.matched_rule_id,
        routing_reason=reason,
        status=status,
        destination_count=(
            len(decision.destinations) if outcome == "route" else 0
        ),
        created_at=now,
        updated_at=now,
        completed_at=now if outcome != "route" else None,
    )
    db.add(row)
    if outcome == "route":
        await db.flush()
        from models import NotificationDelivery

        for destination in decision.destinations:
            digest = hashlib.sha256(
                f"{source_event_id}:{destination.id}".encode()
            ).hexdigest()
            db.add(
                NotificationDelivery(
                    id=uuid.uuid4(),
                    outbox_event_id=event_id,
                    tenant_id=audience.tenant_id,
                    destination_id=destination.id,
                    destination_name=destination.name,
                    provider=destination.provider,
                    status="queued",
                    attempt_count=0,
                    max_attempts=settings.NOTIFICATION_DELIVERY_MAX_ATTEMPTS,
                    available_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    idempotency_key=f"delivery:{digest}",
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
            )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await _existing_event(
            db,
            audience.tenant_id,
            source_event_id,
        )
        if existing is None:
            raise
        return _enqueue_response(existing, deduplicated=True)
    return _enqueue_response(row, deduplicated=False)


@router.post(
    "/internal/notify/outbox",
    response_model=OutboxEnqueueResponse,
    status_code=202,
)
async def enqueue_internal_event(
    payload: OutboxEnqueueRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    result = _event_consumer.consume(payload.event)
    if result.status != "accepted" or result.event is None:
        reason = (
            result.quarantine.get("reason")
            if result.quarantine
            else "invalid_event"
        )
        raise HTTPException(422, f"Event envelope rejected: {reason}")
    audience = _internal_audience(request, result.event)
    return await enqueue_event(result.event, audience, db)


def _serialize_attempt(
    row: NotificationDeliveryAttempt,
) -> DeliveryAttemptResponse:
    return DeliveryAttemptResponse(
        attempt_number=row.attempt_number,
        worker_id=row.worker_id,
        outcome=row.outcome,
        provider_message_id=row.provider_message_id,
        provider_response=row.provider_response or {},
        error_code=row.error_code,
        error_message=row.error_message,
        retry_after_seconds=row.retry_after_seconds,
        started_at=row.started_at,
        completed_at=row.completed_at,
    )


async def _serialize_delivery(
    db: AsyncSession,
    row: NotificationDelivery,
    *,
    include_attempts: bool,
) -> DeliveryResponse:
    event = await db.get(NotificationOutboxEvent, row.outbox_event_id)
    if event is None:
        raise RuntimeError("Notification delivery has no outbox event")
    attempts = (
        (
            await db.scalars(
                select(NotificationDeliveryAttempt)
                .where(NotificationDeliveryAttempt.delivery_id == row.id)
                .order_by(NotificationDeliveryAttempt.attempt_number)
            )
        ).all()
        if include_attempts
        else []
    )
    return DeliveryResponse(
        id=row.id,
        outbox_event_id=row.outbox_event_id,
        source_event_id=event.source_event_id,
        event_type=event.event_type,
        destination_id=row.destination_id,
        destination_name=row.destination_name,
        provider=row.provider,
        status=row.status,
        attempt_count=row.attempt_count,
        max_attempts=row.max_attempts,
        available_at=row.available_at,
        lease_owner=row.lease_owner,
        lease_expires_at=row.lease_expires_at,
        provider_message_id=row.provider_message_id,
        provider_response=row.provider_response or {},
        last_error_code=row.last_error_code,
        last_error_message=row.last_error_message,
        replay_count=row.replay_count,
        created_at=row.created_at,
        updated_at=row.updated_at,
        attempts=[_serialize_attempt(attempt) for attempt in attempts],
    )


async def _owned_delivery(
    db: AsyncSession,
    delivery_id: uuid.UUID,
    audience: Audience,
) -> NotificationDelivery:
    row = await db.scalar(
        select(NotificationDelivery).where(
            NotificationDelivery.id == delivery_id,
            NotificationDelivery.tenant_id == audience.tenant_id,
        )
    )
    if row is None:
        raise HTTPException(404, "Notification delivery not found")
    return row


@router.get(
    "/api/notify/deliveries",
    response_model=DeliveryOperationsResponse,
)
async def list_deliveries(
    status: Literal[
        "queued",
        "retry_scheduled",
        "running",
        "succeeded",
        "dead_letter",
    ]
    | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    cursor: uuid.UUID | None = None,
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    statement = select(NotificationDelivery).where(
        NotificationDelivery.tenant_id == audience.tenant_id
    )
    if status is not None:
        statement = statement.where(NotificationDelivery.status == status)
    if cursor is not None:
        cursor_row = await _owned_delivery(db, cursor, audience)
        statement = statement.where(
            or_(
                NotificationDelivery.created_at < cursor_row.created_at,
                and_(
                    NotificationDelivery.created_at
                    == cursor_row.created_at,
                    NotificationDelivery.id < cursor_row.id,
                ),
            )
        )
    statement = statement.order_by(
        NotificationDelivery.created_at.desc(),
        NotificationDelivery.id.desc(),
    ).limit(limit + 1)
    rows = list((await db.scalars(statement)).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    counts = (
        await db.execute(
            select(NotificationDelivery.status, func.count())
            .where(NotificationDelivery.tenant_id == audience.tenant_id)
            .group_by(NotificationDelivery.status)
        )
    ).all()
    return DeliveryOperationsResponse(
        counts={str(key): int(value) for key, value in counts},
        deliveries=[
            await _serialize_delivery(db, row, include_attempts=False)
            for row in rows
        ],
        has_more=has_more,
        next_cursor=rows[-1].id if has_more and rows else None,
    )


@router.get(
    "/api/notify/deliveries/{delivery_id}",
    response_model=DeliveryResponse,
)
async def get_delivery(
    delivery_id: uuid.UUID,
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_delivery(db, delivery_id, audience)
    return await _serialize_delivery(db, row, include_attempts=True)


@router.get(
    "/api/notify/deliveries/{delivery_id}/preview",
    response_model=DeliveryPreviewResponse,
)
async def preview_delivery(
    delivery_id: uuid.UUID,
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_delivery(db, delivery_id, audience)
    event = await db.get(NotificationOutboxEvent, row.outbox_event_id)
    if event is None:
        raise HTTPException(404, "Notification event not found")
    rendered = render_notification(
        provider=row.provider,
        event=event.event_payload,
        fallback_subject=event.subject,
        fallback_message=event.message,
    )
    return DeliveryPreviewResponse(
        provider=row.provider,
        template_version=rendered.template_version,
        subject=rendered.subject,
        message=rendered.message,
        truncated=rendered.truncated,
        character_count=len(rendered.message),
    )


@router.post(
    "/api/notify/deliveries/{delivery_id}/replay",
    response_model=DeliveryResponse,
)
async def replay_delivery(
    delivery_id: uuid.UUID,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_delivery(db, delivery_id, audience)
    try:
        await replay_dead_letter(db, row)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await _serialize_delivery(db, row, include_attempts=True)
