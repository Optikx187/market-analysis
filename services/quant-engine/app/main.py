"""Service B — Quantitative Analytics & Risk Engine."""

import asyncio
import hashlib
import logging
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Literal, Optional, TypeVar

import httpx
import pandas as pd
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.analysis_modules import (
    AnalysisContext,
    AnalysisModuleDefinition,
    AnalysisModuleRegistry,
    AnalysisRunRequest,
    AnalysisSubscriptionConfig,
    default_analysis_registry,
)
from app.analysis_store import AnalysisStore
from app.analysis_subscriptions import (
    AnalysisEntitlementPolicy,
    PermissiveAnalysisEntitlementPolicy,
)
from app.backtest_store import BacktestStore
from app.backtesting import (
    ExecutionCosts,
    StrategyParameters,
    ValidationThresholds,
    WindowConfiguration,
    run_walk_forward_backtest,
)
from app.config import settings
from app.market_calendar import schedule_definitions
from app.migration_state import validate_schema
from app.service_auth import (
    ServiceBoundaryMiddleware,
    service_headers,
    validate_service_auth_configuration,
)
from app.opportunities import (
    OpportunityInput,
    build_blocked_opportunity,
    build_opportunity,
)
from app.regimes import (
    classify_breadth,
    classify_regime,
    regime_controls,
    timeframe_confluence,
)
from app.risk_engine import evaluate_risk_profile
from app.scanner_store import ScannerStore
from app.signals import evaluate_signals

T = TypeVar("T")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Scanner state
_scan_state = {
    "enabled": True,
    "interval_minutes": 15,
    "market_hours_only": True,
    "last_scan_at": None,
    "next_scan_at": None,
    "last_scan_result": None,
    "total_scans": 0,
    "total_signals_found": 0,
}
# Dedup: ticker -> last signal direction+timestamp (don't re-alert within 24h)
_recent_signals: dict[str, str] = {}
_backtest_store: BacktestStore | None = None
_scanner_store: ScannerStore | None = None
_schedule_stores: dict[str, ScannerStore] | None = None
_analysis_store: AnalysisStore | None = None
_analysis_registry: AnalysisModuleRegistry | None = None
_analysis_entitlement_policy: AnalysisEntitlementPolicy = (
    PermissiveAnalysisEntitlementPolicy()
)


def _get_backtest_store() -> BacktestStore:
    global _backtest_store
    if _backtest_store is None:
        _backtest_store = BacktestStore(
            settings.research_database_url,
            artifact_directory=settings.BACKTEST_ARTIFACT_DIRECTORY,
            tenant_id=settings.RESEARCH_TENANT_ID,
            user_key=settings.RESEARCH_USER_KEY,
            max_inline_result_bytes=settings.BACKTEST_INLINE_RESULT_MAX_BYTES,
        )
    return _backtest_store


def _get_scanner_store() -> ScannerStore:
    global _scanner_store
    if _scanner_store is None:
        _scanner_store = ScannerStore(
            settings.research_database_url,
            tenant_id=settings.RESEARCH_TENANT_ID,
            user_key=settings.RESEARCH_USER_KEY,
        )
    return _scanner_store


def _get_analysis_store() -> AnalysisStore:
    global _analysis_store
    if _analysis_store is None:
        _analysis_store = AnalysisStore(
            settings.research_database_url,
            tenant_id=settings.RESEARCH_TENANT_ID,
            user_key=settings.RESEARCH_USER_KEY,
        )
    return _analysis_store


def _get_analysis_registry() -> AnalysisModuleRegistry:
    global _analysis_registry
    if _analysis_registry is None:
        _analysis_registry = default_analysis_registry()
    return _analysis_registry


def _get_schedule_stores() -> dict[str, ScannerStore]:
    global _schedule_stores
    if _schedule_stores is None:
        _schedule_stores = {
            definition.name: ScannerStore(
                settings.research_database_url,
                tenant_id=settings.RESEARCH_TENANT_ID,
                user_key=settings.RESEARCH_USER_KEY,
                scanner_key=definition.scanner_key,
            )
            for definition in schedule_definitions(
                settings.EQUITY_EXCHANGE_CALENDAR
            )
        }
    return _schedule_stores


def initialize_scanner_stores() -> dict[str, ScannerStore]:
    legacy = _get_scanner_store()
    legacy_config = legacy.ensure_config(
        enabled=settings.SCAN_ENABLED,
        interval_minutes=settings.SCAN_INTERVAL_MINUTES,
        market_hours_only=settings.MARKET_HOURS_ONLY,
    )
    stores = _get_schedule_stores()
    stores["equity"].ensure_config(
        enabled=bool(legacy_config["enabled"]),
        interval_minutes=int(legacy_config["interval_minutes"]),
        market_hours_only=True,
    )
    stores["crypto"].ensure_config(
        enabled=bool(legacy_config["enabled"]),
        interval_minutes=int(legacy_config["interval_minutes"]),
        market_hours_only=False,
    )
    return stores


def _is_market_hours() -> bool:
    """Check if US stock market is open (9:30-16:00 ET, Mon-Fri)."""
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:
        return False
    market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = now.replace(hour=16, minute=0, second=0, microsecond=0)
    return market_open <= now <= market_close


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_service_auth_configuration(
        mode=settings.INTERNAL_SERVICE_AUTH_MODE,
        deployment_profile=settings.DEPLOYMENT_PROFILE,
        allowed_callers=settings.internal_allowed_callers,
    )
    validate_schema(settings.research_database_url)
    analysis_registry = _get_analysis_registry()
    _get_analysis_store().sync_registry(analysis_registry)
    stores = initialize_scanner_stores()
    _scan_state.update(stores["equity"].get_config())
    logger.info(
        "Durable scanner scheduling is owned by the scanner worker; "
        "the API does not start a background loop"
    )
    yield


app = FastAPI(title="Quant Engine Service", version="3.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins, allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-Organization-Id",
        "X-Live-Operator-Token",
        "X-Settings-Operator-Token",
    ],
)
app.add_middleware(
    ServiceBoundaryMiddleware,
    mode=settings.INTERNAL_SERVICE_AUTH_MODE,
    allowed_callers=settings.internal_allowed_callers,
    max_body_bytes=settings.INTERNAL_MAX_REQUEST_BODY_BYTES,
)

_request_authorization: ContextVar[str] = ContextVar(
    "quant_request_authorization",
    default="",
)
_request_organization: ContextVar[str] = ContextVar(
    "quant_request_organization",
    default="",
)


@dataclass(frozen=True)
class AnalysisAudience:
    tenant_id: str
    user_key: str

    def as_dict(self) -> dict[str, str]:
        return {
            "tenant_id": self.tenant_id,
            "user_key": self.user_key,
        }


@app.middleware("http")
async def capture_tenant_request_context(request: Request, call_next):
    authorization_token = _request_authorization.set(
        request.headers.get("Authorization", "")
    )
    organization_token = _request_organization.set(
        request.headers.get("X-Organization-Id", "")
    )
    try:
        return await call_next(request)
    finally:
        _request_authorization.reset(authorization_token)
        _request_organization.reset(organization_token)


class SignalResponse(BaseModel):
    ticker: str
    direction: Optional[str]
    status: str
    trigger_price: float
    stop_loss: float
    target_price: float
    reason: str
    risk_reward: float
    atr_value: float
    rsi_value: float
    asset_type: str = "stock"
    suppressed: bool
    kelly_pct: float
    optimal_size_usd: float
    volatility_scalar: float
    market_regime: dict[str, object]
    timeframe_agreement: dict[str, object]
    regime_controls: dict[str, object]


class RiskProfileResponse(BaseModel):
    ticker: str
    is_tanking: bool
    tanking_reason: Optional[str]
    win_rate_30d: float
    risk_reward_ratio: float
    kelly_fraction: float
    volatility_scalar: float
    optimal_position_pct: float
    optimal_position_usd: float
    atr_current: float
    atr_avg_30: float
    ema_20: float
    ema_50: float
    ema_200: float
    rsi: float
    current_price: float
    recommend_liquidate: bool


class AnalyzeRequest(BaseModel):
    ticker: str
    available_capital: float = 10_000.0
    asset_type: str = "stock"
    timeframes: list[str] = Field(default_factory=lambda: ["1d", "4h", "1h"])


class AnalysisSelectionUpdate(BaseModel):
    enabled: bool
    module_version: str | None = None
    config: AnalysisSubscriptionConfig = Field(
        default_factory=AnalysisSubscriptionConfig
    )


class DataQualityResponse(BaseModel):
    ticker: str
    asset_type: str
    interval: str
    status: str
    is_eligible: bool
    candle_count: int
    latest_timestamp: Optional[str]
    age_hours: Optional[float]
    stale: bool
    duplicate_timestamps: int
    missing_periods: int
    invalid_timestamps: int
    invalid_ohlc: int
    anomaly_count: int
    issues: list[str]


class ScanConfigUpdate(BaseModel):
    schedule: Literal["all", "equity", "crypto"] = "all"
    enabled: Optional[bool] = None
    interval_minutes: Optional[int] = None
    market_hours_only: Optional[bool] = None


class TradePlanEdit(BaseModel):
    entry_zone_low: Optional[float] = Field(default=None, gt=0)
    entry_zone_high: Optional[float] = Field(default=None, gt=0)
    stop_loss: Optional[float] = Field(default=None, gt=0)
    targets: Optional[list[float]] = Field(default=None, min_length=1, max_length=4)
    quantity: Optional[float] = Field(default=None, gt=0)
    time_stop: Optional[str] = Field(default=None, min_length=1, max_length=100)


