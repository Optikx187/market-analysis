import copy
import json
from pathlib import Path

import pytest
from notification_templates import (
    PROVIDER_MESSAGE_LIMITS,
    RenderedNotification,
    render_notification,
)


FIXTURE_PATH = (
    Path(__file__).parent
    / "fixtures"
    / "recommendation-template-v1.json"
)


def _fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "provider",
    ["discord", "telegram", "slack", "email", "sms"],
)
def test_recommendation_provider_snapshots(
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _fixture()
    monkeypatch.setattr(
        "notification_templates.settings.PUBLIC_BASE_URL",
        "https://market.example",
    )

    rendered = render_notification(
        provider=provider,
        event=fixture["event"],
    )
    snapshot_name = fixture["expected"]["provider_snapshots"][provider]

    assert {
        "template_version": rendered.template_version,
        "subject": rendered.subject,
        "message": rendered.message,
        "truncated": rendered.truncated,
    } == fixture["expected"][snapshot_name]
    assert len(rendered.message) <= PROVIDER_MESSAGE_LIMITS[provider]


@pytest.mark.parametrize(
    "provider",
    ["discord", "telegram", "slack", "email", "sms"],
)
def test_templates_enforce_provider_limits_and_keep_disclaimer(
    provider: str,
) -> None:
    event = copy.deepcopy(_fixture()["event"])
    event["payload"]["data"]["rendering_context"]["rationale"] = (
        "Long rationale " * 2_000
    )
    event["payload"]["data"]["rendering_context"]["invalidation"] = (
        "Long invalidation " * 2_000
    )
    event["deep_links"] = [
        {
            "label": f"Analysis {index}",
            "url": f"https://market.example/analysis/{index}/"
            + ("x" * 1_900),
        }
        for index in range(50)
    ]

    rendered = render_notification(provider=provider, event=event)

    assert rendered.truncated is True
    assert len(rendered.message) <= PROVIDER_MESSAGE_LIMITS[provider]
    assert rendered.message.endswith(
        "Research output only; not financial advice or an order."
    )


def test_template_allowlist_excludes_internal_and_sensitive_fields() -> None:
    event = _fixture()["event"]
    event["deep_links"].append(
        {
            "label": "Unsafe",
            "url": "javascript:alert('no')",
        }
    )
    rendered = render_notification(
        provider="email",
        event=event,
    )

    assert "must-not-render" not in rendered.message
    assert "api_key" not in rendered.message
    assert "trace_id" not in rendered.message
    assert "tenant_id" not in rendered.message
    assert "javascript:" not in rendered.message


def test_template_normalizes_control_characters() -> None:
    event = copy.deepcopy(_fixture()["event"])
    event["payload"]["data"]["rendering_context"]["rationale"] = (
        "Review\u0000 this\u0007\tsetup.\nDo\u007f not\u0085 rush."
    )

    rendered = render_notification(provider="discord", event=event)

    assert "\u0000" not in rendered.message
    assert "\u0007" not in rendered.message
    assert "\u007f" not in rendered.message
    assert "\u0085" not in rendered.message
    assert "Why: Review this setup. Do not rush." in rendered.message


def test_scanner_template_prefers_operator_edited_stop() -> None:
    event = copy.deepcopy(_fixture()["event"])
    del event["payload"]["data"]["rendering_context"]
    recommendation = event["payload"]["data"]["recommendation"]
    recommendation["trade_plan"] = {
        "entry_zone": {"low": 198, "high": 202},
        "stop_loss": 195,
        "targets": [{"price": 225}],
        "maximum_planned_loss_usd": 125,
    }

    rendered = render_notification(provider="discord", event=event)

    assert "Stop $195.00" in rendered.message
    assert "Stop $190.00" not in rendered.message
    assert "Max planned loss $125.00" in rendered.message
    assert "Valid until:" not in rendered.message


def test_template_uses_latest_observed_data_time() -> None:
    event = copy.deepcopy(_fixture()["event"])
    event["payload"]["data"]["lineage"] = {
        "source_service": "data-ingestion",
        "frames": [
            {
                "interval": "1d",
                "last_observed_at": "2026-01-14T21:00:00+00:00",
            },
            {
                "interval": "1h",
                "last_observed_at": "2026-01-15T15:00:00+00:00",
            },
        ],
    }

    rendered = render_notification(provider="email", event=event)

    assert (
        "Data: 2026-01-15T15:00:00+00:00 · data-ingestion"
        in rendered.message
    )
    assert "Data: 2026-01-15T16:00:00Z" not in rendered.message


def test_watch_template_does_not_restore_rejected_trigger_entry() -> None:
    event = copy.deepcopy(_fixture()["event"])
    context = event["payload"]["data"]["rendering_context"]
    context["action"] = "WATCH"
    context["entry_zone"] = None
    recommendation = event["payload"]["data"]["recommendation"]
    recommendation["signal"]["direction"] = "BUY"
    recommendation["signal"]["trigger_price"] = 200

    rendered = render_notification(provider="discord", event=event)

    assert "AAPL · WATCH · swing" in rendered.message
    assert "Entry " not in rendered.message


def test_template_includes_expiration_deadline() -> None:
    rendered = render_notification(
        provider="discord",
        event=_fixture()["event"],
    )

    assert "Valid until: 2026-01-16T16:00:00Z" in rendered.message


def test_stored_v1_event_without_rich_record_remains_renderable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = (
        Path(__file__).parents[2]
        / "schemas"
        / "events"
        / "v1"
        / "fixtures"
        / "recommendation.json"
    )
    event = json.loads(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        "notification_templates.settings.PUBLIC_BASE_URL",
        "https://market.example",
    )

    rendered = render_notification(provider="telegram", event=event)

    assert isinstance(rendered, RenderedNotification)
    assert rendered.template_version == "recommendation.v1"
    assert "AAPL · HOLD · short-term" in rendered.message
    assert "Open analysis: https://market.example/analysis/runs/" in (
        rendered.message
    )


def test_unknown_event_uses_safe_generic_template() -> None:
    rendered = render_notification(
        provider="slack",
        event={
            "event_type": "system.operation.completed",
            "summary": {
                "title": "Import complete",
                "body": "The import completed successfully.",
                "disclaimer": "",
            },
            "deep_links": [],
        },
        fallback_subject="Import complete",
        fallback_message="The import completed successfully.",
    )

    assert rendered.template_version == "generic.v1"
    assert rendered.subject == "Import complete"
    assert rendered.message == "The import completed successfully."
