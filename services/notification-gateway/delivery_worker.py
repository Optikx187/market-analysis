from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from datetime import datetime, timezone

from config import settings
from credential_store import DestinationCredentialCipher
import database
from delivery_store import (
    DeliveryResult,
    claim_next_delivery,
    complete_delivery,
    fail_delivery,
    renew_delivery_lease,
)
from destination_adapters import (
    DeliveryAdapterError,
    DeliveryAdapterResult,
    deliver_destination,
)
from migration_state import validate_schema
from models import (
    NotificationDestination,
    NotificationOutboxEvent,
)
from notification_templates import render_notification
from sqlalchemy import select
from sqlalchemy.orm import selectinload


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _log_event(event: str, **fields: object) -> None:
    logger.info(
        json.dumps(
            {"event": event, **fields},
            sort_keys=True,
            default=str,
        )
    )


def _cipher() -> DestinationCredentialCipher:
    return DestinationCredentialCipher(settings.CREDENTIAL_ENCRYPTION_KEYS)


async def _record_failure(
    delivery_id: uuid.UUID,
    owner: str,
    *,
    code: str,
    message: str,
    retryable: bool,
    retry_after_seconds: int | None = None,
    provider_response: dict[str, object] | None = None,
) -> str:
    async with database.async_session() as db:
        return await fail_delivery(
            db,
            delivery_id,
            owner,
            error_code=code,
            error_message=message,
            retryable=retryable,
            base_retry_seconds=settings.NOTIFICATION_RETRY_BASE_SECONDS,
            maximum_retry_seconds=settings.NOTIFICATION_RETRY_MAX_SECONDS,
            retry_after_seconds=retry_after_seconds,
            provider_response=provider_response,
        )


async def _delivery_context(
    delivery_id: uuid.UUID,
) -> tuple[
    NotificationOutboxEvent | None,
    NotificationDestination | None,
]:
    async with database.async_session() as db:
        from models import NotificationDelivery

        delivery = await db.get(NotificationDelivery, delivery_id)
        if delivery is None:
            return None, None
        event = await db.get(
            NotificationOutboxEvent,
            delivery.outbox_event_id,
        )
        destination = await db.scalar(
            select(NotificationDestination)
            .where(
                NotificationDestination.id == delivery.destination_id,
                NotificationDestination.tenant_id == delivery.tenant_id,
            )
            .options(selectinload(NotificationDestination.secret))
        )
        if event is not None:
            db.expunge(event)
        if destination is not None:
            db.expunge(destination)
        return event, destination