class OpportunityActionRequest(BaseModel):
    action: Literal["approve", "reject", "snooze", "edit"]
    snooze_minutes: int = Field(default=60, ge=5, le=10_080)
    edit: Optional[TradePlanEdit] = None


class BacktestStrategyParameters(BaseModel):
    risk_reward_ratio: float = Field(default=3.0, gt=0)
    atr_stop_multiplier: float = Field(default=1.5, gt=0)
    volatility_threshold: float = Field(default=2.0, gt=0)


class BacktestExecutionCosts(BaseModel):
    commission_bps: float = Field(default=2.0, ge=0)
    spread_bps: float = Field(default=4.0, ge=0)
    slippage_bps: float = Field(default=3.0, ge=0)
    fill_delay_bars: int = Field(default=1, ge=1, le=10)


class BacktestWindowConfiguration(BaseModel):
    warmup_bars: int = Field(default=201, ge=201)
    train_bars: int = Field(default=60, ge=10)
    validation_bars: int = Field(default=20, ge=5)
    test_bars: int = Field(default=20, ge=5)
    step_bars: int = Field(default=20, ge=5)


class BacktestValidationThresholds(BaseModel):
    minimum_trades: int = Field(default=3, ge=0)
    minimum_after_cost_return_pct: float = 0.0
    minimum_sharpe: float = 0.0
    minimum_profit_factor: float = Field(default=1.0, ge=0)
    maximum_drawdown_pct: float = Field(default=25.0, ge=0)


class BacktestRequest(BaseModel):
    ticker: str
    asset_type: str = "stock"
    period: str = "max"
    available_capital: float = Field(default=10_000.0, gt=0)
    strategy_version: str = Field(default="ema-rsi-atr-v1", min_length=1, max_length=100)
    parameter_grid: list[BacktestStrategyParameters] = Field(default_factory=lambda: [
        BacktestStrategyParameters(risk_reward_ratio=2.0, atr_stop_multiplier=1.0),
        BacktestStrategyParameters(risk_reward_ratio=2.0, atr_stop_multiplier=1.5),
        BacktestStrategyParameters(risk_reward_ratio=3.0, atr_stop_multiplier=1.0),
        BacktestStrategyParameters(risk_reward_ratio=3.0, atr_stop_multiplier=1.5),
    ], min_length=1, max_length=20)
    costs: BacktestExecutionCosts = Field(default_factory=BacktestExecutionCosts)
    windows: BacktestWindowConfiguration = Field(default_factory=BacktestWindowConfiguration)
    thresholds: BacktestValidationThresholds = Field(default_factory=BacktestValidationThresholds)
    benchmark_tickers: list[str] = Field(default_factory=list, max_length=5)


def _internal_headers() -> dict[str, str]:
    headers = {
        "X-Organization-Id": settings.PORTFOLIO_TENANT_ID,
        "X-User-Key": settings.RESEARCH_USER_KEY,
    }
    if (
        settings.INTERNAL_SERVICE_AUTH_MODE.strip().lower()
        == "development-disabled"
        and not settings.QUANT_ENGINE_INTERNAL_TOKEN.strip()
    ):
        return {"X-Service-Identity": "quant-engine", **headers}
    return {
        **service_headers(
            "quant-engine",
            settings.QUANT_ENGINE_INTERNAL_TOKEN,
        ),
        **headers,
    }


def _data_ingestion_headers() -> dict[str, str]:
    headers = _internal_headers()
    authorization = _request_authorization.get().strip()
    organization = _request_organization.get().strip()
    if authorization.startswith("Bearer "):
        headers["Authorization"] = authorization
        headers.pop("X-User-Key", None)
    if organization:
        headers["X-Organization-Id"] = organization
    return headers


def _configured_analysis_audience() -> AnalysisAudience:
    return AnalysisAudience(
        tenant_id=str(uuid.UUID(settings.PORTFOLIO_TENANT_ID)),
        user_key=settings.RESEARCH_USER_KEY.strip(),
    )


async def _resolve_analysis_audience(
    permission: str = "watchlist.read",
) -> AnalysisAudience:
    configured = _configured_analysis_audience()
    authorization = _request_authorization.get().strip()
    organization = _request_organization.get().strip()
    if not settings.AUTH_ENABLED:
        if organization and organization != configured.tenant_id:
            raise HTTPException(
                403,
                "Single-operator mode is restricted to its configured organization",
            )
        return configured
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")
    if not organization:
        raise HTTPException(400, "X-Organization-Id is required")

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                (
                    f"{settings.PORTFOLIO_ENGINE_URL.rstrip('/')}"
                    "/internal/organizations/authorize"
                ),
                headers={
                    **service_headers(
                        "quant-engine",
                        settings.QUANT_ENGINE_INTERNAL_TOKEN,
                    ),
                    "Authorization": authorization,
                },
                json={
                    "organization_id": organization,
                    "permission": permission,
                },
            )
    except (httpx.HTTPError, RuntimeError) as exc:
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
    if (
        payload.get("organization_id") != organization
        or not isinstance(payload.get("user_key"), str)
        or not payload["user_key"]
    ):
        raise HTTPException(
            503,
            "Organization authorization returned an invalid context",
        )
    return AnalysisAudience(
        tenant_id=organization,
        user_key=payload["user_key"],
    )


def _public_scan_result(
    result: dict[str, object] | None,
    audience: AnalysisAudience,
) -> dict[str, object] | None:
    if not isinstance(result, dict):
        return None
    if result.get("_audience") != audience.as_dict():
        return None
    return {
        key: value
        for key, value in result.items()
        if key != "_audience"
    }


def _scanner_store_for_audience(
    audience: AnalysisAudience,
) -> ScannerStore:
    if audience == _configured_analysis_audience():
        return _get_scanner_store()
    store = ScannerStore(
        settings.research_database_url,
        tenant_id=audience.tenant_id,
        user_key=audience.user_key,
    )
    store.ensure_config(
        enabled=settings.SCAN_ENABLED,
        interval_minutes=settings.SCAN_INTERVAL_MINUTES,
        market_hours_only=settings.MARKET_HOURS_ONLY,
    )
    return store


def _analysis_store_for_audience(
    audience: AnalysisAudience,
) -> AnalysisStore:
    if audience == _configured_analysis_audience():
        store = _get_analysis_store()
    else:
        store = AnalysisStore(
            settings.research_database_url,
            tenant_id=audience.tenant_id,
            user_key=audience.user_key,
        )
    store.sync_registry(_get_analysis_registry())
    return store


def _analysis_module_permitted(
    audience: AnalysisAudience,
    definition: AnalysisModuleDefinition,
) -> bool:
    return _analysis_entitlement_policy.permits(
        tenant_id=audience.tenant_id,
        user_key=audience.user_key,
        definition=definition,
    )


def _public_scanner_status(
    status: dict[str, object],
    audience: AnalysisAudience,
) -> dict[str, object]:
    public = dict(status)
    public["last_scan_result"] = _public_scan_result(
        status.get("last_scan_result"),
        audience,
    )
    schedules = status.get("schedules")
    if isinstance(schedules, dict):
        public["schedules"] = {
            name: {
                **schedule,
                "last_scan_result": _public_scan_result(
                    schedule.get("last_scan_result"),
                    audience,
                ),
            }
            for name, schedule in schedules.items()
            if isinstance(schedule, dict)
        }
    return public


