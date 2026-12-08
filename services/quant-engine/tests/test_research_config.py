import pytest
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
        "X-Organization-Id": main.settings.RESEARCH_TENANT_ID,
        "X-User-Key": main.settings.RESEARCH_USER_KEY,
    }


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
