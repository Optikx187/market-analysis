import asyncio
from pathlib import Path

import database
import destinations
import migration_state
import pytest
from alembic import command
from alembic.config import Config
from credential_store import generate_test_key
from fastapi.testclient import TestClient
from main import app
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture()
def routing_client(tmp_path: Path, monkeypatch):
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
    with TestClient(app) as client:
        yield client
    asyncio.run(engine.dispose())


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
    assert response.status_code == 201
    return response.json()["id"]


def _rule(
    client: TestClient,
    *,
    name: str,
    priority: int,
    destinations: list[str],
    conditions: dict[str, list[str]],
    cooldown_seconds: int | None = None,
) -> dict:
    response = client.post(
        "/api/notify/routes/rules",
        json={
            "name": name,
            "priority": priority,
            "destination_ids": destinations,
            "conditions": conditions,
            "cooldown_seconds": cooldown_seconds,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_ordered_multi_destination_preview_and_quiet_hours(routing_client):
    client = routing_client
    primary = _destination(client, "Primary")
    escalation = _destination(client, "Escalation")
    _rule(
        client,
        name="Critical recommendations",
        priority=10,
        destinations=[primary, escalation],
        conditions={
            "event_types": ["analysis.recommendation.v1"],
            "analysis_modules": ["current-signal-analysis"],
            "severities": ["critical"],
            "tickers": ["btc"],
            "tags": ["portfolio"],
            "strategies": ["trend"],
            "horizons": ["intraday"],
        },
        cooldown_seconds=30,
    )
    _rule(
        client,
        name="Recommendation fallback",
        priority=20,
        destinations=[primary],
        conditions={"event_types": ["analysis.recommendation.v1"]},
    )
    policy = client.put(
        "/api/notify/routes/policy",
        json={
            "unmatched_behavior": "drop",
            "timezone": "America/New_York",
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "07:00",
            "critical_bypass_quiet_hours": True,
            "cooldown_seconds": 90,
            "deduplication_window_seconds": 600,
        },
    )
    assert policy.status_code == 200, policy.text

    critical = client.post(
        "/api/notify/routes/preview",
        json={
            "event_type": "analysis.recommendation.v1",
            "analysis_module": "current-signal-analysis",
            "severity": "CRITICAL",
            "ticker": "btc",
            "tags": ["portfolio", "ranked"],
            "strategy": "trend",
            "horizon": "intraday",
            "occurred_at": "2026-01-06T04:00:00Z",
        },
    )
    assert critical.status_code == 200, critical.text
    body = critical.json()
    assert body["outcome"] == "route"
    assert body["matched_rule_name"] == "Critical recommendations"
    assert {item["id"] for item in body["destinations"]} == {
        primary,
        escalation,
    }
    assert body["quiet_hours_active"] is True
    assert body["critical_bypass_applied"] is True
    assert body["cooldown_seconds"] == 30
    assert body["deduplication_window_seconds"] == 600
    assert body["deduplication_key"].startswith(
        "notification:analysis.recommendation.v1:"
    )

    warning = client.post(
        "/api/notify/routes/preview",
        json={
            "event_type": "analysis.recommendation.v1",
            "severity": "warning",
            "occurred_at": "2026-01-06T04:00:00Z",
        },
    )
    assert warning.status_code == 200
    warning_body = warning.json()
    assert warning_body["matched_rule_name"] == "Recommendation fallback"
    assert warning_body["outcome"] == "suppressed"
    assert warning_body["destinations"] == []
    assert warning_body["critical_bypass_applied"] is False

    daytime = client.post(
        "/api/notify/routes/preview",
        json={
            "event_type": "analysis.recommendation.v1",
            "severity": "warning",
            "occurred_at": "2026-01-06T17:00:00Z",
        },
    ).json()
    assert daytime["outcome"] == "route"
    assert daytime["quiet_hours_active"] is False

    client.put(
        "/api/notify/routes/policy",
        json={
            "unmatched_behavior": "drop",
            "timezone": "America/New_York",
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "07:00",
            "critical_bypass_quiet_hours": False,
            "cooldown_seconds": 90,
            "deduplication_window_seconds": 600,
        },
    )
    respected = client.post(
        "/api/notify/routes/preview",
        json={
            "event_type": "analysis.recommendation.v1",
            "analysis_module": "current-signal-analysis",
            "severity": "critical",
            "ticker": "BTC",
            "tags": ["portfolio"],
            "strategy": "trend",
            "horizon": "intraday",
            "occurred_at": "2026-01-06T04:00:00Z",
        },
    ).json()
    assert respected["outcome"] == "suppressed"
    assert respected["critical_bypass_applied"] is False


def test_unmatched_defaults_disabled_destinations_and_explanations(
    routing_client,
):
    client = routing_client
    default_id = _destination(client, "Default")
    configured = client.put(
        "/api/notify/routes/policy",
        json={
            "unmatched_behavior": "default_destinations",
            "default_destination_ids": [default_id],
            "timezone": "UTC",
            "cooldown_seconds": 0,
            "deduplication_window_seconds": 120,
        },
    )
    assert configured.status_code == 200
    _rule(
        client,
        name="Price alerts",
        priority=1,
        destinations=[default_id],
        conditions={"event_types": ["price.alert.v1"]},
    )

    unmatched = client.post(
        "/api/notify/routes/preview",
        json={
            "event_type": "analysis.signal.v1",
            "severity": "info",
            "deduplication_key": "stable-source-key",
        },
    ).json()
    assert unmatched["outcome"] == "route"
    assert unmatched["matched_rule_id"] is None
    assert unmatched["destinations"][0]["id"] == default_id
    assert unmatched["deduplication_key"] == "stable-source-key"
    assert unmatched["explanations"][0]["matched"] is False

    disabled = client.patch(
        f"/api/notify/destinations/{default_id}",
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    preview = client.post(
        "/api/notify/routes/preview",
        json={"event_type": "analysis.signal.v1"},
    ).json()
    assert preview["outcome"] == "drop"
    assert "disabled or unavailable" in preview["reason"]
    deleted = client.delete(f"/api/notify/destinations/{default_id}")
    assert deleted.status_code == 204
    configuration = client.get("/api/notify/routes")
    assert configuration.status_code == 200
    assert (
        configuration.json()["policy"]["unmatched_behavior"]
        == "default_destinations"
    )
    assert configuration.json()["policy"]["default_destination_ids"] == []
    after_delete = client.post(
        "/api/notify/routes/preview",
        json={"event_type": "analysis.signal.v1"},
    )
    assert after_delete.status_code == 200
    assert after_delete.json()["outcome"] == "drop"


def test_routing_validation_conflicts_and_tenant_boundary(routing_client):
    client = routing_client
    safe_default = client.post(
        "/api/notify/routes/preview",
        json={"event_type": "unknown.event.v1"},
    ).json()
    assert safe_default["outcome"] == "drop"
    assert "drops unmatched events" in safe_default["reason"]
    destination_id = _destination(client, "Only")
    invalid_default = client.put(
        "/api/notify/routes/policy",
        json={
            "unmatched_behavior": "default_destinations",
            "default_destination_ids": [],
        },
    )
    assert invalid_default.status_code == 422
    invalid_timezone = client.put(
        "/api/notify/routes/policy",
        json={"unmatched_behavior": "drop", "timezone": "Mars/Olympus"},
    )
    assert invalid_timezone.status_code == 422
    first = _rule(
        client,
        name="First",
        priority=10,
        destinations=[destination_id],
        conditions={},
    )
    updated = client.patch(
        f"/api/notify/routes/rules/{first['id']}",
        json={
            "name": "First updated",
            "priority": 5,
            "conditions": {"severities": ["critical"]},
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "First updated"
    assert updated.json()["conditions"]["severities"] == ["critical"]
    conflict = client.post(
        "/api/notify/routes/rules",
        json={
            "name": "Second",
            "priority": 5,
            "destination_ids": [destination_id],
            "conditions": {},
        },
    )
    assert conflict.status_code == 409
    deleted = client.delete(f"/api/notify/routes/rules/{first['id']}")
    assert deleted.status_code == 204
    foreign = client.get(
        "/api/notify/routes",
        headers={
            "X-Organization-Id": "22222222-2222-4222-8222-222222222222"
        },
    )
    assert foreign.status_code == 403