async def fetch_candles_from_service_a(ticker: str, interval: str = "1d") -> pd.DataFrame:
    url = f"{settings.DATA_INGESTION_URL}/api/candles/{ticker}"
    async with httpx.AsyncClient(headers=_data_ingestion_headers()) as client:
        resp = await client.get(url, params={"interval": interval}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    if not data:
        return pd.DataFrame()
    return pd.DataFrame(data)


def _frame_lineage(
    ticker: str,
    interval: str,
    frame: pd.DataFrame,
) -> dict[str, object]:
    timestamps = (
        pd.to_datetime(frame["timestamp"], utc=True)
        if "timestamp" in frame.columns and not frame.empty
        else pd.Series(dtype="datetime64[ns, UTC]")
    )
    serialized = frame.to_json(
        orient="split",
        date_format="iso",
        date_unit="us",
        double_precision=15,
    ).encode()
    return {
        "ticker": ticker,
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


def _backtest_input_lineage(
    ticker: str,
    frame: pd.DataFrame,
    benchmark_frames: dict[str, pd.DataFrame],
) -> dict[str, object]:
    return {
        "source_service": "data-ingestion",
        "primary": _frame_lineage(ticker, "1d", frame),
        "benchmarks": [
            _frame_lineage(symbol, "1d", benchmark_frames[symbol])
            for symbol in sorted(benchmark_frames)
        ],
    }


def _observe_service_call(
    metrics: dict[str, dict[str, float]],
    service: str,
    elapsed_ms: float,
    *,
    failed: bool,
) -> None:
    observed = metrics.setdefault(
        service,
        {
            "calls": 0.0,
            "errors": 0.0,
            "total_latency_ms": 0.0,
            "max_latency_ms": 0.0,
        },
    )
    observed["calls"] += 1
    observed["errors"] += int(failed)
    observed["total_latency_ms"] += elapsed_ms
    observed["max_latency_ms"] = max(
        observed["max_latency_ms"],
        elapsed_ms,
    )


async def _timed_service_call(
    metrics: dict[str, dict[str, float]],
    service: str,
    request: Awaitable[T],
    *,
    failed: Callable[[T], bool] | None = None,
) -> T:
    started = time.perf_counter()
    try:
        result = await request
    except Exception:
        _observe_service_call(
            metrics,
            service,
            (time.perf_counter() - started) * 1000,
            failed=True,
        )
        raise
    _observe_service_call(
        metrics,
        service,
        (time.perf_counter() - started) * 1000,
        failed=failed(result) if failed else False,
    )
    return result


def _serialize_service_metrics(
    metrics: dict[str, dict[str, float]],
) -> dict[str, dict[str, float | int]]:
    serialized = {}
    for service, observed in metrics.items():
        calls = observed["calls"]
        serialized[service] = {
            "calls": int(calls),
            "errors": int(observed["errors"]),
            "total_latency_ms": round(
                observed["total_latency_ms"],
                3,
            ),
            "average_latency_ms": (
                round(observed["total_latency_ms"] / calls, 3)
                if calls
                else 0.0
            ),
            "max_latency_ms": round(observed["max_latency_ms"], 3),
        }
    return serialized


async def _fetch_timeframe_frames(
    ticker: str,
    timeframes: list[str] | None = None,
    metrics: dict[str, dict[str, float]] | None = None,
) -> dict[str, pd.DataFrame]:
    requested = list(dict.fromkeys(timeframes or ["1d", "4h", "1h"]))

    async def fetch_one(timeframe: str) -> tuple[str, pd.DataFrame]:
        try:
            request = fetch_candles_from_service_a(ticker, timeframe)
            frame = (
                await _timed_service_call(
                    metrics,
                    "data-ingestion",
                    request,
                )
                if metrics is not None
                else await request
            )
            return timeframe, frame
        except Exception as error:
            logger.warning(f"{timeframe} candles unavailable for {ticker}: {error}")
            return timeframe, pd.DataFrame()

    return dict(await asyncio.gather(*(fetch_one(timeframe) for timeframe in requested)))


def _regime_analysis(
    asset_type: str,
    direction: str,
    frames: dict[str, pd.DataFrame],
    breadth_pct_above_50: float | None = None,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    snapshot = classify_regime(
        frames.get("1d", pd.DataFrame()),
        asset_type,
        breadth_pct_above_50,
    )
    confluence = timeframe_confluence(frames, direction, asset_type)
    controls = regime_controls(snapshot, direction, confluence)
    return snapshot.to_dict(), confluence, controls


async def _fetch_assets() -> list[dict]:
    url = f"{settings.DATA_INGESTION_URL}/api/assets"
    async with httpx.AsyncClient(headers=_data_ingestion_headers()) as client:
        resp = await client.get(url, timeout=15)
        resp.raise_for_status()
    return resp.json()


async def _fetch_data_quality(ticker: str, interval: str = "1d") -> DataQualityResponse:
    url = f"{settings.DATA_INGESTION_URL}/api/data-quality/{ticker}"
    async with httpx.AsyncClient(headers=_data_ingestion_headers()) as client:
        resp = await client.get(url, params={"interval": interval}, timeout=15)
        resp.raise_for_status()
    return DataQualityResponse.model_validate(resp.json())


async def _fetch_all_data_quality(interval: str = "1d") -> dict[str, DataQualityResponse]:
    url = f"{settings.DATA_INGESTION_URL}/api/data-quality"
    async with httpx.AsyncClient(headers=_data_ingestion_headers()) as client:
        resp = await client.get(url, params={"interval": interval}, timeout=30)
        resp.raise_for_status()
    return {
        ticker: DataQualityResponse.model_validate(report)
        for ticker, report in resp.json().items()
    }


def _quality_rejection_reason(quality: DataQualityResponse) -> str:
    if quality.issues:
        return "; ".join(quality.issues)
    return f"Data quality status is {quality.status}"


async def _require_eligible_data(ticker: str, interval: str = "1d") -> DataQualityResponse:
    try:
        quality = await _fetch_data_quality(ticker, interval)
    except httpx.HTTPStatusError as error:
        status_code = error.response.status_code
        if status_code in {401, 403, 404}:
            try:
                detail = str(error.response.json().get("detail"))
            except (ValueError, AttributeError):
                detail = f"Data quality access denied for {ticker}"
            raise HTTPException(status_code, detail) from error
        logger.error(f"Data quality unavailable for {ticker}: {error}")
        raise HTTPException(
            503,
            f"Data quality unavailable for {ticker}",
        ) from error
    except Exception as e:
        logger.error(f"Data quality unavailable for {ticker}: {e}")
        raise HTTPException(503, f"Data quality unavailable for {ticker}") from e
    if not quality.is_eligible:
        raise HTTPException(
            422, f"Data quality rejected for {ticker}: {_quality_rejection_reason(quality)}"
        )
    return quality


async def _enqueue_notification_event(event: dict[str, object]) -> bool:
    url = f"{settings.NOTIFICATION_GATEWAY_URL}/internal/notify/outbox"
    try:
        async with httpx.AsyncClient(headers=_internal_headers()) as client:
            resp = await client.post(
                url,
                json={"event": event},
                timeout=5,
            )
            resp.raise_for_status()
        return resp.json().get("routing_outcome") == "route"
    except Exception as error:
        logger.error(
            "Failed to persist notification event: %s",
            type(error).__name__,
        )
        return False


async def _send_notification(signal_data: dict) -> bool:
    now = datetime.now(timezone.utc)
    tenant_id = str(
        signal_data.get("_tenant_id") or settings.RESEARCH_TENANT_ID
    )
    user_key = str(
        signal_data.get("_user_key") or settings.RESEARCH_USER_KEY
    )
    source_event_id = str(
        signal_data.get("_source_event_id") or uuid.uuid4()
    )
    ticker = str(signal_data["ticker"]).upper()
    direction = str(signal_data.get("direction") or "NONE").upper()
    message = (
        f"{ticker} {direction} signal at "
        f"${float(signal_data.get('trigger_price', 0)):,.2f}. "
        "Review the evidence and risk controls before taking action."
    )
    envelope = {
        "event_id": source_event_id,
        "event_type": "analysis.recommendation.generated",
        "schema_version": "1.0.0",
        "producer": {"service": "quant-engine", "version": "1.0.0"},
        "tenant_id": tenant_id,
        "audience": {
            "tenant_id": tenant_id,
            "user_keys": [user_key],
            "route_keys": ["analysis:current-signal-analysis"],
        },
        "severity": (
            "warning" if direction in {"BUY", "SELL"} else "info"
        ),
        "occurred_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=24)).isoformat(),
        "deduplication_key": f"signal:{ticker}:{direction}",
        "subject": {
            "subject_type": "instrument",
            "subject_id": ticker,
            "symbol": ticker,
        },
        "deep_links": [],
        "summary": {
            "title": f"{ticker} {direction} market signal",
            "body": message,
            "disclaimer": (
                "Research output only; not financial advice or an order."
            ),
        },
        "payload": {
            "kind": "recommendation",
            "schema_version": "1.0.0",
            "data": {
                "module_key": "current-signal-analysis",
                "module_version": "1.0.0",
                "ticker": ticker,
                "asset_type": str(
                    signal_data.get("asset_type") or "stock"
                ),
                "horizon": "intraday",
                "recommendation": {
                    key: value
                    for key, value in signal_data.items()
                    if not key.startswith("_")
                },
                "evidence": [],
                "lineage": {
                    "source": "durable-scanner",
                    "run_id": signal_data.get("_run_id"),
                },
            },
        },
        "metadata": {
            "correlation_id": signal_data.get("_run_id"),
            "causation_id": None,
            "trace_id": None,
            "tags": {"source": "scanner"},
            "redacted_fields": [],
        },
        "research_only": True,
    }
    return await _enqueue_notification_event(envelope)


async def _process_signal_via_portfolio(signal_data: dict) -> Optional[dict]:
    url = f"{settings.PORTFOLIO_ENGINE_URL}/api/process-signal"
    try:
        async with httpx.AsyncClient(
            headers=_data_ingestion_headers()
        ) as client:
            resp = await client.post(url, json=signal_data, timeout=15)
            resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"Failed to process signal: {e}")
        return None


async def _fetch_upcoming_earnings() -> dict[str, dict[str, object]]:
    url = f"{settings.DATA_INGESTION_URL}/api/earnings/upcoming/all"
    try:
        async with httpx.AsyncClient(
            headers=_data_ingestion_headers()
        ) as client:
            response = await client.get(url, timeout=30)
            response.raise_for_status()
        payload = response.json()
    except Exception as error:
        logger.warning(f"Earnings calendar unavailable for scan: {error}")
        return {}
    if not isinstance(payload, list):
        return {}
    results: dict[str, dict[str, object]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker", "")).strip().upper()
        if ticker:
            results[ticker] = item
    return results


def _latest_backtest_result(ticker: str) -> dict[str, object] | None:
    try:
        return _get_backtest_store().latest(ticker)
    except Exception as error:
        logger.warning(f"Backtest history unavailable for {ticker}: {error}")
        return None


def _apply_opportunity_state(
    opportunity: dict[str, object],
    now: datetime,
    store: ScannerStore | None = None,
) -> None:
    opportunity_id = str(opportunity.get("id", ""))
    state = (store or _get_scanner_store()).get_action(opportunity_id)
    if state is None:
        return
    decision = str(state.get("user_decision", "pending"))
    snoozed_until = state.get("snoozed_until")
    if decision == "snoozed" and isinstance(snoozed_until, str):
        try:
            if datetime.fromisoformat(snoozed_until) <= now:
                return
        except ValueError:
            return
    opportunity.update(state)


def _notification_allowed(opportunity: dict[str, object]) -> bool:
    if not bool(opportunity.get("eligible", False)):
        return False
    return str(opportunity.get("user_decision", "pending")) not in {"rejected", "snoozed"}


def _edit_trade_plan(plan: dict[str, object], edit: TradePlanEdit) -> None:
    entry_zone = plan.get("entry_zone")
    if not isinstance(entry_zone, dict):
        entry_zone = {}
        plan["entry_zone"] = entry_zone
    if edit.entry_zone_low is not None:
        entry_zone["low"] = edit.entry_zone_low
    if edit.entry_zone_high is not None:
        entry_zone["high"] = edit.entry_zone_high
    low = float(entry_zone.get("low", 0.0))
    high = float(entry_zone.get("high", 0.0))
    if low <= 0 or high <= 0 or low > high:
        raise HTTPException(400, "Entry zone must contain positive prices with low <= high")
    if edit.stop_loss is not None:
        plan["stop_loss"] = edit.stop_loss
    if edit.quantity is not None:
        plan["quantity"] = edit.quantity
    if edit.time_stop is not None:
        plan["time_stop"] = edit.time_stop
    if edit.targets is not None:
        if any(target <= 0 for target in edit.targets):
            raise HTTPException(400, "Targets must contain positive prices")
        plan["targets"] = [
            {
                "price": target,
                "exit_pct": round(100 / len(edit.targets), 2),
                "label": f"Target {index + 1}",
            }
            for index, target in enumerate(edit.targets)
        ]
    average_entry = (low + high) / 2
    stop_loss = float(plan.get("stop_loss", 0.0))
    quantity = float(plan.get("quantity", 0.0))
    plan["position_size_usd"] = round(average_entry * quantity, 2)
    plan["maximum_planned_loss_usd"] = round(abs(average_entry - stop_loss) * quantity, 2)


async def _run_scan(
    *,
    run_id: str | None = None,
    scanner_store: ScannerStore | None = None,
    asset_types: frozenset[str] | None = None,
    schedule_name: str = "manual",
    audience: AnalysisAudience | None = None,
) -> dict:
    """Scan all active assets for signals and send notifications."""
    scan_started = time.perf_counter()
    now = datetime.now(timezone.utc)
    scan_audience = audience or _configured_analysis_audience()
    shared_notifications_allowed = (
        scan_audience == _configured_analysis_audience()
        and not _request_authorization.get().strip().startswith("Bearer ")
    )
    correlation_id = run_id or f"scan:{uuid.uuid4()}"
    service_metrics: dict[str, dict[str, float]] = {}
    _scan_state["last_scan_at"] = now.isoformat()

    assets = await _timed_service_call(
        service_metrics,
        "data-ingestion",
        _fetch_assets(),
    )
    if asset_types is not None:
        assets = [
            asset
            for asset in assets
            if str(asset.get("asset_type", "stock")).lower()
            in asset_types
        ]
    try:
        quality_by_ticker = await _timed_service_call(
            service_metrics,
            "data-ingestion",
            _fetch_all_data_quality(),
        )
        quality_service_error = None
    except Exception as e:
        logger.error(f"Data quality unavailable for scan: {e}")
        quality_by_ticker = {}
        quality_service_error = "Data quality service unavailable"
    earnings_by_ticker = await _timed_service_call(
        service_metrics,
        "data-ingestion",
        _fetch_upcoming_earnings(),
    )
    scanned = 0
    signals_found = 0
    notifications_sent = 0
    errors = 0
    quality_rejections = []
    signal_details = []

    eligible_assets = [
        asset for asset in assets
        if asset.get("is_active", True)
        and (quality_by_ticker.get(str(asset.get("ticker"))) is not None)
        and bool(quality_by_ticker[str(asset.get("ticker"))].is_eligible)
    ]

    async def fetch_daily(asset: dict[str, object]) -> tuple[str, pd.DataFrame]:
        ticker = str(asset.get("ticker", ""))
        try:
            return ticker, await _timed_service_call(
                service_metrics,
                "data-ingestion",
                fetch_candles_from_service_a(ticker),
            )
        except Exception as error:
            logger.warning(f"Daily candles unavailable for {ticker}: {error}")
            return ticker, pd.DataFrame()

    daily_frames = dict(await asyncio.gather(*(fetch_daily(asset) for asset in eligible_assets)))
    breadth_by_asset_type: dict[str, dict[str, object]] = {}
    for asset_type in ("stock", "crypto"):
        matching_frames = [
            daily_frames.get(str(asset.get("ticker")), pd.DataFrame())
            for asset in eligible_assets
            if str(asset.get("asset_type", "stock")) == asset_type
        ]
        breadth_by_asset_type[asset_type] = classify_breadth(matching_frames)

    for asset in assets:
        if not asset.get("is_active", True):
            continue
        ticker = asset["ticker"]
        asset_type = asset.get("asset_type", "stock")
        quality = quality_by_ticker.get(ticker)
        if quality is None or not quality.is_eligible:
            reason = quality_service_error or (
                _quality_rejection_reason(quality) if quality else "Data quality result missing"
            )
            quality_rejections.append({"ticker": ticker, "reason": reason})
            blocked = build_blocked_opportunity(ticker, asset_type, reason, now)
            _apply_opportunity_state(blocked, now)
            signal_details.append({
                "ticker": ticker,
                "direction": "NONE",
                "status": "Data Blocked",
                "approved": False,
                "suppressed": True,
                "action": "blocked",
                "reason": reason,
                "recommended_size_usd": 0.0,
                "score": 0.0,
                "eligible": False,
                "opportunity": blocked,
            })
            logger.warning(f"Scan skipped {ticker}: {reason}")
            continue
        try:
            df = daily_frames.get(ticker, pd.DataFrame())
            if df.empty or len(df) < 201:
                continue
            scanned += 1
            result = evaluate_signals(df, 10_000.0)
            if result is None:
                continue

            signals_found += 1
            intraday_frames = await _fetch_timeframe_frames(
                ticker,
                ["4h", "1h"],
                service_metrics,
            )
            frames = {"1d": df, **intraday_frames}
            breadth = breadth_by_asset_type.get(asset_type, {})
            breadth_pct_value = breadth.get("pct_above_50")
            breadth_pct = float(breadth_pct_value) if isinstance(breadth_pct_value, (int, float)) else None
            market_regime, timeframe_agreement, controls = _regime_analysis(
                asset_type,
                str(result.direction) if result.direction else "NONE",
                frames,
                breadth_pct,
            )
            adjusted_size = float(result.optimal_size_usd) * float(controls["size_multiplier"])
            signal_suppressed = bool(result.suppressed) or not bool(controls["allowed"])
            regime_reason = (
                f"{result.reason}. Regime: {market_regime['label']}. "
                f"Timeframe agreement: {float(timeframe_agreement['score']):.1f}%"
            )
            dedup_key = f"{ticker}:{result.direction}"
            last_signal = _recent_signals.get(dedup_key)
            deduplicated = False
            if run_id is None and last_signal:
                last_time = datetime.fromisoformat(last_signal)
                deduplicated = (now - last_time) < timedelta(hours=24)
            if run_id is None and not deduplicated:
                _recent_signals[dedup_key] = now.isoformat()

            signal_data = {
                "ticker": ticker,
                "direction": str(result.direction) if result.direction else "NONE",
                "status": str(result.status),
                "trigger_price": float(result.trigger_price),
                "stop_loss": float(result.stop_loss),
                "target_price": float(result.target_price),
                "reason": regime_reason,
                "risk_reward": float(result.risk_reward),
                "atr_value": float(result.atr_value),
                "rsi_value": float(result.rsi_value),
                "suppressed": signal_suppressed,
                "kelly_pct": float(result.kelly_pct),
                "optimal_size_usd": adjusted_size,
                "volatility_scalar": float(result.volatility_scalar),
                "asset_type": asset_type,
                "market_regime": market_regime,
                "timeframe_agreement": timeframe_agreement,
                "regime_controls": controls,
            }

            decision = await _timed_service_call(
                service_metrics,
                "portfolio-engine",
                _process_signal_via_portfolio(signal_data),
                failed=lambda value: value is None,
            )
            approved = bool(decision and decision.get("approved", False))
            risk_decision_value = decision.get("risk_decision") if decision else None
            risk_decision = risk_decision_value if isinstance(risk_decision_value, dict) else None
            decision_action = str(risk_decision.get("action", "rejected")) if risk_decision else "unavailable"
            decision_reason = (
                str(decision.get("reason", "Portfolio risk decision unavailable"))
                if decision else "Portfolio risk decision unavailable"
            )
            if risk_decision is not None:
                risk_decision["summary"] = decision_reason
            quality_payload = quality.model_dump()
            opportunity = build_opportunity(OpportunityInput(
                ticker=ticker,
                asset_type=asset_type,
                direction=str(result.direction) if result.direction else "NONE",
                status=str(result.status),
                trigger_price=float(result.trigger_price),
                stop_loss=float(result.stop_loss),
                target_price=float(result.target_price),
                signal_reason=regime_reason,
                risk_reward=float(result.risk_reward),
                atr_value=float(result.atr_value),
                suppressed=signal_suppressed,
                quality=quality_payload,
                candles=df,
                risk_decision=risk_decision,
                backtest=_latest_backtest_result(ticker),
                earnings=earnings_by_ticker.get(ticker),
                regime=market_regime,
                timeframe_agreement=timeframe_agreement,
                regime_controls=controls,
                evaluated_at=now,
            ))
            _apply_opportunity_state(opportunity, now, scanner_store)
            trade_plan_value = opportunity.get("trade_plan")
            trade_plan = trade_plan_value if isinstance(trade_plan_value, dict) else {}
            recommended_size = float(trade_plan.get("position_size_usd", 0.0))
            eligibility_reasons_value = opportunity.get("eligibility_reasons")
            eligibility_reasons = (
                [str(reason) for reason in eligibility_reasons_value]
                if isinstance(eligibility_reasons_value, list) else []
            )
            opportunity_reason = (
                decision_reason
                if decision is not None and not approved
                else decision_reason
                if bool(opportunity.get("eligible"))
                else "; ".join(eligibility_reasons)
            )
            action = decision_action if bool(opportunity.get("eligible")) else "ineligible"

            if (
                shared_notifications_allowed
                and not deduplicated
                and _notification_allowed(opportunity)
            ):
                notification_key = (
                    f"signal:{ticker}:{result.direction}"
                )
                if run_id is not None and scanner_store is not None:
                    deduplicated = not scanner_store.claim_notification(
                        run_id,
                        str(opportunity.get("id", ticker)),
                        notification_key,
                        now=now,
                    )
                notify_data = {
                    "ticker": ticker,
                    "direction": str(result.direction) if result.direction else "NONE",
                    "status": str(result.status),
                    "trigger_price": float(result.trigger_price),
                    "target_price": float(result.target_price),
                    "stop_loss": float(result.stop_loss),
                    "optimal_size_usd": recommended_size,
                    "kelly_pct": float(result.kelly_pct),
                    "opportunity_score": float(opportunity.get("score", 0.0)),
                    "trade_plan": trade_plan,
                    "market_regime": market_regime,
                    "timeframe_agreement": timeframe_agreement,
                    "paper_trade_executed": False,
                    "asset_type": str(asset_type),
                    "_tenant_id": (
                        scanner_store.tenant_id
                        if scanner_store is not None
                        else settings.RESEARCH_TENANT_ID
                    ),
                    "_user_key": (
                        scanner_store.user_key
                        if scanner_store is not None
                        else settings.RESEARCH_USER_KEY
                    ),
                    "_run_id": run_id,
                    "_source_event_id": str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            ":".join(
                                (
                                    "market-analysis",
                                    str(run_id or uuid.uuid4()),
                                    str(opportunity.get("id", ticker)),
                                    notification_key,
                                )
                            ),
                        )
                    ),
                }
                if not deduplicated:
                    sent = await _timed_service_call(
                        service_metrics,
                        "notification-gateway",
                        _send_notification(notify_data),
                        failed=lambda value: not value,
                    )
                    if run_id is not None and scanner_store is not None:
                        scanner_store.finish_notification(
                            notification_key,
                            sent=sent,
                            error=None if sent else "notification rejected",
                            now=now,
                        )
                    if sent:
                        notifications_sent += 1

            signal_details.append({
                "ticker": ticker,
                "direction": str(result.direction) if result.direction else "NONE",
                "status": str(result.status),
                "approved": approved,
                "suppressed": signal_suppressed,
                "action": action,
                "reason": opportunity_reason,
                "recommended_size_usd": recommended_size,
                "score": float(opportunity.get("score", 0.0)),
                "eligible": bool(opportunity.get("eligible", False)),
                "market_regime": market_regime,
                "timeframe_agreement": timeframe_agreement,
                "regime_controls": controls,
                "opportunity": opportunity,
            })

        except Exception as e:
            errors += 1
            logger.error(f"Scan error for {ticker}: {e}")

    signal_details.sort(key=lambda item: (-float(item["score"]), str(item["ticker"])))
    result_summary = {
        "scanned": scanned,
        "signals_found": signals_found,
        "notifications_sent": notifications_sent,
        "errors": errors,
        "quality_rejected": len(quality_rejections),
        "quality_rejections": quality_rejections,
        "signals": signal_details,
        "timestamp": now.isoformat(),
        "correlation_id": correlation_id,
        "schedule": schedule_name,
        "asset_types": sorted(asset_types) if asset_types else ["all"],
        "duration_ms": round(
            (time.perf_counter() - scan_started) * 1000,
            3,
        ),
        "provider_metrics": _serialize_service_metrics(
            service_metrics
        ),
        "_audience": scan_audience.as_dict(),
    }
    _scan_state["last_scan_result"] = result_summary
    _scan_state["total_scans"] += 1
    _scan_state["total_signals_found"] += signals_found
    return result_summary


async def _lease_heartbeat(
    store: ScannerStore,
    run_id: str,
    owner: str,
) -> None:
    interval = max(
        1.0,
        min(
            settings.SCANNER_LEASE_SECONDS / 3,
            settings.SCANNER_WORKER_STALE_SECONDS / 3,
        ),
    )
    while True:
        await asyncio.sleep(interval)
        if not store.heartbeat(
            run_id,
            owner,
            lease_seconds=settings.SCANNER_LEASE_SECONDS,
        ):
            raise RuntimeError(f"Scanner lease lost for run {run_id}")
        parts = owner.split(":")
        if len(parts) >= 4 and parts[0] == "worker":
            try:
                process_id = int(parts[2])
            except ValueError:
                process_id = os.getpid()
            try:
                store.touch_worker(
                    owner,
                    hostname=parts[1],
                    process_id=process_id,
                    status="running",
                    current_run_id=run_id,
                    current_scanner_key=store.scanner_key,
                )
            except Exception as error:
                logger.warning(
                    "Worker heartbeat telemetry failed for %s: %s",
                    owner,
                    error,
                )


async def _run_leased_scan(
    store: ScannerStore,
    run_id: str,
    owner: str,
    *,
    asset_types: frozenset[str] | None = None,
    schedule_name: str = "manual",
    audience: AnalysisAudience | None = None,
) -> dict[str, object]:
    scan = asyncio.create_task(
        _run_scan(
            run_id=run_id,
            scanner_store=store,
            asset_types=asset_types,
            schedule_name=schedule_name,
            audience=audience,
        )
    )
    heartbeat = asyncio.create_task(
        _lease_heartbeat(store, run_id, owner)
    )
    done, _pending = await asyncio.wait(
        {scan, heartbeat},
        return_when=asyncio.FIRST_COMPLETED,
    )
    if heartbeat in done:
        scan.cancel()
        try:
            await scan
        except asyncio.CancelledError:
            pass
        exception = heartbeat.exception()
        if exception is not None:
            raise exception
        raise RuntimeError(f"Scanner heartbeat stopped for run {run_id}")
    heartbeat.cancel()
    try:
        await heartbeat
    except asyncio.CancelledError:
        pass
    result = await scan
    result.setdefault(
        "_audience",
        (audience or _configured_analysis_audience()).as_dict(),
    )
    store.complete(run_id, owner, result)
    return result


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "service": "quant-engine",
        "deployment_profile": settings.DEPLOYMENT_PROFILE,
        "scanner_enabled": settings.SCAN_ENABLED,
    }