async def _dispatch(
    delivery_id: uuid.UUID,
    owner: str,
    *,
    adapter=deliver_destination,
) -> None:
    async with database.async_session() as db:
        from models import NotificationDelivery

        delivery = await db.get(NotificationDelivery, delivery_id)
        if (
            delivery is None
            or delivery.status != "running"
            or delivery.lease_owner != owner
        ):
            raise RuntimeError("Notification delivery lease was lost")
        idempotency_key = delivery.idempotency_key
        provider = delivery.provider
        destination_id = delivery.destination_id

    event, destination = await _delivery_context(delivery_id)
    if event is None:
        await _record_failure(
            delivery_id,
            owner,
            code="outbox_event_missing",
            message="Outbox event is unavailable",
            retryable=False,
        )
        return
    expires_at_raw = event.event_payload.get("expires_at")
    try:
        expires_at = datetime.fromisoformat(
            str(expires_at_raw).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        expires_at = None
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        await _record_failure(
            delivery_id,
            owner,
            code="event_expired",
            message="Event expired before provider delivery",
            retryable=False,
        )
        return
    if destination is None:
        await _record_failure(
            delivery_id,
            owner,
            code="destination_unavailable",
            message="Destination was deleted or is unavailable",
            retryable=False,
        )
        return
    if not destination.enabled:
        await _record_failure(
            delivery_id,
            owner,
            code="destination_disabled",
            message="Destination is disabled",
            retryable=False,
        )
        return
    if destination.secret is None:
        await _record_failure(
            delivery_id,
            owner,
            code="destination_secret_missing",
            message="Destination credentials are unavailable",
            retryable=False,
        )
        return
    try:
        configuration = _cipher().decrypt(destination.secret.ciphertext)
    except RuntimeError:
        await _record_failure(
            delivery_id,
            owner,
            code="destination_secret_invalid",
            message="Destination credentials could not be loaded",
            retryable=False,
        )
        return
    try:
        rendered = render_notification(
            provider=provider,
            event=event.event_payload,
            fallback_subject=event.subject,
            fallback_message=event.message,
        )
        result: DeliveryAdapterResult = await adapter(
            provider=provider,
            destination_id=str(destination_id),
            configuration=configuration,
            subject=rendered.subject,
            message=rendered.message,
            idempotency_key=idempotency_key,
        )
    except DeliveryAdapterError as exc:
        status = await _record_failure(
            delivery_id,
            owner,
            code=exc.code,
            message=str(exc),
            retryable=exc.retryable,
            retry_after_seconds=exc.retry_after_seconds,
            provider_response={
                **exc.provider_metadata,
                "template_version": rendered.template_version,
                "template_truncated": rendered.truncated,
            },
        )
        _log_event(
            "notification_delivery_failed",
            delivery_id=delivery_id,
            worker_id=owner,
            status=status,
            error_code=exc.code,
        )
        return
    except Exception:
        logger.exception("Notification delivery %s failed", delivery_id)
        status = await _record_failure(
            delivery_id,
            owner,
            code="worker_error",
            message="Unexpected notification worker error",
            retryable=True,
        )
        _log_event(
            "notification_delivery_failed",
            delivery_id=delivery_id,
            worker_id=owner,
            status=status,
            error_code="worker_error",
        )
        return
    async with database.async_session() as db:
        await complete_delivery(
            db,
            delivery_id,
            owner,
            DeliveryResult(
                provider_message_id=result.provider_message_id,
                provider_response={
                    **result.provider_metadata,
                    "template_version": rendered.template_version,
                    "template_truncated": rendered.truncated,
                },
            ),
        )
    _log_event(
        "notification_delivery_succeeded",
        delivery_id=delivery_id,
        worker_id=owner,
        provider=provider,
        provider_message_id=result.provider_message_id,
    )


async def run_once(
    owner: str,
    *,
    adapter=deliver_destination,
    now: datetime | None = None,
) -> bool:
    async with database.async_session() as db:
        delivery = await claim_next_delivery(
            db,
            owner,
            now=now,
            lease_seconds=settings.NOTIFICATION_DELIVERY_LEASE_SECONDS,
        )
    if delivery is None:
        return False
    _log_event(
        "notification_delivery_claimed",
        delivery_id=delivery.id,
        worker_id=owner,
        provider=delivery.provider,
        attempt_count=delivery.attempt_count,
    )
    stopped = asyncio.Event()

    async def heartbeat() -> None:
        interval = max(
            1.0,
            settings.NOTIFICATION_DELIVERY_LEASE_SECONDS / 3,
        )
        while True:
            try:
                await asyncio.wait_for(stopped.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                async with database.async_session() as heartbeat_db:
                    renewed = await renew_delivery_lease(
                        heartbeat_db,
                        delivery.id,
                        owner,
                        lease_seconds=(
                            settings.NOTIFICATION_DELIVERY_LEASE_SECONDS
                        ),
                    )
                if not renewed:
                    return

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        await _dispatch(delivery.id, owner, adapter=adapter)
    except RuntimeError as exc:
        if str(exc) != "Notification delivery lease was lost":
            raise
        _log_event(
            "notification_delivery_lease_lost",
            delivery_id=delivery.id,
            worker_id=owner,
        )
    finally:
        stopped.set()
        await heartbeat_task
    return True


async def run_worker() -> None:
    await validate_schema()
    owner = (
        f"notification-worker:{socket.gethostname()}:{os.getpid()}:"
        f"{uuid.uuid4()}"
    )
    _log_event("notification_worker_started", worker_id=owner)
    try:
        while True:
            worked = await run_once(owner)
            if not worked:
                await asyncio.sleep(
                    settings.NOTIFICATION_WORKER_POLL_SECONDS
                )
    finally:
        _log_event("notification_worker_stopped", worker_id=owner)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
