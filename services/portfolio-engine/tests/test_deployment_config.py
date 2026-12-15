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


def test_portfolio_service_accepts_declared_internal_callers() -> None:
    settings = Settings(
        _env_file=None,
        EDGE_INTERNAL_TOKEN="edge",
        DATA_INGESTION_INTERNAL_TOKEN="data",
        QUANT_ENGINE_INTERNAL_TOKEN="quant",
        NOTIFICATION_GATEWAY_INTERNAL_TOKEN="notification",
    )

    assert settings.internal_allowed_callers == {
        "edge": "edge",
        "data-ingestion": "data",
        "quant-engine": "quant",
        "notification-gateway": "notification",
    }


@pytest.mark.parametrize("value", [1_023, 10_485_761])
def test_request_body_limit_fails_during_settings_load(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(
            INTERNAL_MAX_REQUEST_BODY_BYTES=value,
            _env_file=None,
        )


def test_portfolio_internal_calls_use_portfolio_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "portfolio-internal-token-value-0000001"
    monkeypatch.setattr(main.settings, "INTERNAL_SERVICE_AUTH_MODE", "required")
    monkeypatch.setattr(main.settings, "PORTFOLIO_ENGINE_INTERNAL_TOKEN", token)

    assert main._internal_headers() == {
        "X-Service-Identity": "portfolio-engine",
        "X-Internal-Service-Token": token,
        "X-Organization-Id": main.settings.PORTFOLIO_TENANT_ID,
        "X-User-Key": "default",
    }


def test_portfolio_data_calls_forward_active_authenticated_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "portfolio-internal-token-value-0000001"
    monkeypatch.setattr(main.settings, "INTERNAL_SERVICE_AUTH_MODE", "required")
    monkeypatch.setattr(
        main.settings,
        "PORTFOLIO_ENGINE_INTERNAL_TOKEN",
        token,
    )
    authorization_token = main._request_authorization.set(
        "Bearer active-user-token"
    )
    organization_token = main._request_organization.set(
        "00000000-0000-7000-8000-00000000000a"
    )
    try:
        headers = main._internal_headers()
    finally:
        main._request_authorization.reset(authorization_token)
        main._request_organization.reset(organization_token)

    assert headers == {
        "X-Service-Identity": "portfolio-engine",
        "X-Internal-Service-Token": token,
        "Authorization": "Bearer active-user-token",
        "X-Organization-Id": (
            "00000000-0000-7000-8000-00000000000a"
        ),
    }


def test_sandbox_hard_disables_live_trading() -> None:
    with pytest.raises(ValidationError, match="cannot enable live trading"):
        Settings(
            DEPLOYMENT_PROFILE="sandbox",
            LIVE_TRADING_ENABLED=True,
            LIVE_BROKER_BASE_URL="https://broker.invalid",
            _env_file=None,
        )


def test_sandbox_rejects_external_broker_endpoints() -> None:
    with pytest.raises(ValidationError, match="broker endpoint"):
        Settings(
            DEPLOYMENT_PROFILE="sandbox",
            LIVE_TRADING_ENABLED=False,
            LIVE_BROKER_BASE_URL="https://paper-api.alpaca.markets",
            _env_file=None,
        )


def test_sandbox_accepts_reserved_broker_boundary() -> None:
    configured = Settings(
        DEPLOYMENT_PROFILE="sandbox",
        LIVE_TRADING_ENABLED=False,
        LIVE_BROKER_BASE_URL="https://broker.invalid",
        _env_file=None,
    )

    assert configured.LIVE_TRADING_ENABLED is False