@app.post("/api/analyze", response_model=Optional[SignalResponse])
async def analyze(req: AnalyzeRequest):
    await _require_eligible_data(req.ticker)
    frames = await _fetch_timeframe_frames(req.ticker, req.timeframes)
    df = frames.get("1d", pd.DataFrame())
    if df.empty or len(df) < 201:
        raise HTTPException(400, f"Insufficient data for {req.ticker} (need 201+ daily candles)")

    result = evaluate_signals(df, req.available_capital)
    if result is None:
        return None

    market_regime, timeframe_agreement, controls = _regime_analysis(
        req.asset_type,
        str(result.direction) if result.direction else "NONE",
        frames,
    )
    reason = (
        f"{result.reason}. Regime: {market_regime['label']}. "
        f"Timeframe agreement: {float(timeframe_agreement['score']):.1f}%"
    )
    return SignalResponse(
        ticker=req.ticker,
        direction=result.direction,
        status=result.status,
        trigger_price=result.trigger_price,
        stop_loss=result.stop_loss,
        target_price=result.target_price,
        reason=reason,
        risk_reward=result.risk_reward,
        atr_value=result.atr_value,
        rsi_value=result.rsi_value,
        suppressed=result.suppressed or not bool(controls["allowed"]),
        kelly_pct=result.kelly_pct,
        optimal_size_usd=result.optimal_size_usd * float(controls["size_multiplier"]),
        volatility_scalar=result.volatility_scalar,
        asset_type=req.asset_type,
        market_regime=market_regime,
        timeframe_agreement=timeframe_agreement,
        regime_controls=controls,
    )


