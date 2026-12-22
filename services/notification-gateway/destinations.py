import uuid
from datetime import datetime, timezone
from typing import Literal

import httpx
from credential_store import DestinationCredentialCipher
from database import get_db
from destination_adapters import verify_destination
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from models import (
    NotificationDestination,
    NotificationDestinationSecret,
)
from pydantic import BaseModel, Field, field_validator, model_validator
from service_auth import service_headers
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config import settings


Provider = Literal["discord", "telegram", "slack", "email", "sms"]
HealthStatus = Literal["unverified", "healthy", "degraded"]

PROVIDER_FIELDS: dict[str, tuple[str, ...]] = {
    "discord": ("WEBHOOK_URL",),
    "slack": ("WEBHOOK_URL",),
    "telegram": ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"),
    "email": ("SMTP_HOST", "EMAIL_TO"),
    "sms": (
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_FROM_NUMBER",
        "SMS_TO_NUMBER",
    ),
}
OPTIONAL_PROVIDER_FIELDS: dict[str, frozenset[str]] = {
    "email": frozenset({
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "EMAIL_FROM",
    }),
}
SENSITIVE_FIELDS = frozenset({
    "WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN",
    "SMTP_PASSWORD",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
})

router = APIRouter(prefix="/api/notify/destinations", tags=["destinations"])


class DestinationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    provider: Provider
    enabled: bool = True
    configuration: dict[str, object]

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @model_validator(mode="after")
    def validate_configuration(self) -> "DestinationCreate":
        self.configuration = validate_provider_configuration(
            self.provider,
            self.configuration,
        )
        return self


class DestinationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None
    configuration: dict[str, object] | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class DestinationResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    user_key: str
    name: str
    provider: Provider
    enabled: bool
    masked_configuration: dict[str, str]
    health_status: HealthStatus
    provider_metadata: dict[str, object]
    last_verified_at: datetime | None
    last_error_code: str | None
    created_at: datetime
    updated_at: datetime


class DestinationVerificationResponse(BaseModel):
    destination: DestinationResponse
    provider_message_id: str | None


class Audience(BaseModel):
    tenant_id: uuid.UUID
    user_key: str


def validate_provider_configuration(
    provider: str,
    configuration: dict[str, object],
) -> dict[str, object]:
    required = set(PROVIDER_FIELDS[provider])
    allowed = required | set(OPTIONAL_PROVIDER_FIELDS.get(provider, ()))
    unexpected = set(configuration) - allowed
    missing = {
        key
        for key in required
        if not isinstance(configuration.get(key), str)
        or not str(configuration[key]).strip()
    }
    if missing:
        raise ValueError(
            f"Missing required {provider} fields: "
            + ", ".join(sorted(missing))
        )
    if unexpected:
        raise ValueError(
            f"Unsupported {provider} fields: "
            + ", ".join(sorted(unexpected))
        )
    cleaned: dict[str, object] = {}
    for key, value in configuration.items():
        if key == "SMTP_PORT":
            try:
                port = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("SMTP_PORT must be an integer") from exc
            if not 1 <= port <= 65535:
                raise ValueError("SMTP_PORT must be between 1 and 65535")
            cleaned[key] = port
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        cleaned[key] = value.strip()
    if provider in {"discord", "slack"}:
        url = str(cleaned["WEBHOOK_URL"])
        if settings.NOTIFICATION_MODE.strip().lower() == "live" and not (
            url.startswith("https://")
        ):
            raise ValueError("Live webhook destinations require HTTPS")
    return cleaned


def masked_configuration(
    configuration: dict[str, object],
) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, raw_value in configuration.items():
        value = str(raw_value)
        if key in SENSITIVE_FIELDS:
            suffix = value[-4:] if len(value) >= 4 else ""
            result[key] = f"••••••••{suffix}"
        else:
            result[key] = value
    return result


def _cipher() -> DestinationCredentialCipher:
    try:
        return DestinationCredentialCipher(settings.CREDENTIAL_ENCRYPTION_KEYS)
    except RuntimeError as exc:
        raise HTTPException(
            503,
            "Notification destination encryption is not configured",
        ) from exc


async def _audience(request: Request, permission: str) -> Audience:
    organization = request.headers.get("X-Organization-Id", "").strip()
    authorization = request.headers.get("Authorization", "").strip()
    configured_tenant = uuid.UUID(settings.PORTFOLIO_TENANT_ID)
    if not settings.AUTH_ENABLED:
        if organization:
            try:
                requested_tenant = uuid.UUID(organization)
            except ValueError as exc:
                raise HTTPException(404, "Organization not found") from exc
            if requested_tenant != configured_tenant:
                raise HTTPException(
                    403,
                    "Single-operator mode is restricted to its configured "
                    "organization",
                )
        return Audience(tenant_id=configured_tenant, user_key="default")
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")
    if not organization:
        raise HTTPException(400, "X-Organization-Id is required")
    try:
        parsed_organization = uuid.UUID(organization)
    except ValueError as exc:
        raise HTTPException(404, "Organization not found") from exc
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                (
                    f"{settings.PORTFOLIO_ENGINE_URL.rstrip('/')}"
                    "/internal/organizations/authorize"
                ),
                headers={
                    **service_headers(
                        "notification-gateway",
                        settings.NOTIFICATION_GATEWAY_INTERNAL_TOKEN,
                    ),
                    "Authorization": authorization,
                },
                json={
                    "organization_id": organization,
                    "permission": permission,
                },
            )
    except (httpx.HTTPError, RuntimeError) as exc:
        raise HTTPException(
            503,
            "Organization authorization is unavailable",
        ) from exc
    if response.status_code in {400, 401, 403, 404}:
        raise HTTPException(response.status_code, "Organization access denied")
    try:
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            503,
            "Organization authorization is unavailable",
        ) from exc
    if (
        payload.get("organization_id") != organization
        or not isinstance(payload.get("user_key"), str)
        or not payload["user_key"]
    ):
        raise HTTPException(
            503,
            "Organization authorization returned an invalid context",
        )
    return Audience(
        tenant_id=parsed_organization,
        user_key=payload["user_key"],
    )


