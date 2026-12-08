import asyncio

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import tenant_context
from app.config import settings

ORGANIZATION_ID = "00000000-0000-7000-8000-000000000001"
OTHER_ORGANIZATION_ID = "00000000-0000-7000-8000-000000000002"


def _request(headers: dict[str, str]) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "path": "/api/assets",
        "raw_path": b"/api/assets",
        "query_string": b"",
        "headers": [
            (key.lower().encode(), value.encode())
            for key, value in headers.items()
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    })


def test_single_operator_context_is_fixed_to_configured_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "PORTFOLIO_TENANT_ID", ORGANIZATION_ID)

    context = asyncio.run(
        tenant_context.resolve_tenant_context(
            _request({}),
            "watchlist.read",
        )
    )
    assert context == tenant_context.TenantContext(
        tenant_id=ORGANIZATION_ID,
        user_key="default",
    )

    with pytest.raises(HTTPException) as denied:
        asyncio.run(
            tenant_context.resolve_tenant_context(
                _request({
                    "X-Organization-Id": OTHER_ORGANIZATION_ID,
                }),
                "watchlist.read",
            )
        )
    assert denied.value.status_code == 403


def test_authenticated_edge_context_is_authorized_by_portfolio_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "INTERNAL_SERVICE_AUTH_MODE", "required")
    monkeypatch.setattr(
        settings,
        "DATA_INGESTION_INTERNAL_TOKEN",
        "data-ingestion-token-with-at-least-32-bytes",
    )
    original_client = httpx.AsyncClient

    async def authorize(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Service-Identity"] == "data-ingestion"
        assert request.headers["Authorization"] == "Bearer user-token"
        assert request.url.path == "/internal/organizations/authorize"
        return httpx.Response(
            200,
            request=request,
            json={
                "organization_id": ORGANIZATION_ID,
                "user_key": "user-42",
                "role": "analyst",
                "permission": "watchlist.read",
            },
        )

    transport = httpx.MockTransport(authorize)
    monkeypatch.setattr(
        tenant_context.httpx,
        "AsyncClient",
        lambda **_kwargs: original_client(transport=transport),
    )

    context = asyncio.run(
        tenant_context.resolve_tenant_context(
            _request({
                "Authorization": "Bearer user-token",
                "X-Organization-Id": ORGANIZATION_ID,
                "X-Service-Identity": "edge",
            }),
            "watchlist.read",
        )
    )
    assert context == tenant_context.TenantContext(
        tenant_id=ORGANIZATION_ID,
        user_key="user-42",
    )
    forwarded_context = asyncio.run(
        tenant_context.resolve_tenant_context(
            _request({
                "Authorization": "Bearer user-token",
                "X-Organization-Id": ORGANIZATION_ID,
                "X-Service-Identity": "quant-engine",
            }),
            "watchlist.read",
        )
    )
    assert forwarded_context == context


def test_internal_analytics_context_is_explicit_and_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    request = _request({
        "X-Service-Identity": "quant-engine",
        "X-Organization-Id": ORGANIZATION_ID,
        "X-User-Key": "scanner-user",
    })

    context = asyncio.run(
        tenant_context.resolve_tenant_context(
            request,
            "watchlist.read",
        )
    )
    assert context.user_key == "scanner-user"

    with pytest.raises(HTTPException) as denied:
        asyncio.run(
            tenant_context.resolve_tenant_context(
                request,
                "watchlist.write",
            )
        )
    assert denied.value.status_code == 403
