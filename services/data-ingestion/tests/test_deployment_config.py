import pytest
from app import main
from app.config import Settings
from fastapi.testclient import TestClient
from pydantic import ValidationError

SANDBOX_ENDPOINTS = {
    "BINANCE_REST_URL": "https://binance.invalid/api/v3",
    "YAHOO_CHART_URL": "https://yahoo.invalid/chart",
    "ALPACA_DATA_URL": "https://alpaca-data.invalid/v2",
    "ALPACA_TRADING_URL": "https://alpaca-paper.invalid",
}


def test_sandbox_requires_fake_market_data() -> None:
    with pytest.raises(ValidationError, match="MARKET_DATA_MODE=fake"):
        Settings(
            DEPLOYMENT_PROFILE="sandbox",
            MARKET_DATA_MODE="live",
            **SANDBOX_ENDPOINTS,
            _env_file=None,
        )


def test_sandbox_rejects_external_market_endpoints() -> None:
    with pytest.raises(ValidationError, match="reserved .invalid hosts"):
        Settings(
            DEPLOYMENT_PROFILE="sandbox",
            MARKET_DATA_MODE="fake",
            **{**SANDBOX_ENDPOINTS, "BINANCE_REST_URL": "https://api.binance.com/api/v3"},
            _env_file=None,
        )


def test_allowed_origins_are_explicit() -> None:
    configured = Settings(
        ALLOWED_ORIGINS="https://market.lab.example,https://admin.lab.example/",
        _env_file=None,
    )

    assert configured.allowed_origins == [
        "https://market.lab.example",
        "https://admin.lab.example",
    ]


@pytest.mark.parametrize(
    "value",
    ["*", "https://market.lab.example/path", "file://market.lab.example"],
)
def test_allowed_origins_reject_wildcards_paths_and_unsafe_schemes(
    value: str,
) -> None:
    with pytest.raises(ValueError, match="Invalid allowed origin"):
        _ = Settings(
            ALLOWED_ORIGINS=value,
            _env_file=None,
        ).allowed_origins


def test_data_service_accepts_only_declared_callers() -> None:
    configured = Settings(
        EDGE_INTERNAL_TOKEN="edge",
        QUANT_ENGINE_INTERNAL_TOKEN="quant",
        PORTFOLIO_ENGINE_INTERNAL_TOKEN="portfolio",
        _env_file=None,
    )

    assert configured.internal_allowed_callers == {
        "edge": "edge",
        "quant-engine": "quant",
        "portfolio-engine": "portfolio",
    }


@pytest.mark.parametrize("value", [1_023, 10_485_761])
def test_request_body_limit_fails_during_settings_load(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(
            INTERNAL_MAX_REQUEST_BODY_BYTES=value,
            _env_file=None,
        )


def test_cors_preflight_allows_only_configured_origin() -> None:
    client = TestClient(main.app)
    preflight = {
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization,content-type",
    }

    allowed = client.options(
        "/api/assets",
        headers={**preflight, "Origin": "http://localhost:3000"},
    )
    denied = client.options(
        "/api/assets",
        headers={**preflight, "Origin": "https://evil.example"},
    )

    assert allowed.status_code == 200
    assert (
        allowed.headers["access-control-allow-origin"]
        == "http://localhost:3000"
    )
    assert denied.status_code == 400
    assert "access-control-allow-origin" not in denied.headers


def test_postgresql_backend_requires_postgresql_url() -> None:
    with pytest.raises(
        ValidationError,
        match="requires a PostgreSQL DATABASE_URL",
    ):
        Settings(
            MARKET_DATA_STORAGE_BACKEND="postgresql",
            DATABASE_URL="sqlite+aiosqlite:///market.db",
            _env_file=None,
        )


def test_sqlite_transition_backend_is_explicit() -> None:
    with pytest.raises(
        ValidationError,
        match="requires an async SQLite DATABASE_URL",
    ):
        Settings(
            MARKET_DATA_STORAGE_BACKEND="sqlite-transition",
            DATABASE_URL="postgresql+asyncpg://database/market",
            _env_file=None,
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("MARKET_DATA_OVERLAP_BARS", 0, "must be at least 1"),
        ("MARKET_DATA_MAX_BACKFILL_BARS", 200, "must be at least 201"),
    ),
)
def test_incremental_refresh_bounds_fail_closed(
    field: str,
    value: int,
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(**{field: value}, _env_file=None)