@app.get("/api/analysis/modules")
async def list_analysis_modules():
    registry = _get_analysis_registry()
    audience = await _resolve_analysis_audience()
    store = _analysis_store_for_audience(audience)
    modules = [
        module
        for module in store.list_modules()
        if _analysis_module_permitted(
            audience,
            registry.get(
                str(module["module_key"]),
                str(module["module_version"]),
            ).definition,
        )
    ]
    return {"modules": modules}


@app.post("/api/analysis/modules/{module_key}/selection")
async def update_analysis_module_selection(
    module_key: str,
    update: AnalysisSelectionUpdate,
):
    registry = _get_analysis_registry()
    audience = await _resolve_analysis_audience("analysis.run")
    store = _analysis_store_for_audience(audience)
    try:
        selection = store.get_selection(module_key)
        module_version = (
            update.module_version
            or str(selection["module_version"])
        )
        module = registry.get(module_key, module_version)
    except KeyError as error:
        raise HTTPException(404, "Analysis module not found") from error
    if not _analysis_module_permitted(audience, module.definition):
        raise HTTPException(403, "Analysis module is not permitted")
    try:
        update.config.validate_for(module.definition)
        if update.enabled:
            enabled_module_keys = {
                str(candidate["module_key"])
                for candidate in store.list_modules()
                if candidate["enabled"]
            }
            _analysis_entitlement_policy.validate_enable(
                tenant_id=audience.tenant_id,
                user_key=audience.user_key,
                definition=module.definition,
                enabled_module_keys=enabled_module_keys,
            )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return store.set_selection(
        module_key,
        module.definition.module_version,
        enabled=update.enabled,
        config=update.config.model_dump(mode="json"),
    )