async def _read_audience(request: Request) -> Audience:
    return await _audience(request, "notifications.read")


async def _write_audience(request: Request) -> Audience:
    return await _audience(request, "notifications.write")


def _serialize(row: NotificationDestination) -> DestinationResponse:
    return DestinationResponse(
        id=row.id,
        tenant_id=row.tenant_id,
        user_key=row.user_key,
        name=row.name,
        provider=row.provider,
        enabled=row.enabled,
        masked_configuration=row.masked_configuration,
        health_status=row.health_status,
        provider_metadata=row.provider_metadata or {},
        last_verified_at=row.last_verified_at,
        last_error_code=row.last_error_code,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _owned_destination(
    db: AsyncSession,
    destination_id: uuid.UUID,
    audience: Audience,
    *,
    include_secret: bool = False,
) -> NotificationDestination:
    statement = select(NotificationDestination).where(
        NotificationDestination.id == destination_id,
        NotificationDestination.tenant_id == audience.tenant_id,
    )
    if include_secret:
        statement = statement.options(
            selectinload(NotificationDestination.secret)
        )
    row = await db.scalar(statement)
    if row is None:
        raise HTTPException(404, "Notification destination not found")
    return row


@router.get("", response_model=list[DestinationResponse])
async def list_destinations(
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.scalars(
            select(NotificationDestination)
            .where(
                NotificationDestination.tenant_id == audience.tenant_id,
            )
            .order_by(
                NotificationDestination.provider,
                NotificationDestination.name,
            )
        )
    ).all()
    return [_serialize(row) for row in rows]


@router.post("", response_model=DestinationResponse, status_code=201)
async def create_destination(
    payload: DestinationCreate,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    destination_id = uuid.uuid4()
    secret_reference = uuid.uuid4()
    row = NotificationDestination(
        id=destination_id,
        tenant_id=audience.tenant_id,
        user_key=audience.user_key,
        name=payload.name,
        provider=payload.provider,
        enabled=payload.enabled,
        secret_reference=secret_reference,
        masked_configuration=masked_configuration(payload.configuration),
        health_status="unverified",
        provider_metadata={},
        last_verified_at=None,
        last_error_code=None,
        created_at=now,
        updated_at=now,
    )
    row.secret = NotificationDestinationSecret(
        id=secret_reference,
        tenant_id=audience.tenant_id,
        destination_id=destination_id,
        ciphertext=_cipher().encrypt(payload.configuration),
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            409,
            "A destination with this name already exists",
        ) from exc
    await db.refresh(row)
    return _serialize(row)


@router.get("/{destination_id}", response_model=DestinationResponse)
async def get_destination(
    destination_id: uuid.UUID,
    audience: Audience = Depends(_read_audience),
    db: AsyncSession = Depends(get_db),
):
    return _serialize(
        await _owned_destination(db, destination_id, audience)
    )


@router.patch("/{destination_id}", response_model=DestinationResponse)
async def update_destination(
    destination_id: uuid.UUID,
    payload: DestinationUpdate,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_destination(
        db,
        destination_id,
        audience,
        include_secret=True,
    )
    if payload.name is not None:
        row.name = payload.name
    if payload.enabled is not None:
        row.enabled = payload.enabled
    if payload.configuration is not None:
        try:
            configuration = validate_provider_configuration(
                row.provider,
                payload.configuration,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        row.secret.ciphertext = _cipher().encrypt(configuration)
        row.secret.updated_at = datetime.now(timezone.utc)
        row.masked_configuration = masked_configuration(configuration)
        row.health_status = "unverified"
        row.last_verified_at = None
        row.last_error_code = None
        row.provider_metadata = {}
    row.updated_at = datetime.now(timezone.utc)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            409,
            "A destination with this name already exists",
        ) from exc
    await db.refresh(row)
    return _serialize(row)


@router.delete("/{destination_id}", status_code=204)
async def delete_destination(
    destination_id: uuid.UUID,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_destination(
        db,
        destination_id,
        audience,
        include_secret=True,
    )
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)


@router.post(
    "/{destination_id}/verify",
    response_model=DestinationVerificationResponse,
)
async def verify_owned_destination(
    destination_id: uuid.UUID,
    audience: Audience = Depends(_write_audience),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned_destination(
        db,
        destination_id,
        audience,
        include_secret=True,
    )
    if not row.enabled:
        raise HTTPException(409, "Disabled destinations cannot be verified")
    try:
        configuration = _cipher().decrypt(row.secret.ciphertext)
        result = await verify_destination(
            provider=row.provider,
            destination_id=str(row.id),
            configuration=configuration,
        )
    except Exception as exc:
        row.health_status = "degraded"
        row.last_error_code = type(exc).__name__
        row.last_verified_at = datetime.now(timezone.utc)
        row.updated_at = row.last_verified_at
        row.provider_metadata = {}
        await db.commit()
        raise HTTPException(
            502,
            "Destination verification failed",
        ) from exc
    row.health_status = "healthy"
    row.last_error_code = None
    row.last_verified_at = datetime.now(timezone.utc)
    row.updated_at = row.last_verified_at
    row.provider_metadata = result.provider_metadata
    await db.commit()
    await db.refresh(row)
    return DestinationVerificationResponse(
        destination=_serialize(row),
        provider_message_id=result.provider_message_id,
    )
