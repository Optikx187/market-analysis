import main
import pytest


@pytest.mark.parametrize("value", ["*", "https://market.lab.example/path"])
def test_allowed_origins_reject_wildcards_and_paths(value: str) -> None:
    with pytest.raises(ValueError, match="Invalid allowed origin"):
        _ = main.Settings(
            _env_file=None,
            ALLOWED_ORIGINS=value,
        ).allowed_origins


def test_notification_service_accepts_only_edge_and_quant() -> None:
    settings = main.Settings(
        _env_file=None,
        EDGE_INTERNAL_TOKEN="edge",
        QUANT_ENGINE_INTERNAL_TOKEN="quant",
    )

    assert settings.internal_allowed_callers == {
        "edge": "edge",
        "quant-engine": "quant",
    }


@pytest.mark.parametrize("value", [1_023, 10_485_761])
def test_request_body_limit_fails_during_settings_load(value: int) -> None:
    with pytest.raises(ValueError):
        main.Settings(
            INTERNAL_MAX_REQUEST_BODY_BYTES=value,
            _env_file=None,
        )