@app.post("/api/analysis/modules/{module_key}/run")
async def run_analysis_module(
    module_key: str,
    request: AnalysisRunRequest,
):
    registry = _get_analysis_registry()
    audience = await _resolve_analysis_audience("analysis.run")
    store = _analysis_store_for_audience(audience)
    try:
        selection = store.get_selection(module_key)
        module = registry.get(
            module_key,
            str(selection["module_version"]),
        )
    except KeyError as error:
        raise HTTPException(404, "Analysis module not found") from error
    if not _analysis_module_permitted(audience, module.definition):
        raise HTTPException(403, "Analysis module is not permitted")
    if not selection["enabled"]:
        raise HTTPException(409, "Analysis module is disabled")
    definition = module.definition
    try:
        subscription = AnalysisSubscriptionConfig.model_validate(
            selection["config"]
        )
        subscription.validate_for(definition)
    except ValueError as error:
        raise HTTPException(
            409,
            "Analysis subscription configuration is invalid",
        ) from error
    if request.asset_type not in definition.supported_asset_types:
        raise HTTPException(422, "Asset type is not supported by this module")
    if request.horizon not in definition.supported_horizons:
        raise HTTPException(422, "Horizon is not supported by this module")
    if (
        subscription.asset_types
        and request.asset_type not in subscription.asset_types
    ):
        raise HTTPException(
            422,
            "Asset type is outside the subscription scope",
        )
    if (
        subscription.horizons
        and request.horizon not in subscription.horizons
    ):
        raise HTTPException(
            422,
            "Horizon is outside the subscription scope",
        )
    normalized = request.ticker.strip().upper()
    if (
        subscription.watchlist.mode == "tickers"
        and normalized not in subscription.watchlist.tickers
    ):
        raise HTTPException(
            422,
            "Ticker is outside the subscription scope",
        )
    request = request.model_copy(update={"ticker": normalized})
    quality = await _require_eligible_data(normalized)
    required_intervals = [
        requirement.interval for requirement in definition.requirements
    ]
    requested_timeframes = list(
        dict.fromkeys([*request.timeframes, *required_intervals])
    )
    frames = await _fetch_timeframe_frames(
        normalized,
        requested_timeframes,
    )
    for requirement in definition.requirements:
        frame = frames.get(requirement.interval, pd.DataFrame())
        if len(frame) < requirement.minimum_candles:
            raise HTTPException(
                422,
                f"{module_key} requires {requirement.minimum_candles} "
                f"{requirement.interval} candles",
            )
        timestamps = pd.to_datetime(
            frame.get("timestamp"),
            utc=True,
            errors="coerce",
        )
        latest = timestamps.max() if timestamps is not None else pd.NaT
        if pd.isna(latest):
            raise HTTPException(
                422,
                f"{module_key} requires timestamped "
                f"{requirement.interval} candles",
            )
        age_seconds = (
            datetime.now(timezone.utc) - latest.to_pydatetime()
        ).total_seconds()
        if age_seconds > requirement.max_age_seconds:
            raise HTTPException(
                422,
                f"{module_key} requires {requirement.interval} data "
                f"newer than {requirement.max_age_seconds} seconds",
            )
    started_at = datetime.now(timezone.utc)
    try:
        result = module.run(
            AnalysisContext(
                request=request,
                frames=frames,
                quality=quality.model_dump(mode="json"),
                generated_at=started_at,
            )
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    completed_at = datetime.now(timezone.utc)
    persisted = store.save_run(
        definition,
        request,
        result,
        started_at=started_at,
        completed_at=completed_at,
    )
    persisted["notification_outbox_queued"] = (
        await _enqueue_notification_event(
            persisted["normalized_event"]
        )
    )
    return persisted


@app.get("/api/analysis/runs/{run_id}")
async def get_analysis_module_run(run_id: str):
    audience = await _resolve_analysis_audience()
    try:
        return _analysis_store_for_audience(audience).get_run(run_id)
    except (KeyError, ValueError) as error:
        raise HTTPException(404, "Analysis run not found") from error


@app.get("/api/analysis/subscription-jobs")
async def list_analysis_subscription_jobs(limit: int = 100):
    audience = await _resolve_analysis_audience()
    return {
        "jobs": _analysis_store_for_audience(
            audience
        ).list_subscription_jobs(limit=limit)
    }


@app.get("/api/recommendations")
async def list_recommendations(
    ticker: str | None = None,
    horizon: str | None = None,
    current_only: bool = True,
):
    audience = await _resolve_analysis_audience()
    return {
        "recommendations": _analysis_store_for_audience(
            audience
        ).list_recommendations(
            ticker=ticker,
            horizon=horizon,
            current_only=current_only,
        )
    }


@app.get("/api/recommendations/{recommendation_id}")
async def get_recommendation(recommendation_id: str):
    audience = await _resolve_analysis_audience()
    try:
        return _analysis_store_for_audience(audience).get_recommendation(
            recommendation_id
        )
    except (KeyError, ValueError) as error:
        raise HTTPException(404, "Recommendation not found") from error


@app.get("/api/regime/{ticker}")
async def get_regime(
    ticker: str,
    asset_type: str = "stock",
    direction: Literal["BUY", "SELL"] = "BUY",
):
    normalized = ticker.strip().upper()
    await _require_eligible_data(normalized)
    frames = await _fetch_timeframe_frames(normalized)
    market_regime, timeframe_agreement, controls = _regime_analysis(
        asset_type,
        direction,
        frames,
    )
    return {
        "ticker": normalized,
        "direction": direction,
        "market_regime": market_regime,
        "timeframe_agreement": timeframe_agreement,
        "regime_controls": controls,
    }


@app.post("/api/risk-profile", response_model=Optional[RiskProfileResponse])
async def risk_profile(req: AnalyzeRequest):
    await _require_eligible_data(req.ticker)
    df = await fetch_candles_from_service_a(req.ticker)
    if df.empty or len(df) < 201:
        raise HTTPException(400, f"Insufficient data for {req.ticker}")

    profile = evaluate_risk_profile(df, req.ticker, req.available_capital)
    if profile is None:
        return None

    return RiskProfileResponse(
        ticker=profile.ticker,
        is_tanking=profile.is_tanking,
        tanking_reason=profile.tanking_reason,
        win_rate_30d=profile.win_rate_30d,
        risk_reward_ratio=profile.risk_reward_ratio,
        kelly_fraction=profile.kelly_fraction,
        volatility_scalar=profile.volatility_scalar,
        optimal_position_pct=profile.optimal_position_pct,
        optimal_position_usd=profile.optimal_position_usd,
        atr_current=profile.atr_current,
        atr_avg_30=profile.atr_avg_30,
        ema_20=profile.ema_20,
        ema_50=profile.ema_50,
        ema_200=profile.ema_200,
        rsi=profile.rsi,
        current_price=profile.current_price,
        recommend_liquidate=profile.recommend_liquidate,
    )


# --- Phase 1: Scheduled Signal Scanning ---


def _latest_scanner_runs() -> list[tuple[str, ScannerStore, dict[str, object]]]:
    sources = [("manual", _get_scanner_store())]
    sources.extend(_get_schedule_stores().items())
    runs = [
        (name, store, latest)
        for name, store in sources
        if (latest := store.latest_completed()) is not None
    ]
    return sorted(
        runs,
        key=lambda item: str(item[2].get("completed_at") or ""),
        reverse=True,
    )


def _merge_schedule_results(
    results: list[dict[str, object]],
) -> dict[str, object] | None:
    if not results:
        return None
    signals = [
        signal
        for result in results
        for signal in result.get("signals", [])
        if isinstance(signal, dict)
    ]
    signals.sort(
        key=lambda item: (
            -float(item.get("score", 0.0)),
            str(item.get("ticker", "")),
        )
    )
    rejections = [
        rejection
        for result in results
        for rejection in result.get("quality_rejections", [])
        if isinstance(rejection, dict)
    ]
    timestamps = [
        str(result.get("timestamp"))
        for result in results
        if result.get("timestamp")
    ]
    audiences = [
        result.get("_audience")
        for result in results
        if isinstance(result.get("_audience"), dict)
    ]
    merged = {
        "scanned": sum(int(result.get("scanned", 0)) for result in results),
        "signals_found": sum(
            int(result.get("signals_found", 0)) for result in results
        ),
        "notifications_sent": sum(
            int(result.get("notifications_sent", 0)) for result in results
        ),
        "errors": sum(int(result.get("errors", 0)) for result in results),
        "quality_rejected": sum(
            int(result.get("quality_rejected", 0)) for result in results
        ),
        "quality_rejections": rejections,
        "signals": signals,
        "timestamp": max(timestamps) if timestamps else None,
        "schedule": "asset-schedules",
        "asset_types": ["crypto", "stock"],
    }
    if (
        len(audiences) == len(results)
        and all(audience == audiences[0] for audience in audiences)
    ):
        merged["_audience"] = audiences[0]
    return merged


def _scanner_status_payload(
    audience: AnalysisAudience | None = None,
) -> dict[str, object]:
    legacy = (
        _scanner_store_for_audience(audience)
        if audience is not None
        else _get_scanner_store()
    ).status()
    stores = _get_schedule_stores()
    schedule_statuses = {
        name: store.status() for name, store in stores.items()
    }
    include_schedule_results = (
        audience is None or audience == _configured_analysis_audience()
    )
    schedule_results = (
        [
            status["last_scan_result"]
            for status in schedule_statuses.values()
            if isinstance(status.get("last_scan_result"), dict)
        ]
        if include_schedule_results
        else []
    )
    latest_schedule_at = max(
        (
            str(status.get("last_scan_at"))
            for status in schedule_statuses.values()
            if include_schedule_results and status.get("last_scan_at")
        ),
        default="",
    )
    legacy_at = str(legacy.get("last_scan_at") or "")
    if legacy_at > latest_schedule_at and isinstance(
        legacy.get("last_scan_result"), dict
    ):
        latest_result = legacy["last_scan_result"]
    else:
        latest_result = _merge_schedule_results(schedule_results)
    next_times = [
        str(status["next_scan_at"])
        for status in schedule_statuses.values()
        if status.get("next_scan_at")
    ]
    run_counts: dict[str, int] = {}
    counted_statuses = [
        legacy,
        *(
            schedule_statuses.values()
            if include_schedule_results
            else ()
        ),
    ]
    for status in counted_statuses:
        for run_status, count in status.get("runs_by_status", {}).items():
            run_counts[str(run_status)] = (
                run_counts.get(str(run_status), 0) + int(count)
            )
    intervals = [
        int(status["interval_minutes"])
        for status in schedule_statuses.values()
    ]
    return {
        "enabled": any(
            bool(status["enabled"])
            for status in schedule_statuses.values()
        ),
        "interval_minutes": min(intervals),
        "market_hours_only": True,
        "last_scan_at": max(legacy_at, latest_schedule_at) or None,
        "next_scan_at": min(next_times) if next_times else None,
        "last_scan_result": latest_result,
        "total_scans": sum(
            int(status.get("total_scans", 0))
            for status in counted_statuses
        ),
        "total_signals_found": sum(
            int(status.get("total_signals_found", 0))
            for status in counted_statuses
        ),
        "runs_by_status": run_counts,
        "schedules": {
            "equity": {
                **schedule_statuses["equity"],
                "asset_types": ["stock"],
                "calendar": settings.EQUITY_EXCHANGE_CALENDAR,
            },
            "crypto": {
                **schedule_statuses["crypto"],
                "asset_types": ["crypto"],
                "calendar": "24/7",
            },
        },
    }


def _scanner_observability_payload(
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    current = now or datetime.now(timezone.utc)
    sources = {
        "manual": _get_scanner_store(),
        **_get_schedule_stores(),
    }
    schedules = {
        name: store.observability(
            now=current,
            window_minutes=settings.SCANNER_OBSERVABILITY_WINDOW_MINUTES,
            max_attempts=settings.SCANNER_MAX_ATTEMPTS,
        )
        for name, store in sources.items()
    }
    workers = _get_scanner_store().worker_health(
        now=current,
        stale_after_seconds=settings.SCANNER_WORKER_STALE_SECONDS,
    )
    alerts: list[dict[str, object]] = []
    active_workers = [
        worker
        for worker in workers
        if not worker["stale"] and worker["status"] != "stopped"
    ]
    scheduled_enabled = any(
        bool(store.get_config()["enabled"])
        for name, store in sources.items()
        if name != "manual"
    )
    if scheduled_enabled and not active_workers:
        alerts.append(
            {
                "code": "no-active-workers",
                "severity": "critical",
                "message": "Scheduled scanning is enabled but no worker is active.",
            }
        )
    for worker in workers:
        if worker["stale"]:
            alerts.append(
                {
                    "code": "stale-worker",
                    "severity": "critical",
                    "worker_id": worker["worker_id"],
                    "correlation_id": worker["current_run_id"],
                    "message": "Worker heartbeat exceeded the stale threshold.",
                }
            )
    for name, metrics in schedules.items():
        queue = metrics["queue"]
        leases = metrics["leases"]
        throughput = metrics["throughput"]
        duration = metrics["duration_ms"]
        if (
            float(queue["oldest_age_seconds"])
            >= settings.SCANNER_LAG_ALERT_SECONDS
        ):
            alerts.append(
                {
                    "code": "persistent-queue-lag",
                    "severity": "warning",
                    "schedule": name,
                    "correlation_id": queue[
                        "oldest_correlation_id"
                    ],
                    "value_seconds": queue["oldest_age_seconds"],
                    "threshold_seconds": settings.SCANNER_LAG_ALERT_SECONDS,
                    "message": "Oldest queued run exceeds the lag threshold.",
                }
            )
        if int(leases["expired"]) > 0:
            alerts.append(
                {
                    "code": "expired-lease",
                    "severity": "critical",
                    "schedule": name,
                    "count": leases["expired"],
                    "message": "Running work has an expired lease.",
                }
            )
        if int(metrics["dead_jobs"]) > 0:
            alerts.append(
                {
                    "code": "dead-jobs",
                    "severity": "critical",
                    "schedule": name,
                    "count": metrics["dead_jobs"],
                    "message": "Runs exhausted their configured attempts.",
                }
            )
        if (
            int(throughput["failed"]) > 0
            and float(throughput["error_rate_pct"])
            >= settings.SCANNER_ERROR_RATE_ALERT_PCT
        ):
            alerts.append(
                {
                    "code": "persistent-error-rate",
                    "severity": "warning",
                    "schedule": name,
                    "value_pct": throughput["error_rate_pct"],
                    "threshold_pct": settings.SCANNER_ERROR_RATE_ALERT_PCT,
                    "message": "Run error rate exceeds the configured threshold.",
                }
            )
        if (
            duration["p95"] is not None
            and float(duration["p95"])
            >= settings.SCANNER_DURATION_ALERT_SECONDS * 1000
        ):
            alerts.append(
                {
                    "code": "slow-runs",
                    "severity": "warning",
                    "schedule": name,
                    "value_ms": duration["p95"],
                    "threshold_ms": (
                        settings.SCANNER_DURATION_ALERT_SECONDS * 1000
                    ),
                    "message": "P95 run duration exceeds the threshold.",
                }
            )
    aggregate = {
        "queue_depth": sum(
            int(metrics["queue"]["depth"])
            for metrics in schedules.values()
        ),
        "running_leases": sum(
            int(metrics["leases"]["running"])
            for metrics in schedules.values()
        ),
        "dead_jobs": sum(
            int(metrics["dead_jobs"])
            for metrics in schedules.values()
        ),
        "completed_in_window": sum(
            int(metrics["throughput"]["completed"])
            for metrics in schedules.values()
        ),
        "failed_in_window": sum(
            int(metrics["throughput"]["failed"])
            for metrics in schedules.values()
        ),
    }
    return {
        "generated_at": current.isoformat(),
        "status": (
            "critical"
            if any(alert["severity"] == "critical" for alert in alerts)
            else "degraded" if alerts else "healthy"
        ),
        "thresholds": {
            "worker_stale_seconds": settings.SCANNER_WORKER_STALE_SECONDS,
            "lag_alert_seconds": settings.SCANNER_LAG_ALERT_SECONDS,
            "duration_alert_seconds": settings.SCANNER_DURATION_ALERT_SECONDS,
            "error_rate_alert_pct": settings.SCANNER_ERROR_RATE_ALERT_PCT,
            "window_minutes": settings.SCANNER_OBSERVABILITY_WINDOW_MINUTES,
        },
        "aggregate": aggregate,
        "workers": workers,
        "schedules": schedules,
        "alerts": alerts,
    }


@app.post("/api/scan-all")
async def scan_all(
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        min_length=1,
        max_length=200,
    ),
):
    """Run one durable, lease-owned manual scan."""
    audience = await _resolve_analysis_audience("analysis.run")
    store = _scanner_store_for_audience(audience)
    supplied_key = idempotency_key or f"manual:{uuid.uuid4()}"
    key = f"{audience.tenant_id}:{audience.user_key}:{supplied_key}"
    durable_run = store.enqueue_manual(key)
    if durable_run["status"] == "completed":
        result = _public_scan_result(durable_run["result"], audience)
        if result is None:
            raise HTTPException(403, "Scanner result audience mismatch")
        return result
    owner = f"api:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
    claimed = store.claim_run(
        str(durable_run["run_id"]),
        owner,
        lease_seconds=settings.SCANNER_LEASE_SECONDS,
        max_attempts=settings.SCANNER_MAX_ATTEMPTS,
    )
    if claimed is None:
        current = store.get_run(str(durable_run["run_id"]))
        if current["status"] == "completed":
            result = _public_scan_result(current["result"], audience)
            if result is None:
                raise HTTPException(403, "Scanner result audience mismatch")
            return result
        raise HTTPException(
            409,
            {
                "message": "Scan is already owned by another worker",
                "run_id": durable_run["run_id"],
                "status": current["status"],
            },
        )
    try:
        result = await _run_leased_scan(
            store,
            str(claimed["run_id"]),
            owner,
            audience=audience,
        )
        public_result = _public_scan_result(result, audience)
        if public_result is None:
            raise HTTPException(403, "Scanner result audience mismatch")
        return public_result
    except Exception as error:
        try:
            store.fail(
                str(claimed["run_id"]),
                owner,
                str(error),
                retry_seconds=settings.SCANNER_RETRY_SECONDS,
            )
        except RuntimeError:
            logger.warning(
                "Manual scan %s failure was not recorded because its lease "
                "is no longer owned by %s",
                claimed["run_id"],
                owner,
            )
        raise


@app.get("/api/scanner/status")
async def scanner_status():
    """Return current scanner configuration and state."""
    audience = await _resolve_analysis_audience()
    status = _public_scanner_status(
        _scanner_status_payload(audience),
        audience,
    )
    result = status.get("last_scan_result")
    store = _scanner_store_for_audience(audience)
    signals = result.get("signals") if isinstance(result, dict) else None
    if isinstance(signals, list):
        now = datetime.now(timezone.utc)
        for signal in signals:
            if not isinstance(signal, dict):
                continue
            opportunity = signal.get("opportunity")
            if isinstance(opportunity, dict):
                _apply_opportunity_state(opportunity, now, store)
    return status


@app.get("/api/scanner/observability")
async def scanner_observability():
    """Return durable worker health, capacity, and alert metrics."""
    return _scanner_observability_payload()


@app.post("/api/opportunities/{opportunity_id}/action")
async def update_opportunity_action(
    opportunity_id: str,
    request: OpportunityActionRequest,
):
    audience = await _resolve_analysis_audience("analysis.run")
    store = _scanner_store_for_audience(audience)
    latest_runs: list[dict[str, object]] = []
    if audience == _configured_analysis_audience():
        latest_runs = [
            run
            for _name, _run_store, run in _latest_scanner_runs()
            if isinstance(run.get("result"), dict)
        ]
    else:
        latest_manual = store.latest_completed()
        if latest_manual is not None and isinstance(
            latest_manual.get("result"), dict
        ):
            latest_runs = [latest_manual]
    latest_runs.sort(
        key=lambda run: str(run.get("completed_at") or ""),
        reverse=True,
    )
    latest_results = [
        run["result"]
        for run in latest_runs
        if isinstance(run.get("result"), dict)
    ]
    if (
        not latest_results
        and audience == _configured_analysis_audience()
        and isinstance(_scan_state.get("last_scan_result"), dict)
    ):
        latest_results = [_scan_state["last_scan_result"]]
    if not latest_results:
        raise HTTPException(404, "Run a scan before managing opportunities")
    opportunity: dict[str, object] | None = None
    for latest_result in latest_results:
        signals = latest_result.get("signals")
        if not isinstance(signals, list):
            continue
        for signal in signals:
            if not isinstance(signal, dict):
                continue
            candidate = signal.get("opportunity")
            if (
                isinstance(candidate, dict)
                and str(candidate.get("id")) == opportunity_id
            ):
                opportunity = candidate
                break
        if opportunity is not None:
            break
    if opportunity is None:
        raise HTTPException(404, "Opportunity not found in the latest scan")
    if request.action == "approve" and not bool(opportunity.get("eligible", False)):
        raise HTTPException(409, "Ineligible opportunities cannot be approved")

    existing = store.get_action(opportunity_id) or {}
    state = dict(existing)
    if request.action == "approve":
        state.update({"user_decision": "approved", "snoozed_until": None})
    elif request.action == "reject":
        state.update({"user_decision": "rejected", "snoozed_until": None})
    elif request.action == "snooze":
        snoozed_until = datetime.now(timezone.utc) + timedelta(minutes=request.snooze_minutes)
        state.update({
            "user_decision": "snoozed",
            "snoozed_until": snoozed_until.isoformat(),
        })
    else:
        if request.edit is None:
            raise HTTPException(400, "Edit details are required")
        plan = opportunity.get("trade_plan")
        if not isinstance(plan, dict):
            raise HTTPException(409, "This opportunity has no editable trade plan")
        _edit_trade_plan(plan, request.edit)
        state.update({
            "user_decision": "edited",
            "snoozed_until": None,
            "trade_plan": plan,
        })

    store.save_action(
        opportunity_id,
        request.action,
        state,
    )
    opportunity.update(state)
    return opportunity


@app.post("/api/scanner/config")
async def update_scanner_config(config: ScanConfigUpdate):
    """Update scanner configuration at runtime."""
    audience = await _resolve_analysis_audience("operations.execute")
    stores = _get_schedule_stores()
    targets = (
        stores.values()
        if config.schedule == "all"
        else (stores[config.schedule],)
    )
    try:
        for target in targets:
            target.update_config(
                enabled=config.enabled,
                interval_minutes=config.interval_minutes,
            )
        if config.schedule == "all":
            _get_scanner_store().update_config(
                interval_minutes=config.interval_minutes,
                market_hours_only=config.market_hours_only,
            )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    durable = _public_scanner_status(
        _scanner_status_payload(audience),
        audience,
    )
    _scan_state.update(durable)
    return {
        "message": "Scanner config updated",
        "schedule": config.schedule,
        **durable,
    }


# --- Phase 4: Multi-Timeframe Analysis ---

@app.post("/api/analyze/multi-timeframe")
async def analyze_multi_timeframe(req: AnalyzeRequest):
    """Analyze a ticker across daily, 4h, and 1h frames."""
    await _require_eligible_data(req.ticker)
    frames = await _fetch_timeframe_frames(req.ticker, req.timeframes)
    results_by_tf: dict[str, dict[str, object]] = {}
    buy_signals = 0
    sell_signals = 0
    for timeframe in req.timeframes:
        frame = frames.get(timeframe, pd.DataFrame())
        if frame.empty or len(frame) < 201:
            results_by_tf[timeframe] = {
                "status": "insufficient_data",
                "candles": len(frame),
            }
            continue
        result = evaluate_signals(frame, req.available_capital)
        if result is None:
            results_by_tf[timeframe] = {"status": "no_signal", "candles": len(frame)}
            continue
        if result.direction == "BUY":
            buy_signals += 1
        elif result.direction == "SELL":
            sell_signals += 1
        results_by_tf[timeframe] = {
            "direction": result.direction,
            "status": result.status,
            "trigger_price": result.trigger_price,
            "stop_loss": result.stop_loss,
            "target_price": result.target_price,
            "risk_reward": result.risk_reward,
            "rsi_value": result.rsi_value,
            "kelly_pct": result.kelly_pct,
            "reason": result.reason,
            "candles": len(frame),
        }

    consensus_direction: str | None = None
    if buy_signals > sell_signals:
        consensus_direction = "BUY"
    elif sell_signals > buy_signals:
        consensus_direction = "SELL"
    analysis_direction = consensus_direction or "BUY"
    market_regime, timeframe_agreement, controls = _regime_analysis(
        req.asset_type,
        analysis_direction,
        frames,
    )
    return {
        "ticker": req.ticker,
        "asset_type": req.asset_type,
        "timeframes": results_by_tf,
        "confluence_score": timeframe_agreement["score"],
        "consensus_direction": consensus_direction,
        "buy_signals": buy_signals,
        "sell_signals": sell_signals,
        "total_timeframes_analyzed": timeframe_agreement["available_timeframes"],
        "market_regime": market_regime,
        "timeframe_agreement": timeframe_agreement,
        "regime_controls": controls,
    }


# --- Phase 5: Backtesting ---


@app.post("/api/backtest")
async def backtest(req: BacktestRequest):
    """Run and persist a leakage-safe walk-forward validation."""
    ticker = req.ticker.strip().upper()
    await _require_eligible_data(ticker)
    frame = await fetch_candles_from_service_a(ticker)
    period_map = {"6mo": 126, "1y": 252, "2y": 504, "3y": 756}
    if req.period != "max":
        if req.period not in period_map:
            raise HTTPException(400, "period must be one of: 6mo, 1y, 2y, 3y, max")
        frame = frame.tail(period_map[req.period]).reset_index(drop=True)

    benchmark_frames: dict[str, pd.DataFrame] = {}
    for symbol in dict.fromkeys(item.strip().upper() for item in req.benchmark_tickers):
        if not symbol or symbol == ticker:
            continue
        try:
            benchmark = await fetch_candles_from_service_a(symbol)
            if not benchmark.empty:
                benchmark_frames[symbol] = benchmark
        except Exception as error:
            logger.warning(f"Benchmark data unavailable for {symbol}: {error}")

    parameters = [
        StrategyParameters(
            risk_reward_ratio=item.risk_reward_ratio,
            atr_stop_multiplier=item.atr_stop_multiplier,
            volatility_threshold=item.volatility_threshold,
        )
        for item in req.parameter_grid
    ]
    costs = ExecutionCosts(**req.costs.model_dump())
    windows = WindowConfiguration(**req.windows.model_dump())
    thresholds = ValidationThresholds(**req.thresholds.model_dump())
    try:
        result = run_walk_forward_backtest(
            ticker=ticker,
            candles=frame,
            strategy_version=req.strategy_version,
            parameters=parameters,
            costs=costs,
            windows=windows,
            thresholds=thresholds,
            initial_capital=req.available_capital,
            benchmark_frames=benchmark_frames,
            asset_type=req.asset_type,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    store = _get_backtest_store()
    run_id = store.save(
        ticker=ticker,
        strategy_version=req.strategy_version,
        request=req.model_dump(mode="json"),
        result=result,
        input_lineage=_backtest_input_lineage(
            ticker,
            frame,
            benchmark_frames,
        ),
    )
    stored = store.get(run_id)
    if stored is None:
        raise HTTPException(500, "Backtest run could not be persisted")
    return stored


@app.get("/api/backtest/runs")
async def list_backtest_runs(ticker: Optional[str] = None, limit: int = 20):
    if limit < 1 or limit > 100:
        raise HTTPException(400, "limit must be between 1 and 100")
    normalized = ticker.strip().upper() if ticker else None
    return _get_backtest_store().list(normalized, limit)


@app.get("/api/backtest/runs/{run_id}")
async def get_backtest_run(run_id: str):
    result = _get_backtest_store().get(run_id)
    if result is None:
        raise HTTPException(404, "Backtest run not found")
    return result
