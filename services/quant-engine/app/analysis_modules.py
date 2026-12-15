"""Versioned, notification-independent analysis module contracts."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol

import exchange_calendars
import pandas as pd
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.regimes import (
    classify_regime,
    regime_controls,
    timeframe_confluence,
)
from app.signals import evaluate_signals

MODULE_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9-]{2,63}$")
MODULE_VERSION_PATTERN = re.compile(
    r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9.-]+)?$"
)


class DataRequirement(BaseModel):
    interval: str
    minimum_candles: int = Field(ge=1)
    max_age_seconds: int = Field(ge=1)

    model_config = ConfigDict(frozen=True)


class AnalysisModuleDefinition(BaseModel):
    module_key: str
    module_version: str
    display_name: str
    description: str
    enabled_by_default: bool = True
    supported_asset_types: list[str]
    supported_horizons: list[str]
    requirements: list[DataRequirement]
    input_schema: dict[str, object]
    output_schema: dict[str, object]
    result_ttl_seconds: int = Field(ge=60)
    normalized_event_type: str

    model_config = ConfigDict(frozen=True)

    @classmethod
    def validate_module_key(cls, value: str) -> str:
        if not MODULE_KEY_PATTERN.fullmatch(value):
            raise ValueError("module_key must be lowercase kebab-case")
        return value

    def model_post_init(self, __context: object, /) -> None:
        self.validate_module_key(self.module_key)
        if not MODULE_VERSION_PATTERN.fullmatch(self.module_version):
            raise ValueError("module_version must be semantic version text")
        if not self.supported_asset_types:
            raise ValueError("supported_asset_types must not be empty")
        if not self.supported_horizons:
            raise ValueError("supported_horizons must not be empty")


class AnalysisRunRequest(BaseModel):
    ticker: str = Field(min_length=1, max_length=30)
    asset_type: str
    horizon: str
    available_capital: float = Field(default=10_000.0, gt=0)
    timeframes: list[str] = Field(
        default_factory=lambda: ["1d", "4h", "1h"]
    )


class AnalysisScheduleConfig(BaseModel):
    enabled: bool = False
    cadence_minutes: int = Field(default=60, ge=5, le=10_080)


class AnalysisWatchlistScope(BaseModel):
    mode: Literal["all", "tickers"] = "all"
    tickers: list[str] = Field(default_factory=list, max_length=250)

    @field_validator("tickers")
    @classmethod
    def normalize_tickers(cls, values: list[str]) -> list[str]:
        normalized = list(
            dict.fromkeys(value.strip().upper() for value in values)
        )
        if any(not value or len(value) > 30 for value in normalized):
            raise ValueError("watchlist tickers must be 1-30 characters")
        return normalized

    @model_validator(mode="after")
    def validate_scope(self) -> "AnalysisWatchlistScope":
        if self.mode == "all" and self.tickers:
            raise ValueError("all-watchlist scope cannot include tickers")
        if self.mode == "tickers" and not self.tickers:
            raise ValueError("ticker scope requires at least one ticker")
        return self


class AnalysisSubscriptionConfig(BaseModel):
    schedule: AnalysisScheduleConfig = Field(
        default_factory=AnalysisScheduleConfig
    )
    watchlist: AnalysisWatchlistScope = Field(
        default_factory=AnalysisWatchlistScope
    )
    asset_types: list[str] = Field(default_factory=list)
    horizons: list[str] = Field(default_factory=list)
    thresholds: dict[str, float] = Field(default_factory=dict)

    @field_validator("asset_types", "horizons")
    @classmethod
    def unique_values(cls, values: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(value.strip() for value in values))
        if any(not value for value in normalized):
            raise ValueError("subscription values must not be blank")
        return normalized

    @field_validator("thresholds")
    @classmethod
    def validate_thresholds(
        cls,
        values: dict[str, float],
    ) -> dict[str, float]:
        for name, value in values.items():
            if not re.fullmatch(r"^[a-z][a-z0-9_]{1,63}$", name):
                raise ValueError(
                    "threshold names must be lowercase snake_case"
                )
            if not math.isfinite(value):
                raise ValueError("threshold values must be finite")
        return values

    def validate_for(
        self,
        definition: "AnalysisModuleDefinition",
    ) -> None:
        unsupported_assets = set(self.asset_types).difference(
            definition.supported_asset_types
        )
        if unsupported_assets:
            raise ValueError(
                "Unsupported subscription asset types: "
                + ", ".join(sorted(unsupported_assets))
            )
        unsupported_horizons = set(self.horizons).difference(
            definition.supported_horizons
        )
        if unsupported_horizons:
            raise ValueError(
                "Unsupported subscription horizons: "
                + ", ".join(sorted(unsupported_horizons))
            )


class AnalysisEvidence(BaseModel):
    evidence_type: str
    summary: str
    payload: dict[str, object] = Field(default_factory=dict)


class RecommendationAudience(BaseModel):
    tenant_id: str
    user_key: str

    model_config = ConfigDict(frozen=True)


class RecommendationAssumptions(BaseModel):
    market_calendar: str
    holding_period: str
    estimated_round_trip_cost_bps: float = Field(ge=0)
    minimum_median_dollar_volume: float = Field(ge=0)
    liquidity_note: str

    model_config = ConfigDict(frozen=True)


class RecommendationTarget(BaseModel):
    price: float = Field(gt=0)
    label: str

    model_config = ConfigDict(frozen=True)


class RecommendationDraft(BaseModel):
    schema_version: str = "1.0.0"
    strategy_version: str
    action: Literal["BUY", "SELL", "HOLD", "WATCH"]
    generated_at: datetime
    expires_at: datetime
    entry_zone: dict[str, float] | None
    stop_loss: float | None
    targets: list[RecommendationTarget]
    time_stop: str
    invalidation: str
    calibrated_evidence: dict[str, object]
    regime: dict[str, object]
    portfolio_impact: dict[str, object]
    rationale: str
    delivery_state: Literal["not-routed"] = "not-routed"
    assumptions: RecommendationAssumptions

    model_config = ConfigDict(frozen=True)


class RecommendationRecord(RecommendationDraft):
    recommendation_id: str
    run_id: str
    audience: RecommendationAudience
    module_key: str
    module_version: str
    ticker: str
    asset_type: str
    horizon: str
    evidence: list[AnalysisEvidence]
    lineage: dict[str, object]


class NormalizedAnalysisEvent(BaseModel):
    event_type: str
    schema_version: str = "1.0.0"
    module_key: str
    module_version: str
    ticker: str
    asset_type: str
    horizon: str
    generated_at: datetime
    expires_at: datetime
    recommendation: dict[str, object]
    research_only: bool = True


class AnalysisModuleResult(BaseModel):
    output: dict[str, object]
    evidence: list[AnalysisEvidence]
    lineage: dict[str, object]
    normalized_event: NormalizedAnalysisEvent
    recommendation: RecommendationDraft | None = None


class CurrentSignalPayload(BaseModel):
    ticker: str
    direction: str | None
    status: str
    trigger_price: float
    stop_loss: float
    target_price: float
    reason: str
    risk_reward: float
    atr_value: float
    rsi_value: float
    asset_type: str
    suppressed: bool
    kelly_pct: float
    optimal_size_usd: float
    volatility_scalar: float
    market_regime: dict[str, object]
    timeframe_agreement: dict[str, object]
    regime_controls: dict[str, object]


class CurrentSignalOutput(BaseModel):
    signal: CurrentSignalPayload | None


@dataclass(frozen=True)
class AnalysisContext:
    request: AnalysisRunRequest
    frames: dict[str, pd.DataFrame]
    quality: dict[str, object]
    generated_at: datetime


class AnalysisModule(Protocol):
    definition: AnalysisModuleDefinition

    def run(self, context: AnalysisContext) -> AnalysisModuleResult:
        ...


class AnalysisModuleRegistry:
    def __init__(self) -> None:
        self._modules: dict[tuple[str, str], AnalysisModule] = {}
        self._current_versions: dict[str, str] = {}

    def register(self, module: AnalysisModule) -> None:
        definition = module.definition
        key = (definition.module_key, definition.module_version)
        if key in self._modules:
            raise ValueError(
                f"Analysis module {definition.module_key}@"
                f"{definition.module_version} is already registered"
            )
        self._modules[key] = module
        current = self._current_versions.get(definition.module_key)
        if current is None or _version_tuple(
            definition.module_version
        ) > _version_tuple(current):
            self._current_versions[definition.module_key] = (
                definition.module_version
            )

    def get(
        self,
        module_key: str,
        module_version: str | None = None,
    ) -> AnalysisModule:
        version = module_version or self._current_versions.get(module_key)
        if version is None:
            raise KeyError(module_key)
        try:
            return self._modules[(module_key, version)]
        except KeyError as error:
            raise KeyError(f"{module_key}@{version}") from error

    def definitions(self) -> list[AnalysisModuleDefinition]:
        return sorted(
            (module.definition for module in self._modules.values()),
            key=lambda definition: (
                definition.module_key,
                _version_tuple(definition.module_version),
            ),
        )


class CurrentSignalAnalysisModule:
    definition = AnalysisModuleDefinition(
        module_key="current-signal-analysis",
        module_version="1.0.0",
        display_name="Current Signal Analysis",
        description=(
            "Existing EMA/RSI/ATR signal and regime controls, wrapped "
            "without changing financial math."
        ),
        supported_asset_types=["stock", "crypto"],
        supported_horizons=["short-term"],
        requirements=[
            DataRequirement(
                interval="1d",
                minimum_candles=201,
                max_age_seconds=432_000,
            )
        ],
        input_schema=AnalysisRunRequest.model_json_schema(),
        output_schema=CurrentSignalOutput.model_json_schema(),
        result_ttl_seconds=86_400,
        normalized_event_type="analysis.signal.v1",
    )

    def run(self, context: AnalysisContext) -> AnalysisModuleResult:
        daily = context.frames.get("1d", pd.DataFrame())
        if len(daily) < 201:
            raise ValueError("current signal analysis requires 201 daily candles")
        result = evaluate_signals(
            daily,
            context.request.available_capital,
        )
        signal: CurrentSignalPayload | None = None
        evidence = [
            AnalysisEvidence(
                evidence_type="data-quality",
                summary="Required market data passed quality gates",
                payload=context.quality,
            )
        ]
        if result is not None:
            snapshot = classify_regime(
                daily,
                context.request.asset_type,
            )
            confluence = timeframe_confluence(
                context.frames,
                str(result.direction) if result.direction else "NONE",
                context.request.asset_type,
            )
            controls = regime_controls(
                snapshot,
                str(result.direction) if result.direction else "NONE",
                confluence,
            )
            regime = snapshot.to_dict()
            reason = (
                f"{result.reason}. Regime: {regime['label']}. "
                f"Timeframe agreement: {float(confluence['score']):.1f}%"
            )
            signal = CurrentSignalPayload(
                ticker=context.request.ticker,
                direction=result.direction,
                status=result.status,
                trigger_price=result.trigger_price,
                stop_loss=result.stop_loss,
                target_price=result.target_price,
                reason=reason,
                risk_reward=result.risk_reward,
                atr_value=result.atr_value,
                rsi_value=result.rsi_value,
                asset_type=context.request.asset_type,
                suppressed=(
                    result.suppressed or not bool(controls["allowed"])
                ),
                kelly_pct=result.kelly_pct,
                optimal_size_usd=(
                    result.optimal_size_usd
                    * float(controls["size_multiplier"])
                ),
                volatility_scalar=result.volatility_scalar,
                market_regime=regime,
                timeframe_agreement=confluence,
                regime_controls=controls,
            )
            evidence.append(
                AnalysisEvidence(
                    evidence_type="regime",
                    summary=str(regime["label"]),
                    payload={
                        "regime": regime,
                        "timeframe_agreement": confluence,
                        "controls": controls,
                    },
                )
            )
        expires_at = context.generated_at + timedelta(
            seconds=self.definition.result_ttl_seconds
        )
        output = CurrentSignalOutput(signal=signal).model_dump(mode="json")
        return AnalysisModuleResult(
            output=output,
            evidence=evidence,
            lineage={
                "source_service": "data-ingestion",
                "frames": [
                    _frame_lineage(interval, frame)
                    for interval, frame in sorted(context.frames.items())
                ],
            },
            normalized_event=NormalizedAnalysisEvent(
                event_type=self.definition.normalized_event_type,
                module_key=self.definition.module_key,
                module_version=self.definition.module_version,
                ticker=context.request.ticker,
                asset_type=context.request.asset_type,
                horizon=context.request.horizon,
                generated_at=context.generated_at,
                expires_at=expires_at,
                recommendation=output,
            ),
        )


_HORIZON_POLICIES: dict[
    tuple[str, str],
    tuple[int, float, str, float, str],
] = {
    (
        "stock",
        "intraday",
    ): (
        21_600,
        12.0,
        "Close before the XNYS session ends",
        5_000_000.0,
        "Use regular-session liquidity; avoid opening and closing auctions.",
    ),
    (
        "stock",
        "short-term",
    ): (
        259_200,
        18.0,
        "10 XNYS trading sessions",
        10_000_000.0,
        "Legacy alias for the swing horizon.",
    ),
    (
        "stock",
        "swing",
    ): (
        259_200,
        18.0,
        "10 XNYS trading sessions",
        10_000_000.0,
        "Account for overnight gaps and scheduled earnings.",
    ),
    (
        "stock",
        "long-term",
    ): (
        2_592_000,
        10.0,
        "180 calendar days",
        20_000_000.0,
        "Prefer sustained daily liquidity across multiple market regimes.",
    ),
    (
        "crypto",
        "intraday",
    ): (
        43_200,
        25.0,
        "12 hours",
        10_000_000.0,
        "Use 24/7 venue liquidity and allow for spread variation.",
    ),
    (
        "crypto",
        "short-term",
    ): (
        604_800,
        35.0,
        "14 calendar days",
        20_000_000.0,
        "Legacy alias for the swing horizon.",
    ),
    (
        "crypto",
        "swing",
    ): (
        604_800,
        35.0,
        "14 calendar days",
        20_000_000.0,
        "Account for continuous weekend trading and venue fragmentation.",
    ),
    (
        "crypto",
        "long-term",
    ): (
        2_592_000,
        20.0,
        "180 calendar days",
        30_000_000.0,
        "Use 24/7 liquidity and reassess custody and venue risk.",
    ),
}

_ENTRY_ATR_MULTIPLIERS = {
    "intraday": 0.10,
    "short-term": 0.25,
    "swing": 0.25,
    "long-term": 0.50,
}


class CurrentSignalAnalysisModuleV110(CurrentSignalAnalysisModule):
    definition = AnalysisModuleDefinition(
        module_key="current-signal-analysis",
        module_version="1.1.0",
        display_name="Multi-Horizon Current Signal Analysis",
        description=(
            "Existing EMA/RSI/ATR signal with versioned intraday, swing, "
            "and long-term recommendation records. Financial signal math "
            "is unchanged from version 1.0.0."
        ),
        supported_asset_types=["stock", "crypto"],
        supported_horizons=[
            "intraday",
            "short-term",
            "swing",
            "long-term",
        ],
        requirements=[
            DataRequirement(
                interval="1d",
                minimum_candles=201,
                max_age_seconds=432_000,
            )
        ],
        input_schema=AnalysisRunRequest.model_json_schema(),
        output_schema=CurrentSignalOutput.model_json_schema(),
        result_ttl_seconds=2_592_000,
        normalized_event_type="analysis.recommendation.v1",
    )

    def run(self, context: AnalysisContext) -> AnalysisModuleResult:
        result = super().run(context)
        policy = _recommendation_policy(
            context.request.asset_type,
            context.request.horizon,
        )
        expires_at = _recommendation_expiry(
            context,
            ttl_seconds=policy[0],
        )
        event = result.normalized_event.model_copy(
            update={"expires_at": expires_at}
        )
        return result.model_copy(
            update={
                "normalized_event": event,
                "recommendation": _recommendation_draft(
                    context,
                    result.output,
                    expires_at=expires_at,
                    policy=policy,
                ),
            }
        )


def default_analysis_registry() -> AnalysisModuleRegistry:
    registry = AnalysisModuleRegistry()
    registry.register(CurrentSignalAnalysisModule())
    registry.register(CurrentSignalAnalysisModuleV110())
    return registry


def _recommendation_policy(
    asset_type: str,
    horizon: str,
) -> tuple[int, float, str, float, str]:
    try:
        return _HORIZON_POLICIES[(asset_type, horizon)]
    except KeyError as error:
        raise ValueError(
            f"No recommendation policy for {asset_type}/{horizon}"
        ) from error


def _recommendation_expiry(
    context: AnalysisContext,
    *,
    ttl_seconds: int,
) -> datetime:
    expires_at = context.generated_at + timedelta(seconds=ttl_seconds)
    if (
        context.request.asset_type != "stock"
        or context.request.horizon != "intraday"
    ):
        return expires_at
    generated = pd.Timestamp(context.generated_at)
    if generated.tzinfo is None:
        generated = generated.tz_localize("UTC")
    else:
        generated = generated.tz_convert("UTC")
    calendar = exchange_calendars.get_calendar("XNYS")
    minute = generated.floor("min")
    if not calendar.is_open_on_minute(minute):
        return context.generated_at
    session = calendar.minute_to_session(minute)
    session_close = calendar.session_close(session).to_pydatetime()
    if context.generated_at.tzinfo is None:
        session_close = session_close.replace(tzinfo=None)
    return min(expires_at, session_close)


def _recommendation_draft(
    context: AnalysisContext,
    output: dict[str, object],
    *,
    expires_at: datetime,
    policy: tuple[int, float, str, float, str],
) -> RecommendationDraft:
    signal_value = output.get("signal")
    signal = signal_value if isinstance(signal_value, dict) else {}
    direction = str(signal.get("direction") or "").upper()
    suppressed = bool(signal.get("suppressed", False))
    action: Literal["BUY", "SELL", "HOLD", "WATCH"]
    if direction in {"BUY", "SELL"} and not suppressed:
        action = direction
    elif direction in {"BUY", "SELL"}:
        action = "WATCH"
    else:
        action = "HOLD"
    trigger = _finite_float(signal.get("trigger_price"))
    atr = _finite_float(signal.get("atr_value"))
    stop_loss = _positive_float(signal.get("stop_loss"))
    entry_zone = _recommendation_entry_zone(
        action=action,
        trigger=trigger,
        atr=atr,
        stop_loss=stop_loss,
        horizon=context.request.horizon,
    )
    if action in {"BUY", "SELL"} and entry_zone is None:
        action = "WATCH"
    target = _positive_float(signal.get("target_price"))
    regime_value = signal.get("market_regime")
    regime = regime_value if isinstance(regime_value, dict) else {}
    rationale = str(
        signal.get("reason")
        or "No actionable signal passed the current strategy rules."
    )
    if action in {"HOLD", "WATCH"}:
        rationale = (
            f"{rationale} This record is not an instruction to trade."
        )
    calendar = (
        "XNYS regular trading sessions"
        if context.request.asset_type == "stock"
        else "24/7 crypto market"
    )
    return RecommendationDraft(
        strategy_version="ema-rsi-atr-v1",
        action=action,
        generated_at=context.generated_at,
        expires_at=expires_at,
        entry_zone=entry_zone,
        stop_loss=stop_loss,
        targets=(
            [RecommendationTarget(price=target, label="Strategy target")]
            if target is not None
            else []
        ),
        time_stop=policy[2],
        invalidation=(
            f"Invalidate if price reaches {stop_loss:.6f} or the record "
            "expires."
            if stop_loss is not None
            else "No actionable setup; reassess only after a new analysis."
        ),
        calibrated_evidence={
            "status": "not-evaluated",
            "sample_size": 0,
            "claim": (
                "The current strategy adapter does not claim calibrated "
                "future performance."
            ),
        },
        regime=regime,
        portfolio_impact={
            "available_capital": context.request.available_capital,
            "kelly_pct": _finite_float(signal.get("kelly_pct")) or 0.0,
            "recommended_size_usd": (
                _finite_float(signal.get("optimal_size_usd")) or 0.0
            ),
            "volatility_scalar": (
                _finite_float(signal.get("volatility_scalar")) or 0.0
            ),
        },
        rationale=rationale,
        assumptions=RecommendationAssumptions(
            market_calendar=calendar,
            holding_period=policy[2],
            estimated_round_trip_cost_bps=policy[1],
            minimum_median_dollar_volume=policy[3],
            liquidity_note=policy[4],
        ),
    )


def _recommendation_entry_zone(
    *,
    action: str,
    trigger: float | None,
    atr: float | None,
    stop_loss: float | None,
    horizon: str,
) -> dict[str, float] | None:
    if action not in {"BUY", "SELL"} or trigger is None or trigger <= 0:
        return None
    offset = max(
        (atr or 0.0) * _ENTRY_ATR_MULTIPLIERS[horizon],
        trigger * 0.001,
    )
    if stop_loss is not None:
        stop_distance = (
            trigger - stop_loss
            if action == "BUY"
            else stop_loss - trigger
        )
        if stop_distance <= 0:
            return None
        offset = min(offset, stop_distance / 2)
    low = round(max(0.000001, trigger - offset), 6)
    high = round(trigger + offset, 6)
    if stop_loss is not None and (
        (action == "BUY" and low <= stop_loss)
        or (action == "SELL" and high >= stop_loss)
    ):
        return None
    return {"low": low, "high": high}


def _version_tuple(
    value: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    core, _, suffix = value.partition("-")
    major, minor, patch = (int(part) for part in core.split("."))
    prerelease = tuple(
        (0, int(identifier))
        if identifier.isdigit()
        else (1, identifier)
        for identifier in suffix.split(".")
        if identifier
    )
    return major, minor, patch, int(not suffix), prerelease


def _finite_float(value: object) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _positive_float(value: object) -> float | None:
    result = _finite_float(value)
    return result if result is not None and result > 0 else None


def _frame_lineage(
    interval: str,
    frame: pd.DataFrame,
) -> dict[str, object]:
    serialized = frame.to_json(
        orient="split",
        date_format="iso",
        date_unit="us",
        double_precision=15,
    ).encode()
    timestamps = (
        pd.to_datetime(frame["timestamp"], utc=True)
        if "timestamp" in frame.columns and not frame.empty
        else pd.Series(dtype="datetime64[ns, UTC]")
    )
    return {
        "interval": interval,
        "row_count": len(frame),
        "first_observed_at": (
            timestamps.min().isoformat() if not timestamps.empty else None
        ),
        "last_observed_at": (
            timestamps.max().isoformat() if not timestamps.empty else None
        ),
        "content_sha256": hashlib.sha256(serialized).hexdigest(),
    }
