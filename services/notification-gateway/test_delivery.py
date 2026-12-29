import asyncio
import copy
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import database
import delivery
import delivery_worker
import destinations
import migration_state
import pytest
from alembic import command
from alembic.config import Config
from credential_store import generate_test_key
from delivery_store import (
    DeliveryResult,
    claim_next_delivery,
    complete_delivery,
)
from destination_adapters import (
    DeliveryAdapterError,
    DeliveryAdapterResult,
)
from fastapi.testclient import TestClient
from main import app
from models import NotificationDelivery, NotificationOutboxEvent
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture()
def delivery_client(tmp_path: Path, monkeypatch):
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'notifications.db'}"
    engine = create_async_engine(database_url)
    event.listen(
        engine.sync_engine,
        "connect",
        lambda connection, _record: connection.execute(
            "PRAGMA foreign_keys=ON"
        ),
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_DATABASE_URL",
        database_url,
    )
    command.upgrade(
        Config(str(Path(__file__).with_name("alembic.ini"))),
        "head",
    )
    monkeypatch.setattr(database, "async_session", session_factory)
    monkeypatch.setattr(migration_state, "engine", engine)
    monkeypatch.setattr(
        destinations.settings,
        "CREDENTIAL_ENCRYPTION_KEYS",
        generate_test_key(),
    )
    monkeypatch.setattr(destinations.settings, "NOTIFICATION_MODE", "fake")
    monkeypatch.setattr(destinations.settings, "AUTH_ENABLED", False)
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_RETRY_BASE_SECONDS",
        0,
    )
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_RETRY_MAX_SECONDS",
        0,
    )
    with TestClient(app) as client:
        yield client, session_factory
    asyncio.run(engine.dispose())


def _event(*, deduplication_key: str | None = None) -> dict:
    fixture = (
        Path(__file__).parents[2]
        / "schemas"
        / "events"
        / "v1"
        / "fixtures"
        / "recommendation.json"
    )
    payload = copy.deepcopy(json.loads(fixture.read_text()))
    now = datetime.now(timezone.utc)
    payload["event_id"] = str(uuid.uuid4())
    payload["occurred_at"] = now.isoformat()
    payload["expires_at"] = (now + timedelta(days=1)).isoformat()
    payload["deduplication_key"] = (
        deduplication_key or f"analysis:test:{uuid.uuid4()}"
    )
    return payload


