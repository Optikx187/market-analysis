import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from app import main
from app.config import Settings
from pydantic import ValidationError


@pytest.mark.parametrize("value", ["*", "https://market.lab.example/path"])
def test_allowed_origins_reject_wildcards_and_paths(value: str) -> None:
    with pytest.raises(ValueError, match="Invalid allowed origin"):
        _ = Settings(
            _env_file=None,
            ALLOWED_ORIGINS=value,
        ).allowed_origins


def test_quant_service_accepts_only_edge_and_portfolio() -> None:
    settings = Settings(
        _env_file=None,
        EDGE_INTERNAL_TOKEN="edge",
        PORTFOLIO_ENGINE_INTERNAL_TOKEN="portfolio",
    )

    assert settings.internal_allowed_callers == {
        "edge": "edge",
        "portfolio-engine": "portfolio",
    }


@pytest.mark.parametrize("value", [1_023, 10_485_761])
def test_request_body_limit_fails_during_settings_load(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(
            INTERNAL_MAX_REQUEST_BODY_BYTES=value,
            _env_file=None,
        )


def test_quant_internal_calls_use_quant_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "quant-internal-token-value-0000000001"
    monkeypatch.setattr(main.settings, "INTERNAL_SERVICE_AUTH_MODE", "required")
    monkeypatch.setattr(main.settings, "QUANT_ENGINE_INTERNAL_TOKEN", token)

    assert main._internal_headers() == {
        "X-Service-Identity": "quant-engine",
        "X-Internal-Service-Token": token,
        "X-Organization-Id": main.settings.PORTFOLIO_TENANT_ID,
        "X-User-Key": main.settings.RESEARCH_USER_KEY,
    }


def test_scanner_notification_uses_durable_event_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "_enqueue_notification_event", enqueue)

    queued = asyncio.run(
        main._send_notification(
            {
                "ticker": "AAPL",
                "direction": "BUY",
                "trigger_price": 201.25,
                "asset_type": "stock",
                "_tenant_id": (
                    "00000000-0000-7000-8000-000000000001"
                ),
                "_user_key": "default",
                "_source_event_id": (
                    "018f0c8a-7b9d-7cc2-9b34-000000000901"
                ),
                "_run_id": "scanner-run-1",
            }
        )
    )

    assert queued is True
    event = enqueue.await_args.args[0]
    assert event["event_id"] == (
        "018f0c8a-7b9d-7cc2-9b34-000000000901"
    )
    assert event["event_type"] == "analysis.recommendation.generated"
    assert event["payload"]["data"]["module_key"] == (
        "current-signal-analysis"
    )
    assert event["payload"]["data"]["recommendation"]["ticker"] == "AAPL"
    assert "_tenant_id" not in event["payload"]["data"]["recommendation"]
    assert event["research_only"] is True


@pytest.mark.parametrize(
    ("routing_outcome", "expected"),
    [
        ("route", True),
        ("suppressed", False),
        ("drop", False),
    ],
)
def test_scanner_notification_only_marks_routed_events_sent(
    monkeypatch: pytest.MonkeyPatch,
    routing_outcome: str,
    expected: bool,
) -> None:
    class Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict[str, str]:
            return {"routing_outcome": routing_outcome}

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(main.httpx, "AsyncClient", Client)

    assert asyncio.run(
        main._enqueue_notification_event({"event_id": "event-1"})
    ) is expected


def test_data_calls_forward_active_authenticated_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "quant-internal-token-value-0000000001"
    monkeypatch.setattr(main.settings, "INTERNAL_SERVICE_AUTH_MODE", "required")
    monkeypatch.setattr(main.settings, "QUANT_ENGINE_INTERNAL_TOKEN", token)
    authorization_token = main._request_authorization.set(
        "Bearer active-user-token"
    )
    organization_token = main._request_organization.set(
        "00000000-0000-7000-8000-00000000000a"
    )
    try:
        headers = main._data_ingestion_headers()
    finally:
        main._request_authorization.reset(authorization_token)
        main._request_organization.reset(organization_token)

    assert headers == {
        "X-Service-Identity": "quant-engine",
        "X-Internal-Service-Token": token,
        "Authorization": "Bearer active-user-token",
        "X-Organization-Id": (
            "00000000-0000-7000-8000-00000000000a"
        ),
    }


def test_portfolio_signal_forwards_authenticated_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization_id = "00000000-0000-7000-8000-00000000000a"
    token = "quant-internal-token-value-0000000001"
    captured: dict[str, object] = {}

    class Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict[str, bool]:
            return {"accepted": True}

    class Client:
        def __init__(self, *, headers):
            captured["headers"] = headers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, json, timeout):
            captured.update({
                "url": url,
                "json": json,
                "timeout": timeout,
            })
            return Response()

    monkeypatch.setattr(main.settings, "INTERNAL_SERVICE_AUTH_MODE", "required")
    monkeypatch.setattr(main.settings, "QUANT_ENGINE_INTERNAL_TOKEN", token)
    monkeypatch.setattr(main.httpx, "AsyncClient", Client)
    authorization_token = main._request_authorization.set(
        "Bearer active-user-token"
    )
    organization_token = main._request_organization.set(organization_id)
    try:
        result = asyncio.run(
            main._process_signal_via_portfolio({"ticker": "BTC"})
        )
    finally:
        main._request_authorization.reset(authorization_token)
        main._request_organization.reset(organization_token)

    assert result == {"accepted": True}
    assert captured["headers"] == {
        "X-Service-Identity": "quant-engine",
        "X-Internal-Service-Token": token,
        "Authorization": "Bearer active-user-token",
        "X-Organization-Id": organization_id,
    }


