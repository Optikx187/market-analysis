"""Resolve organization and user ownership for customer configuration."""

from dataclasses import dataclass
from uuid import UUID

import httpx
from fastapi import HTTPException, Request

from app.config import settings
from app.service_auth import service_headers

DEFAULT_USER_KEY = "default"
ORGANIZATION_HEADER = "X-Organization-Id"


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    user_key: str


def _organization_id(request: Request) -> str:
    value = request.headers.get(ORGANIZATION_HEADER, "").strip()
    if not value:
        if settings.AUTH_ENABLED:
            raise HTTPException(400, f"{ORGANIZATION_HEADER} is required")
        value = settings.PORTFOLIO_TENANT_ID
    try:
        parsed = str(UUID(value))
    except ValueError as exc:
        raise HTTPException(400, f"{ORGANIZATION_HEADER} must be a UUID") from exc
    configured_organization = str(UUID(settings.PORTFOLIO_TENANT_ID))
    if not settings.AUTH_ENABLED and parsed != configured_organization:
        raise HTTPException(
            403,
            "Single-operator mode is restricted to its configured organization",
        )
    return parsed


def _outbound_token() -> str:
    if (
        settings.INTERNAL_SERVICE_AUTH_MODE.strip().lower()
        == "development-disabled"
    ):
        return settings.INTERNAL_SERVICE_TOKEN.strip()
    return settings.DATA_INGESTION_INTERNAL_TOKEN.strip()


async def resolve_tenant_context(
    request: Request,
    permission: str,
) -> TenantContext:
    organization_id = _organization_id(request)
    if not settings.AUTH_ENABLED:
        return TenantContext(
            tenant_id=organization_id,
            user_key=DEFAULT_USER_KEY,
        )

    caller = request.headers.get("X-Service-Identity", "").strip()
    authorization = request.headers.get("Authorization", "")
    if (
        caller in {"quant-engine", "portfolio-engine"}
        and not authorization.startswith("Bearer ")
    ):
        if not permission.endswith(".read"):
            raise HTTPException(
                403,
                "Internal analytics callers have read-only tenant access",
            )
        user_key = request.headers.get("X-User-Key", "").strip()
        if not user_key:
            raise HTTPException(400, "X-User-Key is required")
        return TenantContext(
            tenant_id=organization_id,
            user_key=user_key,
        )

    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")
    token = _outbound_token()
    if not token:
        raise HTTPException(503, "Tenant authorization is not configured")

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                (
                    f"{settings.PORTFOLIO_ENGINE_URL.rstrip('/')}"
                    "/internal/organizations/authorize"
                ),
                headers={
                    **service_headers("data-ingestion", token),
                    "Authorization": authorization,
                },
                json={
                    "organization_id": organization_id,
                    "permission": permission,
                },
            )
    except httpx.HTTPError as exc:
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

    authorized_organization = payload.get("organization_id")
    user_key = payload.get("user_key")
    if (
        authorized_organization != organization_id
        or not isinstance(user_key, str)
        or not user_key
    ):
        raise HTTPException(
            503,
            "Organization authorization returned an invalid context",
        )
    return TenantContext(
        tenant_id=organization_id,
        user_key=user_key,
    )


async def require_watchlist_read(request: Request) -> TenantContext:
    return await resolve_tenant_context(request, "watchlist.read")


async def require_watchlist_write(request: Request) -> TenantContext:
    return await resolve_tenant_context(request, "watchlist.write")


async def require_price_alerts_read(request: Request) -> TenantContext:
    return await resolve_tenant_context(request, "price_alerts.read")


async def require_price_alerts_write(request: Request) -> TenantContext:
    return await resolve_tenant_context(request, "price_alerts.write")