def _destination(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/notify/destinations",
        json={
            "name": name,
            "provider": "discord",
            "configuration": {
                "WEBHOOK_URL": f"https://discord.invalid/{name.lower()}"
            },
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _route(
    client: TestClient,
    destination_ids: list[str],
    *,
    deduplication_window_seconds: int = 0,
) -> None:
    rule = client.post(
        "/api/notify/routes/rules",
        json={
            "name": "Recommendations",
            "priority": 10,
            "destination_ids": destination_ids,
            "conditions": {
                "event_types": ["analysis.recommendation.generated"]
            },
            "deduplication_window_seconds": (
                deduplication_window_seconds
            ),
        },
    )
    assert rule.status_code == 201, rule.text


def _enqueue(client: TestClient, event_payload: dict):
    return client.post(
        "/internal/notify/outbox",
        headers={"X-Service-Identity": "quant-engine"},
        json={"event": event_payload},
    )


def test_delivery_message_expands_relative_dashboard_links(
    monkeypatch,
):
    monkeypatch.setattr(
        delivery.settings,
        "PUBLIC_BASE_URL",
        "https://market.example",
    )
    _subject, message = delivery._message(
        {
            "event_type": "analysis.recommendation.generated",
            "summary": {"body": "Review analysis"},
            "deep_links": [
                {
                    "label": "Open analysis",
                    "url": "/analysis/runs/run-1",
                }
            ],
        }
    )

    assert (
        "Open analysis: https://market.example/analysis/runs/run-1"
        in message
    )


def test_delivery_message_derives_custom_frontend_port(
    monkeypatch,
):
    monkeypatch.setattr(delivery.settings, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(delivery.settings, "FRONTEND_PORT", 3141)
    _subject, message = delivery._message(
        {
            "event_type": "analysis.recommendation.generated",
            "summary": {"body": "Review analysis"},
            "deep_links": [
                {
                    "label": "Open analysis",
                    "url": "/analysis/runs/run-1",
                }
            ],
        }
    )

    assert (
        "Open analysis: http://localhost:3141/analysis/runs/run-1"
        in message
    )


def test_outbox_is_idempotent_and_delivers_each_destination_once(
    delivery_client,
):
    client, _session_factory = delivery_client
    first = _destination(client, "Primary")
    second = _destination(client, "Backup")
    _route(client, [first, second])
    event_payload = _event()

    queued = _enqueue(client, event_payload)
    repeated = _enqueue(client, event_payload)
    assert queued.status_code == 202, queued.text
    assert queued.json()["destination_count"] == 2
    assert queued.json()["deduplicated"] is False
    assert repeated.status_code == 202
    assert repeated.json()["event_id"] == queued.json()["event_id"]
    assert repeated.json()["deduplicated"] is True

    assert asyncio.run(delivery_worker.run_once("worker-a")) is True
    assert asyncio.run(delivery_worker.run_once("worker-b")) is True
    assert asyncio.run(delivery_worker.run_once("worker-c")) is False

    operations = client.get("/api/notify/deliveries")
    assert operations.status_code == 200
    body = operations.json()
    assert body["counts"] == {"succeeded": 2}
    assert len(body["deliveries"]) == 2
    assert all(row["attempt_count"] == 1 for row in body["deliveries"])
    assert len(
        {
            row["provider_message_id"]
            for row in body["deliveries"]
        }
    ) == 2
    assert all(
        row["provider_response"]["template_version"]
        == "recommendation.v1"
        for row in body["deliveries"]
    )
    preview = client.get(
        f"/api/notify/deliveries/{body['deliveries'][0]['id']}/preview"
    )
    assert preview.status_code == 200
    assert preview.json()["provider"] == "discord"
    assert preview.json()["template_version"] == "recommendation.v1"
    assert "AAPL · HOLD · short-term" in preview.json()["message"]


def test_rate_limit_retry_receipt_then_success(delivery_client):
    client, _session_factory = delivery_client
    destination_id = _destination(client, "Retry")
    _route(client, [destination_id])
    queued = _enqueue(client, _event())
    assert queued.status_code == 202
    calls = 0

    async def adapter(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DeliveryAdapterError(
                "provider_rate_limited",
                "Provider returned HTTP 429",
                retryable=True,
                retry_after_seconds=7,
                provider_metadata={"http_status": 429},
            )
        return DeliveryAdapterResult(
            provider_message_id="provider-success",
            provider_metadata={"http_status": 200},
        )

    assert asyncio.run(
        delivery_worker.run_once("worker-rate-limit", adapter=adapter)
    )
    retrying = client.get("/api/notify/deliveries").json()
    assert retrying["counts"] == {"retry_scheduled": 1}
    delivery_id = retrying["deliveries"][0]["id"]
    detail = client.get(
        f"/api/notify/deliveries/{delivery_id}"
    ).json()
    assert detail["attempts"][0]["error_code"] == "provider_rate_limited"
    assert detail["attempts"][0]["provider_response"] == {
        "http_status": 429,
        "template_version": "recommendation.v1",
        "template_truncated": False,
    }

    assert asyncio.run(
        delivery_worker.run_once("worker-retry", adapter=adapter)
    )
    completed = client.get(
        f"/api/notify/deliveries/{delivery_id}"
    ).json()
    assert completed["status"] == "succeeded"
    assert completed["provider_message_id"] == "provider-success"
    assert [attempt["outcome"] for attempt in completed["attempts"]] == [
        "retry_scheduled",
        "succeeded",
    ]


def test_dead_letter_is_visible_authorized_and_replayable(
    delivery_client,
    monkeypatch,
):
    client, _session_factory = delivery_client
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_DELIVERY_MAX_ATTEMPTS",
        2,
    )
    destination_id = _destination(client, "Dead letter")
    _route(client, [destination_id])
    assert _enqueue(client, _event()).status_code == 202

    async def unavailable(**_kwargs):
        raise DeliveryAdapterError(
            "provider_unavailable",
            "Provider unavailable",
            retryable=True,
        )

    assert asyncio.run(
        delivery_worker.run_once("worker-fail-1", adapter=unavailable)
    )
    assert asyncio.run(
        delivery_worker.run_once("worker-fail-2", adapter=unavailable)
    )
    operations = client.get(
        "/api/notify/deliveries",
        params={"status": "dead_letter"},
    ).json()
    assert operations["counts"] == {"dead_letter": 1}
    delivery_id = operations["deliveries"][0]["id"]

    replayed = client.post(
        f"/api/notify/deliveries/{delivery_id}/replay"
    )
    assert replayed.status_code == 200
    assert replayed.json()["status"] == "queued"
    assert replayed.json()["replay_count"] == 1

    async def success(**_kwargs):
        return DeliveryAdapterResult(
            provider_message_id="replayed-success",
            provider_metadata={"adapter": "fixture"},
        )

    assert asyncio.run(
        delivery_worker.run_once("worker-replay", adapter=success)
    )
    completed = client.get(
        f"/api/notify/deliveries/{delivery_id}"
    ).json()
    assert completed["status"] == "succeeded"
    assert [attempt["attempt_number"] for attempt in completed["attempts"]] == [
        1,
        2,
        3,
    ]


def test_dead_letter_history_is_paginated(
    delivery_client,
):
    client, session_factory = delivery_client
    destination_ids = [
        _destination(client, "Dead letter newest"),
        _destination(client, "Dead letter oldest"),
    ]
    _route(client, destination_ids)
    assert _enqueue(client, _event()).status_code == 202

    async def permanent_failure(**_kwargs):
        raise DeliveryAdapterError(
            "provider_rejected",
            "Provider rejected delivery",
            retryable=False,
        )

    assert asyncio.run(
        delivery_worker.run_once(
            "worker-page-1",
            adapter=permanent_failure,
        )
    )
    assert asyncio.run(
        delivery_worker.run_once(
            "worker-page-2",
            adapter=permanent_failure,
        )
    )
    first = client.get(
        "/api/notify/deliveries",
        params={"status": "dead_letter", "limit": 1},
    ).json()

    async def move_first_delivery_out_of_filter():
        async with session_factory() as session:
            row = await session.get(
                NotificationDelivery,
                uuid.UUID(first["deliveries"][0]["id"]),
            )
            assert row is not None
            row.status = "succeeded"
            await session.commit()

    asyncio.run(move_first_delivery_out_of_filter())
    second = client.get(
        "/api/notify/deliveries",
        params={
            "status": "dead_letter",
            "limit": 1,
            "cursor": first["next_cursor"],
        },
    ).json()

    assert first["has_more"] is True
    assert first["next_cursor"] is not None
    assert second["has_more"] is False
    assert second["next_cursor"] is None
    assert first["deliveries"][0]["id"] != second["deliveries"][0]["id"]


def test_expired_dead_letter_cannot_be_replayed(
    delivery_client,
):
    client, session_factory = delivery_client
    destination_id = _destination(client, "Expired replay")
    _route(client, [destination_id])
    assert _enqueue(client, _event()).status_code == 202

    async def permanent_failure(**_kwargs):
        raise DeliveryAdapterError(
            "provider_rejected",
            "Provider rejected delivery",
            retryable=False,
        )

    assert asyncio.run(
        delivery_worker.run_once(
            "worker-expired-replay",
            adapter=permanent_failure,
        )
    )
    delivery_id = client.get(
        "/api/notify/deliveries",
        params={"status": "dead_letter"},
    ).json()["deliveries"][0]["id"]

    async def expire_event():
        async with session_factory() as session:
            event_row = await session.scalar(
                select(NotificationOutboxEvent)
            )
            assert event_row is not None
            payload = dict(event_row.event_payload)
            payload["expires_at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=1)
            ).isoformat()
            event_row.event_payload = payload
            await session.commit()

    asyncio.run(expire_event())
    replayed = client.post(
        f"/api/notify/deliveries/{delivery_id}/replay"
    )
    assert replayed.status_code == 409
    assert "expired" in replayed.json()["detail"].lower()


def test_expired_worker_lease_is_taken_over_without_double_completion(
    delivery_client,
):
    client, session_factory = delivery_client
    destination_id = _destination(client, "Takeover")
    _route(client, [destination_id])
    assert _enqueue(client, _event()).status_code == 202
    start = datetime.now(timezone.utc)

    async def scenario():
        async with session_factory() as session:
            first = await claim_next_delivery(
                session,
                "worker-killed",
                now=start,
                lease_seconds=3,
            )
        assert first is not None
        async with session_factory() as session:
            takeover = await claim_next_delivery(
                session,
                "worker-takeover",
                now=start + timedelta(seconds=4),
                lease_seconds=30,
            )
        assert takeover is not None
        assert takeover.id == first.id
        async with session_factory() as session:
            await complete_delivery(
                session,
                takeover.id,
                "worker-takeover",
                DeliveryResult(
                    provider_message_id="takeover-success",
                    provider_response={"worker": "takeover"},
                ),
                now=start + timedelta(seconds=5),
            )
        async with session_factory() as session:
            with pytest.raises(
                RuntimeError,
                match="lease was lost",
            ):
                await complete_delivery(
                    session,
                    first.id,
                    "worker-killed",
                    DeliveryResult(
                        provider_message_id="duplicate",
                        provider_response={},
                    ),
                    now=start + timedelta(seconds=6),
                )
        async with session_factory() as session:
            row = await session.scalar(select(NotificationDelivery))
            assert row is not None
            assert row.status == "succeeded"
            assert row.provider_message_id == "takeover-success"
            assert row.attempt_count == 2

    asyncio.run(scenario())
    detail = client.get("/api/notify/deliveries").json()["deliveries"][0]
    receipts = client.get(
        f"/api/notify/deliveries/{detail['id']}"
    ).json()["attempts"]
    assert [attempt["outcome"] for attempt in receipts] == [
        "lease_expired",
        "succeeded",
    ]


def test_active_worker_renews_lease_during_slow_provider_call(
    delivery_client,
    monkeypatch,
):
    client, session_factory = delivery_client
    destination_id = _destination(client, "Slow provider")
    _route(client, [destination_id])
    assert _enqueue(client, _event()).status_code == 202
    monkeypatch.setattr(
        delivery_worker.settings,
        "NOTIFICATION_DELIVERY_LEASE_SECONDS",
        3,
    )

    async def slow_success(**_kwargs):
        await asyncio.sleep(4)
        return DeliveryAdapterResult(
            provider_message_id="slow-success",
            provider_metadata={"adapter": "slow-fixture"},
        )

    async def scenario():
        worker = asyncio.create_task(
            delivery_worker.run_once(
                "worker-slow",
                adapter=slow_success,
            )
        )
        await asyncio.sleep(3.5)
        async with session_factory() as session:
            takeover = await claim_next_delivery(
                session,
                "worker-takeover",
                lease_seconds=3,
            )
        assert takeover is None
        assert await worker is True

    asyncio.run(scenario())
    completed = client.get("/api/notify/deliveries").json()
    assert completed["counts"] == {"succeeded": 1}
    assert completed["deliveries"][0]["attempt_count"] == 1


def test_final_expired_lease_becomes_dead_letter(delivery_client):
    client, session_factory = delivery_client
    destination_id = _destination(client, "Expired final lease")
    _route(client, [destination_id])
    assert _enqueue(client, _event()).status_code == 202
    start = datetime.now(timezone.utc)

    async def scenario():
        async with session_factory() as session:
            row = await session.scalar(select(NotificationDelivery))
            assert row is not None
            row.max_attempts = 1
            await session.commit()
        async with session_factory() as session:
            claimed = await claim_next_delivery(
                session,
                "worker-killed-final",
                now=start,
                lease_seconds=3,
            )
            assert claimed is not None
        async with session_factory() as session:
            assert await claim_next_delivery(
                session,
                "worker-after-final",
                now=start + timedelta(seconds=4),
                lease_seconds=3,
            ) is None

    asyncio.run(scenario())
    operations = client.get("/api/notify/deliveries").json()
    assert operations["counts"] == {"dead_letter": 1}
    delivery_id = operations["deliveries"][0]["id"]
    detail = client.get(
        f"/api/notify/deliveries/{delivery_id}"
    ).json()
    assert detail["attempts"][0]["outcome"] == "lease_expired"
    assert detail["attempts"][0]["error_code"] == "lease_expired"


def test_semantic_deduplication_window_reuses_outbox_event(delivery_client):
    client, _session_factory = delivery_client
    destination_id = _destination(client, "Deduplication")
    _route(
        client,
        [destination_id],
        deduplication_window_seconds=300,
    )
    first_event = _event(deduplication_key="analysis:test:semantic")
    second_event = _event(deduplication_key="analysis:test:semantic")
    first = _enqueue(client, first_event)
    second = _enqueue(client, second_event)
    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["deduplicated"] is True
    assert second.json()["event_id"] == first.json()["event_id"]


def test_default_route_cooldown_suppresses_repeated_event(delivery_client):
    client, _session_factory = delivery_client
    destination_id = _destination(client, "Default cooldown")
    policy = client.put(
        "/api/notify/routes/policy",
        json={
            "unmatched_behavior": "default_destinations",
            "default_destination_ids": [destination_id],
            "timezone": "UTC",
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "critical_bypass_quiet_hours": True,
            "cooldown_seconds": 300,
            "deduplication_window_seconds": 0,
        },
    )
    assert policy.status_code == 200, policy.text

    first = _enqueue(client, _event())
    second = _enqueue(client, _event())

    assert first.status_code == 202
    assert first.json()["routing_outcome"] == "route"
    assert second.status_code == 202
    assert second.json()["routing_outcome"] == "suppressed"
    assert second.json()["destination_count"] == 0
    assert "cooldown" in second.json()["reason"]


def test_delivery_operations_are_tenant_scoped(delivery_client):
    client, _session_factory = delivery_client
    destination_id = _destination(client, "Tenant scoped")
    _route(client, [destination_id])
    assert _enqueue(client, _event()).status_code == 202
    owned = client.get("/api/notify/deliveries").json()["deliveries"][0]

    async def other_tenant():
        return destinations.Audience(
            tenant_id=uuid.uuid4(),
            user_key="other-user",
        )

    app.dependency_overrides[delivery._read_audience] = other_tenant
    app.dependency_overrides[delivery._write_audience] = other_tenant
    try:
        operations = client.get("/api/notify/deliveries")
        detail = client.get(
            f"/api/notify/deliveries/{owned['id']}"
        )
        preview = client.get(
            f"/api/notify/deliveries/{owned['id']}/preview"
        )
        replay = client.post(
            f"/api/notify/deliveries/{owned['id']}/replay"
        )
    finally:
        app.dependency_overrides.pop(delivery._read_audience, None)
        app.dependency_overrides.pop(delivery._write_audience, None)

    assert operations.status_code == 200
    assert operations.json() == {
        "counts": {},
        "deliveries": [],
        "has_more": False,
        "next_cursor": None,
    }
    assert detail.status_code == 404
    assert preview.status_code == 404
    assert replay.status_code == 404
