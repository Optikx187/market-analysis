from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

from config import settings


RECOMMENDATION_TEMPLATE_VERSION = "recommendation.v1"
GENERIC_TEMPLATE_VERSION = "generic.v1"
DEFAULT_DISCLAIMER = (
    "Research output only; not financial advice or an order."
)
PROVIDER_MESSAGE_LIMITS = {
    "discord": 2_000,
    "telegram": 4_096,
    "slack": 4_000,
    "email": 20_000,
    "sms": 480,
}
_WHITESPACE = re.compile(r"[ \t]+")


@dataclass(frozen=True)
class RenderedNotification:
    template_version: str
    subject: str
    message: str
    truncated: bool


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sequence(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _text(value: object, *, limit: int = 600) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    normalized = unicodedata.normalize("NFKC", str(value))
    safe = "".join(
        character
        for character in normalized
        if character in {"\n", "\t"}
        or unicodedata.category(character) != "Cc"
    )
    lines = [
        _WHITESPACE.sub(" ", line).strip()
        for line in safe.splitlines()
    ]
    compact = " ".join(line for line in lines if line)
    return compact[:limit]


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in {float("inf"), float("-inf")}:
        return None
    return number


def _price(value: object) -> str:
    number = _number(value)
    if number is None:
        return ""
    precision = 6 if abs(number) < 1 else 2
    return f"${number:,.{precision}f}"


def _first_text(*values: object, limit: int = 600) -> str:
    for value in values:
        rendered = _text(value, limit=limit)
        if rendered:
            return rendered
    return ""


def _first_mapping(*values: object) -> dict[str, Any]:
    for value in values:
        rendered = _mapping(value)
        if rendered:
            return rendered
    return {}


def _absolute_links(event: dict[str, Any]) -> list[str]:
    links = []
    for item in _sequence(event.get("deep_links")):
        link = _mapping(item)
        label = _text(link.get("label"), limit=80)
        raw_url = _text(link.get("url"), limit=2_048)
        if not label or not raw_url:
            continue
        parsed = urlparse(raw_url)
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            continue
        url = (
            raw_url
            if parsed.scheme
            else urljoin(f"{settings.public_base_url}/", raw_url)
        )
        if urlparse(url).scheme not in {"http", "https"}:
            continue
        links.append(f"{label}: {url}")
    return links


def _entry_text(
    record: dict[str, Any],
    recommendation: dict[str, Any],
    action: str,
) -> str:
    if action not in {"BUY", "SELL"}:
        return ""
    trade_plan = _mapping(recommendation.get("trade_plan"))
    zone = _first_mapping(
        record.get("entry_zone"),
        recommendation.get("entry_zone"),
        trade_plan.get("entry_zone"),
    )
    low = _price(zone.get("low"))
    high = _price(zone.get("high"))
    if low and high:
        return low if low == high else f"{low}–{high}"
    trigger = _first_text(
        _price(recommendation.get("trigger_price")),
        _price(_mapping(recommendation.get("signal")).get("trigger_price")),
    )
    return trigger


def _targets_text(
    record: dict[str, Any],
    recommendation: dict[str, Any],
) -> str:
    prices = []
    for target in _sequence(record.get("targets")):
        rendered = _price(_mapping(target).get("price"))
        if rendered:
            prices.append(rendered)
    trade_plan = _mapping(recommendation.get("trade_plan"))
    for target in _sequence(trade_plan.get("targets")):
        rendered = _price(
            _mapping(target).get("price")
            if isinstance(target, dict)
            else target
        )
        if rendered:
            prices.append(rendered)
    fallback = _price(
        recommendation.get("target_price")
        or _mapping(recommendation.get("signal")).get("target_price")
    )
    if not prices and fallback:
        prices.append(fallback)
    return ", ".join(dict.fromkeys(prices))


def _maximum_loss_text(
    record: dict[str, Any],
    recommendation: dict[str, Any],
) -> str:
    portfolio = _mapping(record.get("portfolio_impact"))
    trade_plan = _mapping(recommendation.get("trade_plan"))
    direct = (
        portfolio.get("maximum_planned_loss_usd")
        or portfolio.get("max_loss_usd")
        or trade_plan.get("maximum_planned_loss_usd")
        or recommendation.get("maximum_planned_loss_usd")
    )
    rendered = _price(direct)
    if rendered:
        return rendered
    zone = _first_mapping(
        record.get("entry_zone"),
        recommendation.get("entry_zone"),
        trade_plan.get("entry_zone"),
    )
    low = _number(zone.get("low"))
    high = _number(zone.get("high"))
    stop_value = _number(
        record.get("stop_loss")
        or recommendation.get("stop_loss")
        or _mapping(recommendation.get("signal")).get("stop_loss")
    )
    size = _number(
        portfolio.get("recommended_size_usd")
        or trade_plan.get("position_size_usd")
        or recommendation.get("optimal_size_usd")
    )
    if low is None or high is None or stop_value is None or size is None:
        return ""
    average_entry = (low + high) / 2
    if average_entry <= 0:
        return ""
    return _price(abs(average_entry - stop_value) * size / average_entry)


def _compact_mapping(value: object) -> str:
    mapping = _mapping(value)
    preferred = (
        "classification",
        "name",
        "status",
        "trend",
        "agreement",
        "score",
    )
    parts = []
    for key in preferred:
        rendered = _text(mapping.get(key), limit=80)
        if rendered:
            parts.append(f"{key.replace('_', ' ')} {rendered}")
    if parts:
        return ", ".join(parts[:3])
    for key, raw_value in mapping.items():
        rendered = _text(raw_value, limit=80)
        if rendered:
            parts.append(f"{_text(key, limit=40)} {rendered}")
        if len(parts) == 3:
            break
    return ", ".join(parts)


def _evidence_text(
    record: dict[str, Any],
    data: dict[str, Any],
) -> str:
    calibrated = _mapping(record.get("calibrated_evidence"))
    calibrated_status = _first_text(
        calibrated.get("claim"),
        calibrated.get("status"),
        limit=240,
    )
    summaries = []
    for item in _sequence(data.get("evidence")):
        evidence = _mapping(item)
        summary = _first_text(
            evidence.get("summary"),
            evidence.get("metric"),
            evidence.get("evidence_type"),
            limit=180,
        )
        if summary:
            summaries.append(summary)
        if len(summaries) == 2:
            break
    return "; ".join(
        part for part in [calibrated_status, *summaries] if part
    )


def _lineage_data_time(lineage: dict[str, Any]) -> str:
    direct = _first_text(
        lineage.get("data_as_of"),
        lineage.get("source_time"),
        limit=80,
    )
    if direct:
        return direct
    latest: tuple[datetime, str] | None = None
    for item in _sequence(lineage.get("frames")):
        raw_value = _text(
            _mapping(item).get("last_observed_at"),
            limit=80,
        )
        if not raw_value:
            continue
        try:
            parsed = datetime.fromisoformat(
                raw_value.replace("Z", "+00:00")
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if latest is None or parsed > latest[0]:
            latest = (parsed, raw_value)
    return latest[1] if latest is not None else ""


def _fit_message(
    lines: list[str],
    disclaimer: str,
    limit: int,
    *,
    use_default_disclaimer: bool = True,
) -> tuple[str, bool]:
    footer = _text(disclaimer, limit=500)
    if not footer and use_default_disclaimer:
        footer = DEFAULT_DISCLAIMER
    if not footer:
        complete = "\n".join(lines)
        if len(complete) <= limit:
            return complete, False
        return complete[: max(1, limit - 1)] + "…", True
    complete = "\n".join([*lines, footer])
    if len(complete) <= limit:
        return complete, False
    available = max(0, limit - len(footer) - 1)
    kept: list[str] = []
    for line in lines:
        candidate = "\n".join([*kept, line])
        if len(candidate) <= available:
            kept.append(line)
    if not kept and available:
        kept.append(lines[0][: max(1, available - 1)] + "…")
    message = "\n".join([*kept, footer])
    return message[:limit], True


def _render_recommendation(
    provider: str,
    event: dict[str, Any],
) -> RenderedNotification:
    payload = _mapping(event.get("payload"))
    data = _mapping(payload.get("data"))
    recommendation = _mapping(data.get("recommendation"))
    record = _first_mapping(
        data.get("rendering_context"),
        recommendation.get("record"),
        recommendation.get("recommendation_record"),
    )
    signal = _first_mapping(
        recommendation.get("signal"),
        recommendation,
    )
    summary = _mapping(event.get("summary"))
    ticker = _first_text(
        data.get("ticker"),
        _mapping(event.get("subject")).get("symbol"),
        limit=30,
    ) or "Market"
    action = _first_text(
        record.get("action"),
        recommendation.get("action"),
        signal.get("direction"),
        signal.get("status"),
        limit=20,
    ).upper() or "HOLD"
    horizon = _first_text(
        data.get("horizon"),
        record.get("horizon"),
        limit=80,
    )
    reason = _first_text(
        record.get("rationale"),
        recommendation.get("reason"),
        signal.get("reason"),
        summary.get("body"),
        limit=600,
    )
    trade_plan = _mapping(recommendation.get("trade_plan"))
    entry = _entry_text(record, recommendation, action)
    stop = _price(
        trade_plan.get("stop_loss")
        or record.get("stop_loss")
        or recommendation.get("stop_loss")
        or signal.get("stop_loss")
    )
    targets = _targets_text(record, recommendation)
    maximum_loss = _maximum_loss_text(
        record,
        recommendation,
    )
    expires_at = _first_text(
        record.get("expires_at"),
        recommendation.get("expires_at"),
        limit=80,
    )
    lineage = _mapping(data.get("lineage"))
    data_time = _first_text(
        _lineage_data_time(lineage),
        event.get("occurred_at"),
        limit=80,
    )
    source = _first_text(
        lineage.get("source"),
        lineage.get("source_service"),
        lineage.get("provider"),
        lineage.get("data_source"),
        limit=100,
    )
    regime = _compact_mapping(
        record.get("regime")
        or recommendation.get("market_regime")
        or signal.get("market_regime")
    )
    timeframes = _compact_mapping(
        recommendation.get("timeframe_agreement")
        or signal.get("timeframe_agreement")
    )
    evidence = _evidence_text(record, data)
    invalidation = _first_text(
        record.get("invalidation"),
        recommendation.get("invalidation"),
        recommendation.get("invalidation_reason"),
        trade_plan.get("invalidation_reason"),
        limit=500,
    )
    assumptions = _mapping(record.get("assumptions"))
    liquidity = _text(assumptions.get("liquidity_note"), limit=240)
    links = _absolute_links(event)
    heading = f"{ticker} · {action}"
    if horizon:
        heading += f" · {horizon}"
    subject = f"[Market Analysis] {heading}"[:300]
    if provider == "sms":
        lines = [heading]
        if entry:
            lines.append(f"Entry {entry}")
        if stop:
            lines.append(f"Stop {stop}")
        if targets:
            lines.append(f"Targets {targets}")
        if maximum_loss:
            lines.append(f"Max loss {maximum_loss}")
        if expires_at:
            lines.append(f"Expires {expires_at}")
        if invalidation:
            lines.append(f"Invalidation: {invalidation}")
        if reason:
            lines.append(f"Why: {reason}")
        lines.extend(links[:1])
    else:
        lines = [heading]
        if reason:
            lines.append(f"Why: {reason}")
        plan = " · ".join(
            part
            for part in (
                f"Entry {entry}" if entry else "",
                f"Stop {stop}" if stop else "",
                f"Targets {targets}" if targets else "",
                f"Max planned loss {maximum_loss}" if maximum_loss else "",
            )
            if part
        )
        if plan:
            lines.append(f"Plan: {plan}")
        if expires_at:
            lines.append(f"Valid until: {expires_at}")
        if data_time or source:
            lines.append(
                "Data: "
                + " · ".join(part for part in (data_time, source) if part)
            )
        if regime or timeframes:
            lines.append(
                "Context: "
                + " · ".join(
                    part
                    for part in (
                        f"Regime {regime}" if regime else "",
                        f"Timeframes {timeframes}" if timeframes else "",
                    )
                    if part
                )
            )
        if evidence:
            lines.append(f"Evidence: {evidence}")
        risks = "; ".join(
            part
            for part in (
                invalidation,
                liquidity,
            )
            if part
        )
        if risks:
            lines.append(f"Risks / invalidation: {risks}")
        lines.extend(links)
    message, truncated = _fit_message(
        lines,
        _text(summary.get("disclaimer"), limit=500),
        PROVIDER_MESSAGE_LIMITS[provider],
    )
    return RenderedNotification(
        template_version=RECOMMENDATION_TEMPLATE_VERSION,
        subject=subject,
        message=message,
        truncated=truncated,
    )


def _render_generic(
    provider: str,
    event: dict[str, Any],
    *,
    fallback_subject: str | None,
    fallback_message: str | None,
) -> RenderedNotification:
    summary = _mapping(event.get("summary"))
    subject = _first_text(
        fallback_subject,
        summary.get("title"),
        event.get("event_type"),
        limit=300,
    ) or "Market Analysis notification"
    body = _first_text(
        fallback_message,
        summary.get("body"),
        subject,
        limit=10_000,
    )
    lines = [body, *_absolute_links(event)]
    message, truncated = _fit_message(
        lines,
        _text(summary.get("disclaimer"), limit=500),
        PROVIDER_MESSAGE_LIMITS[provider],
        use_default_disclaimer=False,
    )
    return RenderedNotification(
        template_version=GENERIC_TEMPLATE_VERSION,
        subject=subject,
        message=message,
        truncated=truncated,
    )


def render_notification(
    *,
    provider: str,
    event: dict[str, Any],
    fallback_subject: str | None = None,
    fallback_message: str | None = None,
) -> RenderedNotification:
    normalized_provider = provider.strip().lower()
    if normalized_provider not in PROVIDER_MESSAGE_LIMITS:
        raise ValueError(f"Unsupported notification provider: {provider}")
    payload = _mapping(event.get("payload"))
    if (
        event.get("event_type") == "analysis.recommendation.generated"
        and payload.get("kind") == "recommendation"
        and payload.get("schema_version") == "1.0.0"
    ):
        return _render_recommendation(normalized_provider, event)
    return _render_generic(
        normalized_provider,
        event,
        fallback_subject=fallback_subject,
        fallback_message=fallback_message,
    )