def test_authenticated_scanner_audience_is_authorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization_id = "00000000-0000-7000-8000-00000000000a"
    token = "quant-internal-token-value-0000000001"
    captured: dict[str, object] = {}

    class Response:
        status_code = 200

        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict[str, str]:
            return {
                "organization_id": organization_id,
                "user_key": "registered-user-id",
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, headers, json):
            captured.update({
                "url": url,
                "headers": headers,
                "json": json,
            })
            return Response()

    monkeypatch.setattr(main.settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(main.settings, "QUANT_ENGINE_INTERNAL_TOKEN", token)
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **_kwargs: Client())
    authorization_token = main._request_authorization.set(
        "Bearer active-user-token"
    )
    organization_token = main._request_organization.set(organization_id)
    try:
        audience = asyncio.run(main._resolve_analysis_audience())
    finally:
        main._request_authorization.reset(authorization_token)
        main._request_organization.reset(organization_token)

    assert audience == main.AnalysisAudience(
        tenant_id=organization_id,
        user_key="registered-user-id",
    )
    assert captured["headers"] == {
        "X-Service-Identity": "quant-engine",
        "X-Internal-Service-Token": token,
        "Authorization": "Bearer active-user-token",
    }
    assert captured["json"] == {
        "organization_id": organization_id,
        "permission": "watchlist.read",
    }


def test_authenticated_scanner_rejects_missing_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main.settings, "AUTH_ENABLED", True)
    organization_token = main._request_organization.set(
        "00000000-0000-7000-8000-00000000000a"
    )
    try:
        with pytest.raises(HTTPException) as error:
            asyncio.run(main._resolve_analysis_audience())
    finally:
        main._request_organization.reset(organization_token)

    assert error.value.status_code == 401


def test_single_operator_scanner_uses_portfolio_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization_id = "00000000-0000-7000-8000-00000000000a"
    monkeypatch.setattr(main.settings, "AUTH_ENABLED", False)
    monkeypatch.setattr(
        main.settings,
        "PORTFOLIO_TENANT_ID",
        organization_id,
    )
    monkeypatch.setattr(
        main.settings,
        "RESEARCH_TENANT_ID",
        "00000000-0000-7000-8000-00000000000b",
    )
    organization_token = main._request_organization.set(organization_id)
    try:
        audience = asyncio.run(main._resolve_analysis_audience())
    finally:
        main._request_organization.reset(organization_token)

    assert audience == main.AnalysisAudience(
        tenant_id=organization_id,
        user_key=main.settings.RESEARCH_USER_KEY,
    )


def test_scanner_results_are_visible_only_to_their_audience() -> None:
    alice = main.AnalysisAudience(
        tenant_id="00000000-0000-7000-8000-00000000000a",
        user_key="alice",
    )
    bob = main.AnalysisAudience(
        tenant_id="00000000-0000-7000-8000-00000000000b",
        user_key="bob",
    )
    result = {
        "_audience": alice.as_dict(),
        "signals": [{"ticker": "AAPL"}],
    }

    assert main._public_scan_result(result, alice) == {
        "signals": [{"ticker": "AAPL"}],
    }
    assert main._public_scan_result(result, bob) is None


def test_postgresql_research_url_uses_psycopg_driver() -> None:
    settings = Settings(
        _env_file=None,
        RESEARCH_STORAGE_BACKEND="postgresql",
        RESEARCH_DATABASE_URL="postgresql://user:pass@db/research",
    )

    assert settings.research_database_url == (
        "postgresql+psycopg://user:pass@db/research"
    )


def test_research_backend_and_database_url_must_match() -> None:
    with pytest.raises(ValidationError, match="requires a PostgreSQL"):
        Settings(
            _env_file=None,
            RESEARCH_STORAGE_BACKEND="postgresql",
            RESEARCH_DATABASE_URL="sqlite:////tmp/research.db",
        )

    with pytest.raises(ValidationError, match="requires a SQLite"):
        Settings(
            _env_file=None,
            RESEARCH_STORAGE_BACKEND="sqlite-transition",
            RESEARCH_DATABASE_URL=(
                "postgresql+psycopg://user:pass@db/research"
            ),
        )


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("SCANNER_WORKER_POLL_SECONDS", 0, "greater than zero"),
        ("SCANNER_LEASE_SECONDS", 2, "at least 3 seconds"),
        ("SCANNER_MAX_ATTEMPTS", 0, "at least 1"),
        ("SCANNER_RETRY_SECONDS", -1, "must not be negative"),
        (
            "SCANNER_WORKER_STALE_SECONDS",
            5,
            "must exceed the poll interval",
        ),
        ("SCANNER_LAG_ALERT_SECONDS", 0, "must be at least 1"),
        ("SCANNER_DURATION_ALERT_SECONDS", 0, "must be at least 1"),
        (
            "SCANNER_ERROR_RATE_ALERT_PCT",
            101,
            "at most 100",
        ),
        (
            "SCANNER_OBSERVABILITY_WINDOW_MINUTES",
            0,
            "must be at least 1",
        ),
        (
            "EQUITY_EXCHANGE_CALENDAR",
            "NOT_A_CALENDAR",
            "not a known exchange calendar",
        ),
    ],
)
def test_scanner_worker_settings_fail_closed(
    name: str,
    value: object,
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **{name: value})
