import asyncio
import uuid
from pathlib import Path

import database
import destinations
import httpx
import migration_state
import pytest
from alembic import command
from alembic.config import Config
from credential_store import generate_test_key
from fastapi.testclient import TestClient
from main import app
from models import (
    NotificationDestination,
    NotificationDestinationSecret,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture()
def destination_client(tmp_path: Path, monkeypatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'notifications.db'}"
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_DATABASE_URL",
        f"sqlite+aiosqlite:///{tmp_path / 'notifications.db'}",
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
        yield client, session_factory
    asyncio.run(engine.dispose())


def create_discord(
    client: TestClient,
    *,
    name: str,
    secret: str,
):
    return client.post(
        "/api/notify/destinations",
        json={
            "name": name,
            "provider": "discord",
            "configuration": {
                "WEBHOOK_URL": f"https://discord.invalid/{secret}",
            },
        },
    )


def test_multiple_destinations_encrypt_mask_and_never_return_secrets(
    destination_client,
):
    client, session_factory = destination_client
    first_secret = "first-private-webhook-token"
    second_secret = "second-private-webhook-token"
    first = create_discord(client, name="Primary alerts", secret=first_secret)
    second = create_discord(client, name="Backup alerts", secret=second_secret)

    assert first.status_code == 201
    assert second.status_code == 201
    response_text = first.text + second.text
    assert first_secret not in response_text
    assert second_secret not in response_text
    assert "••••••••" in first.text

    listed = client.get("/api/notify/destinations")
    assert listed.status_code == 200
    assert len(listed.json()) == 2
    assert first_secret not in listed.text
    assert second_secret not in listed.text

    async def stored_secrets() -> list[str]:
        async with session_factory() as session:
            return list(
                (
                    await session.scalars(
                        select(NotificationDestinationSecret.ciphertext)
                    )
                ).all()
            )

    ciphertexts = asyncio.run(stored_secrets())
    assert len(ciphertexts) == 2
    assert all(value.startswith("fernet$") for value in ciphertexts)
    assert first_secret not in "".join(ciphertexts)
    assert second_secret not in "".join(ciphertexts)


def test_destination_lifecycle_and_fake_verification(destination_client):
    client, session_factory = destination_client
    created = create_discord(
        client,
        name="Lifecycle alerts",
        secret="private-webhook-token",
    )
    destination_id = created.json()["id"]

    verified = client.post(
        f"/api/notify/destinations/{destination_id}/verify"
    )
    assert verified.status_code == 200
    body = verified.json()
    assert body["destination"]["health_status"] == "healthy"
    assert body["destination"]["provider_metadata"] == {
        "adapter": "deterministic-fake",
        "test_event": "notification.destination.test.v1",
    }
    assert body["provider_message_id"].startswith("fake-discord-")

    disabled = client.patch(
        f"/api/notify/destinations/{destination_id}",
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    blocked = client.post(
        f"/api/notify/destinations/{destination_id}/verify"
    )
    assert blocked.status_code == 409

    deleted = client.delete(
        f"/api/notify/destinations/{destination_id}"
    )
    assert deleted.status_code == 204
    assert client.get(
        f"/api/notify/destinations/{destination_id}"
    ).status_code == 404

    async def row_counts() -> tuple[int, int]:
        async with session_factory() as session:
            destinations_count = await session.scalar(
                select(func.count()).select_from(NotificationDestination)
            )
            secrets_count = await session.scalar(
                select(func.count()).select_from(
                    NotificationDestinationSecret
                )
            )
            return int(destinations_count), int(secrets_count)

    assert asyncio.run(row_counts()) == (0, 0)


def test_secret_replacement_resets_health_and_masks_new_value(
    destination_client,
):
    client, _session_factory = destination_client
    created = create_discord(
        client,
        name="Rotating alerts",
        secret="first-private-token",
    )
    destination_id = created.json()["id"]
    assert client.post(
        f"/api/notify/destinations/{destination_id}/verify"
    ).status_code == 200

    replacement = "replacement-private-token"
    updated = client.patch(
        f"/api/notify/destinations/{destination_id}",
        json={
            "configuration": {
                "WEBHOOK_URL": f"https://discord.invalid/{replacement}",
            },
        },
    )
    assert updated.status_code == 200
    assert updated.json()["health_status"] == "unverified"
    assert updated.json()["last_verified_at"] is None
    assert replacement not in updated.text


def test_invalid_secret_replacement_returns_validation_error(
    destination_client,
):
    client, _session_factory = destination_client
    created = create_discord(
        client,
        name="Invalid rotation",
        secret="first-private-token",
    )
    destination_id = created.json()["id"]

    updated = client.patch(
        f"/api/notify/destinations/{destination_id}",
        json={"configuration": {"TELEGRAM_BOT_TOKEN": "wrong-provider"}},
    )

    assert updated.status_code == 422
    assert updated.json() == {
        "detail": "Missing required discord fields: WEBHOOK_URL"
    }


def test_cross_tenant_access_is_denied(destination_client):
    client, _session_factory = destination_client
    created = create_discord(
        client,
        name="Tenant one alerts",
        secret="private-token",
    )
    destination_id = created.json()["id"]
    other_tenant = str(uuid.UUID("00000000-0000-7000-8000-000000000099"))
    headers = {"X-Organization-Id": other_tenant}

    assert client.get(
        "/api/notify/destinations",
        headers=headers,
    ).status_code == 403
    assert client.get(
        f"/api/notify/destinations/{destination_id}",
        headers=headers,
    ).status_code == 403
    assert client.patch(
        f"/api/notify/destinations/{destination_id}",
        headers=headers,
        json={"enabled": False},
    ).status_code == 403
    assert client.delete(
        f"/api/notify/destinations/{destination_id}",
        headers=headers,
    ).status_code == 403


def test_configuration_rejects_missing_and_unknown_fields(destination_client):
    client, _session_factory = destination_client
    missing = client.post(
        "/api/notify/destinations",
        json={
            "name": "Incomplete",
            "provider": "telegram",
            "configuration": {"TELEGRAM_CHAT_ID": "123"},
        },
    )
    assert missing.status_code == 422

    submitted_secret = "private-webhook-must-not-be-echoed"
    unknown = client.post(
        "/api/notify/destinations",
        json={
            "name": "Unexpected",
            "provider": "discord",
            "configuration": {
                "WEBHOOK_URL": (
                    f"https://discord.invalid/{submitted_secret}"
                ),
                "UNEXPECTED_SECRET": "not-allowed",
            },
        },
    )
    assert unknown.status_code == 422
    assert submitted_secret not in unknown.text
    assert "Unsupported discord fields: UNEXPECTED_SECRET" in unknown.text


@pytest.mark.parametrize(
    ("provider", "configuration"),
    [
        (
            "discord",
            {"WEBHOOK_URL": "https://discord.invalid/test"},
        ),
        (
            "slack",
            {"WEBHOOK_URL": "https://slack.invalid/test"},
        ),
        (
            "telegram",
            {
                "TELEGRAM_BOT_TOKEN": "test-bot-token",
                "TELEGRAM_CHAT_ID": "test-chat",
            },
        ),
        (
            "email",
            {
                "SMTP_HOST": "smtp.invalid",
                "SMTP_PORT": 587,
                "EMAIL_TO": "sandbox@example.invalid",
            },
        ),
        (
            "sms",
            {
                "TWILIO_ACCOUNT_SID": "test-account",
                "TWILIO_AUTH_TOKEN": "test-token",
                "TWILIO_FROM_NUMBER": "+15555550100",
                "SMS_TO_NUMBER": "+15555550101",
            },
        ),
    ],
)
def test_each_provider_has_a_deterministic_fake_adapter(
    destination_client,
    provider,
    configuration,
):
    client, _session_factory = destination_client
    created = client.post(
        "/api/notify/destinations",
        json={
            "name": f"{provider} test",
            "provider": provider,
            "configuration": configuration,
        },
    )
    assert created.status_code == 201
    verified = client.post(
        f"/api/notify/destinations/{created.json()['id']}/verify"
    )
    assert verified.status_code == 200
    assert verified.json()["provider_message_id"].startswith(
        f"fake-{provider}-"
    )


def test_authenticated_cross_tenant_lookup_returns_not_found(
    destination_client,
    monkeypatch,
):
    client, _session_factory = destination_client
    tenant_one = "00000000-0000-7000-8000-000000000011"
    tenant_two = "00000000-0000-7000-8000-000000000022"

    class AuthorizationClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url, *, json, **_kwargs):
            request = httpx.Request("POST", "http://portfolio.test/authorize")
            return httpx.Response(
                200,
                request=request,
                json={
                    "organization_id": json["organization_id"],
                    "user_key": "authenticated-user",
                },
            )

    monkeypatch.setattr(
        destinations.httpx,
        "AsyncClient",
        lambda **_kwargs: AuthorizationClient(),
    )
    monkeypatch.setattr(destinations.settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_GATEWAY_INTERNAL_TOKEN",
        "notification-gateway-test-token-0001",
    )
    first_headers = {
        "Authorization": "Bearer user-token",
        "X-Organization-Id": tenant_one,
    }
    created = client.post(
        "/api/notify/destinations",
        headers=first_headers,
        json={
            "name": "Tenant one",
            "provider": "discord",
            "configuration": {
                "WEBHOOK_URL": "https://discord.invalid/tenant-one",
            },
        },
    )
    assert created.status_code == 201
    destination_id = created.json()["id"]

    second_headers = {
        "Authorization": "Bearer user-token",
        "X-Organization-Id": tenant_two,
    }
    assert client.get(
        f"/api/notify/destinations/{destination_id}",
        headers=second_headers,
    ).status_code == 404
    assert client.patch(
        f"/api/notify/destinations/{destination_id}",
        headers=second_headers,
        json={"enabled": False},
    ).status_code == 404
    assert client.delete(
        f"/api/notify/destinations/{destination_id}",
        headers=second_headers,
    ).status_code == 404


def test_authenticated_destinations_are_shared_within_tenant(
    destination_client,
    monkeypatch,
):
    client, _session_factory = destination_client
    tenant = "00000000-0000-7000-8000-000000000011"

    class AuthorizationClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url, *, json, headers, **_kwargs):
            request = httpx.Request("POST", "http://portfolio.test/authorize")
            return httpx.Response(
                200,
                request=request,
                json={
                    "organization_id": json["organization_id"],
                    "user_key": headers["Authorization"].removeprefix(
                        "Bearer "
                    ),
                },
            )

    monkeypatch.setattr(
        destinations.httpx,
        "AsyncClient",
        lambda **_kwargs: AuthorizationClient(),
    )
    monkeypatch.setattr(destinations.settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(
        destinations.settings,
        "NOTIFICATION_GATEWAY_INTERNAL_TOKEN",
        "notification-gateway-test-token-0001",
    )
    creator_headers = {
        "Authorization": "Bearer creator",
        "X-Organization-Id": tenant,
    }
    created = client.post(
        "/api/notify/destinations",
        headers=creator_headers,
        json={
            "name": "Workspace alerts",
            "provider": "discord",
            "configuration": {
                "WEBHOOK_URL": "https://discord.invalid/workspace",
            },
        },
    )
    assert created.status_code == 201
    destination_id = created.json()["id"]

    operator_headers = {
        "Authorization": "Bearer operator",
        "X-Organization-Id": tenant,
    }
    listed = client.get(
        "/api/notify/destinations",
        headers=operator_headers,
    )
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()] == [destination_id]
    assert client.patch(
        f"/api/notify/destinations/{destination_id}",
        headers=operator_headers,
        json={"enabled": False},
    ).status_code == 200
