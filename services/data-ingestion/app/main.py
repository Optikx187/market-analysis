"""Service A — Data Ingestion Service: price streaming & historical data."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pandas as pd
import yfinance as yf
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.credentials import get_provider_credentials
from app.data_quality import DataQualityReport, assess_data_quality
from app.database import async_session, get_db
from app.fake_market import fake_quote
from app.ingestion import (
    CRYPTO_NAMES,
    candle_count,
    get_binance_symbol,
    get_crypto_name,
    load_candle_lineage,
    load_candles,
    refresh_asset_data,
)
from app.migration_state import validate_schema
from app.service_auth import (
    ServiceBoundaryMiddleware,
    validate_service_auth_configuration,
)
from app.models import (
    Asset,
    AssetType,
    Candle,
    PriceAlert,
    WatchlistEntry,
)
from app.tenant_context import (
    TenantContext,
    require_price_alerts_read,
    require_price_alerts_write,
    require_watchlist_read,
    require_watchlist_write,
)

CRYPTO_NAMES_SET = set(CRYPTO_NAMES.keys())

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_api_call_log: dict[str, str] = {}
_service_start_time: str = datetime.now(timezone.utc).isoformat()

# Connectivity tracking for Issue #12
_connectivity: dict[str, dict] = {
    "binance": {"online": False, "last_checked": None, "last_online": None, "last_offline": None},
    "yahoo": {"online": False, "last_checked": None, "last_online": None, "last_offline": None},
    "alpaca": {"online": False, "last_checked": None, "last_online": None, "last_offline": None},
}
_downtime_log: list[dict] = []


def record_api_success(provider: str) -> None:
    _api_call_log[provider] = datetime.now(timezone.utc).isoformat()


def _update_connectivity(provider: str, is_online: bool) -> None:
    now = datetime.now(timezone.utc).isoformat()
    state = _connectivity.get(provider)
    if not state:
        return
    was_online = state["online"]
    state["last_checked"] = now
    state["online"] = is_online
    if is_online:
        state["last_online"] = now
        if not was_online and state["last_offline"]:
            _downtime_log.append({
                "provider": provider,
                "went_offline": state["last_offline"],
                "came_online": now,
            })
            if len(_downtime_log) > 100:
                _downtime_log.pop(0)
    else:
        if was_online or state["last_offline"] is None:
            state["last_offline"] = now


class AssetCreate(BaseModel):
    ticker: str
    name: str
    asset_type: str


class AssetResponse(BaseModel):
    id: int
    ticker: str
    name: str
    asset_type: str
    is_active: bool
    model_config = {"from_attributes": True}


class SymbolLookupResponse(BaseModel):
    ticker: str
    name: str
    asset_type: str
    recognized: bool


class QuoteResponse(BaseModel):
    ticker: str
    name: str
    asset_type: str
    price: float | None
    change_pct: float | None
    volume: float | None
    updated_at: str


def _watchlist_assets(context: TenantContext):
    return (
        select(Asset)
        .join(
            WatchlistEntry,
            WatchlistEntry.asset_id == Asset.id,
        )
        .where(
            WatchlistEntry.tenant_id == context.tenant_id,
            WatchlistEntry.user_key == context.user_key,
            Asset.is_active == True,
        )
    )


async def _owned_asset(
    db: AsyncSession,
    *,
    ticker: str,
    context: TenantContext,
    lock: bool = False,
) -> tuple[Asset, WatchlistEntry] | None:
    statement = (
        select(Asset, WatchlistEntry)
        .join(
            WatchlistEntry,
            WatchlistEntry.asset_id == Asset.id,
        )
        .where(
            WatchlistEntry.tenant_id == context.tenant_id,
            WatchlistEntry.user_key == context.user_key,
            Asset.ticker == ticker.strip().upper(),
            Asset.is_active == True,
        )
    )
    if lock:
        statement = statement.with_for_update()
    result = await db.execute(statement)
    return result.first()


async def _asset_data_quality(
    db: AsyncSession, asset: Asset, interval: str = "1d",
) -> DataQualityReport:
    candles = await load_candles(db, asset.ticker, interval)
    return assess_data_quality(asset.ticker, asset.asset_type, candles, interval)


async def _all_data_quality(
    db: AsyncSession,
    context: TenantContext,
    interval: str = "1d",
) -> list[DataQualityReport]:
    result = await db.execute(_watchlist_assets(context))
    assets = result.scalars().all()
    if not assets:
        return []
    if settings.MARKET_DATA_STORAGE_BACKEND.strip().lower() == "postgresql":
        reports = []
        for asset in assets:
            frame = await load_candles(db, asset.ticker, interval)
            reports.append(
                assess_data_quality(
                    asset.ticker,
                    asset.asset_type,
                    frame,
                    interval,
                )
            )
        return reports

    rows_by_ticker: dict[str, list[dict[str, object]]] = {
        asset.ticker: [] for asset in assets
    }
    candle_result = await db.execute(
        select(
            Candle.ticker,
            Candle.timestamp,
            Candle.open,
            Candle.high,
            Candle.low,
            Candle.close,
            Candle.volume,
        )
        .where(
            Candle.ticker.in_(rows_by_ticker),
            Candle.interval == interval,
        )
        .order_by(Candle.ticker, Candle.timestamp)
    )
    for row in candle_result.all():
        rows_by_ticker[row.ticker].append({
            "timestamp": row.timestamp,
            "open": row.open,
            "high": row.high,
            "low": row.low,
            "close": row.close,
            "volume": row.volume,
        })
    return [
        assess_data_quality(
            asset.ticker,
            asset.asset_type,
            pd.DataFrame(rows_by_ticker[asset.ticker]),
            interval,
        )
        for asset in assets
    ]


async def _cleanup_ticker_whitespace():
    """Strip leading/trailing whitespace from all ticker symbols in the database."""
    async with async_session() as db:
        result = await db.execute(select(Asset))
        assets = result.scalars().all()
        fixed = 0
        for asset in assets:
            stripped = asset.ticker.strip()
            if stripped != asset.ticker:
                asset.ticker = stripped
                fixed += 1
        if fixed:
            await db.commit()
            logger.info(f"Cleaned whitespace from {fixed} ticker(s)")


async def initial_fetch():
    await _cleanup_ticker_whitespace()
    async with async_session() as db:
        result = await db.execute(select(Asset).where(Asset.is_active == True))
        assets = result.scalars().all()
    for asset in assets:
        try:
            await refresh_asset_data(asset.ticker, asset.asset_type)
        except Exception as e:
            logger.error(f"Failed initial fetch for {asset.ticker}: {e}")


async def _check_provider_health(
    provider: str, url: str, timeout: int = 10, *, any_response_ok: bool = False
) -> bool:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
            if any_response_ok:
                return True
            resp.raise_for_status()
        return True
    except httpx.HTTPStatusError:
        return False
    except Exception:
        return False


async def _health_check_loop():
    """Periodically check external API connectivity and auto-backfill on reconnect."""
    await asyncio.sleep(5)  # initial delay
    if settings.MARKET_DATA_MODE.strip().lower() == "fake":
        for provider in _connectivity:
            _update_connectivity(provider, True)
            record_api_success(provider)
        while True:
            await asyncio.sleep(60)
    first_check = True
    while True:
        try:
            binance_ok = await _check_provider_health(
                "binance", f"{settings.BINANCE_REST_URL.rstrip('/')}/ping",
                any_response_ok=True,
            )
            was_binance_offline = not _connectivity["binance"]["online"]
            _update_connectivity("binance", binance_ok)
            if binance_ok:
                record_api_success("binance")

            yahoo_ok = await _check_provider_health(
                "yahoo",
                f"{settings.YAHOO_CHART_URL.rstrip('/')}/SPY",
                any_response_ok=True,
            )
            was_yahoo_offline = not _connectivity["yahoo"]["online"]
            _update_connectivity("yahoo", yahoo_ok)
            if yahoo_ok:
                record_api_success("yahoo")

            # Alpaca health check (only if configured)
            alpaca_ok = False
            alpaca_credentials = await get_provider_credentials("alpaca")
            if alpaca_credentials.get("ALPACA_API_KEY") and alpaca_credentials.get("ALPACA_API_SECRET"):
                alpaca_ok = await _check_provider_health(
                    "alpaca",
                    f"{settings.ALPACA_TRADING_URL.rstrip('/')}/v2/clock",
                    any_response_ok=True,
                )
                _update_connectivity("alpaca", alpaca_ok)
                if alpaca_ok:
                    record_api_success("alpaca")

            # Auto-backfill on reconnect (skip first check — initial_fetch handles startup)
            if not first_check:
                if (binance_ok and was_binance_offline) or (yahoo_ok and was_yahoo_offline):
                    logger.info("Provider reconnected — triggering data backfill")
                    asyncio.create_task(_backfill_all_assets())
            first_check = False

        except Exception as e:
            logger.error(f"Health check error: {e}")
        await asyncio.sleep(60)  # check every 60 seconds


async def _backfill_all_assets():
    """Re-fetch historical data for all active assets after a connectivity restore."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Asset).where(Asset.is_active == True))
            assets = result.scalars().all()
        for asset in assets:
            try:
                await refresh_asset_data(asset.ticker, asset.asset_type)
                logger.info(f"Backfilled data for {asset.ticker}")
            except Exception as e:
                logger.warning(f"Backfill failed for {asset.ticker}: {e}")
    except Exception as e:
        logger.error(f"Backfill error: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_service_auth_configuration(
        mode=settings.INTERNAL_SERVICE_AUTH_MODE,
        deployment_profile=settings.DEPLOYMENT_PROFILE,
        allowed_callers=settings.internal_allowed_callers,
    )
    await validate_schema()
    asyncio.create_task(initial_fetch())
    asyncio.create_task(_health_check_loop())
    yield


app = FastAPI(title="Data Ingestion Service", version="2.0.0", lifespan=lifespan)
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


@app.get("/health")
async def health():
    return {"status": "healthy", "service": "data-ingestion"}


@app.get("/api/assets", response_model=list[AssetResponse])
async def list_assets(
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(_watchlist_assets(context).order_by(Asset.ticker))
    return result.scalars().all()


@app.post("/api/assets", response_model=AssetResponse)
async def add_asset(
    payload: AssetCreate,
    context: TenantContext = Depends(require_watchlist_write),
    db: AsyncSession = Depends(get_db),
):
    ticker = payload.ticker.strip().upper()
    existing = await db.execute(
        select(Asset).where(Asset.ticker == ticker).with_for_update(),
    )
    asset = existing.scalar_one_or_none()
    needs_refresh = asset is None
    if asset is None:
        asset_type = (
            AssetType.CRYPTO
            if payload.asset_type.lower() == "crypto"
            else AssetType.STOCK
        )
        asset = Asset(
            ticker=ticker,
            name=payload.name.strip(),
            asset_type=asset_type,
        )
        db.add(asset)
        await db.flush()
    else:
        owned = await db.execute(
            select(WatchlistEntry.id).where(
                WatchlistEntry.tenant_id == context.tenant_id,
                WatchlistEntry.user_key == context.user_key,
                WatchlistEntry.asset_id == asset.id,
            )
        )
        if owned.scalar_one_or_none() is not None:
            raise HTTPException(400, "Asset already exists")
        needs_refresh = not asset.is_active
        asset.is_active = True
    db.add(
        WatchlistEntry(
            tenant_id=context.tenant_id,
            user_key=context.user_key,
            asset_id=asset.id,
        )
    )
    await db.commit()
    await db.refresh(asset)
    if needs_refresh:
        asyncio.create_task(
            refresh_asset_data(asset.ticker, asset.asset_type)
        )
    return asset


class AssetImportItem(BaseModel):
    ticker: str
    name: str
    asset_type: str


@app.get("/api/assets/export")
async def export_assets(
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    """Export all active assets as a JSON list."""
    result = await db.execute(_watchlist_assets(context).order_by(Asset.ticker))
    assets = result.scalars().all()
    return [{"ticker": a.ticker, "name": a.name, "asset_type": a.asset_type} for a in assets]


@app.post("/api/assets/import")
async def import_assets(
    items: list[AssetImportItem],
    context: TenantContext = Depends(require_watchlist_write),
    db: AsyncSession = Depends(get_db),
):
    """Bulk-import assets. Skips duplicates and reactivates soft-deleted tickers."""
    added = []
    skipped = []
    reactivated = []
    refresh_tickers = []
    for item in items:
        t = item.ticker.strip().upper()
        classification = "added"
        existing = await db.execute(select(Asset).where(Asset.ticker == t))
        asset = existing.scalar_one_or_none()
        if asset is None:
            asset_type = (
                AssetType.CRYPTO
                if item.asset_type.lower() == "crypto"
                else AssetType.STOCK
            )
            asset = Asset(ticker=t, name=item.name, asset_type=asset_type)
            db.add(asset)
            await db.flush()
            refresh_tickers.append(t)
        else:
            owned = await db.execute(
                select(WatchlistEntry.id).where(
                    WatchlistEntry.tenant_id == context.tenant_id,
                    WatchlistEntry.user_key == context.user_key,
                    WatchlistEntry.asset_id == asset.id,
                )
            )
            if owned.scalar_one_or_none() is not None:
                skipped.append(t)
                continue
            if not asset.is_active:
                asset.is_active = True
                asset.name = item.name
                classification = "reactivated"
                refresh_tickers.append(t)
        db.add(
            WatchlistEntry(
                tenant_id=context.tenant_id,
                user_key=context.user_key,
                asset_id=asset.id,
            )
        )
        if classification == "reactivated":
            reactivated.append(t)
        else:
            added.append(t)
    await db.commit()
    # Trigger background data refresh for new/reactivated assets
    for t in refresh_tickers:
        r = await db.execute(select(Asset).where(Asset.ticker == t))
        a = r.scalar_one_or_none()
        if a:
            asyncio.create_task(refresh_asset_data(a.ticker, a.asset_type))
    return {"added": added, "reactivated": reactivated, "skipped": skipped, "total_imported": len(added) + len(reactivated)}


@app.get("/api/assets/candle-counts")
async def get_all_candle_counts(
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    """Return candle counts for all active assets in a single request."""
    result = await db.execute(_watchlist_assets(context))
    assets = result.scalars().all()
    counts: dict[str, int] = {}
    for asset in assets:
        counts[asset.ticker] = await candle_count(db, asset.ticker, "1d")
    return counts


@app.get("/api/data-quality")
async def get_all_data_quality(
    interval: str = "1d",
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    reports = await _all_data_quality(db, context, interval)
    return {report.ticker: report.to_dict() for report in reports}


@app.get("/api/data-quality/{ticker}")
async def get_data_quality(
    ticker: str,
    interval: str = "1d",
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    owned = await _owned_asset(
        db,
        ticker=ticker,
        context=context,
    )
    if owned is None:
        raise HTTPException(404, "Asset not found")
    asset, _ = owned
    return (await _asset_data_quality(db, asset, interval)).to_dict()


@app.post("/api/assets/refresh-all")
async def refresh_all_assets(
    context: TenantContext = Depends(require_watchlist_write),
    db: AsyncSession = Depends(get_db),
):
    """Refresh historical data for all active assets."""
    result = await db.execute(_watchlist_assets(context))
    assets = result.scalars().all()
    results: dict[str, dict] = {}
    for asset in assets:
        try:
            refresh = await refresh_asset_data(
                asset.ticker,
                asset.asset_type,
            )
            df = await load_candles(db, asset.ticker, "1d")
            results[asset.ticker] = {
                **refresh,
                "candles": len(df),
            }
        except Exception as e:
            results[asset.ticker] = {"status": "error", "error": str(e)}
    return {
        "refreshed": len(
            [
                refresh
                for refresh in results.values()
                if refresh["status"] in {"success", "partial"}
            ]
        ),
        "total": len(assets),
        "details": results,
    }


@app.delete("/api/assets/{ticker}")
async def remove_asset(
    ticker: str,
    context: TenantContext = Depends(require_watchlist_write),
    db: AsyncSession = Depends(get_db),
):
    owned = await _owned_asset(
        db,
        ticker=ticker,
        context=context,
        lock=True,
    )
    if owned is None:
        raise HTTPException(404, "Asset not found")
    asset, entry = owned
    await db.delete(entry)
    await db.flush()
    remaining = await db.execute(
        select(WatchlistEntry.id)
        .where(WatchlistEntry.asset_id == asset.id)
        .limit(1)
    )
    if remaining.scalar_one_or_none() is None:
        asset.is_active = False
    await db.commit()
    return {"status": "removed", "ticker": ticker.strip().upper()}


@app.post("/api/assets/{ticker}/refresh")
async def refresh_asset(
    ticker: str,
    context: TenantContext = Depends(require_watchlist_write),
    db: AsyncSession = Depends(get_db),
):
    """Manually refresh historical data for an asset."""
    owned = await _owned_asset(db, ticker=ticker, context=context)
    if owned is None:
        raise HTTPException(404, "Asset not found")
    asset, _ = owned
    if not asset.is_active:
        raise HTTPException(400, "Asset is not active")

    try:
        refresh = await refresh_asset_data(
            asset.ticker,
            asset.asset_type,
        )
        if refresh["status"] == "failed":
            raise HTTPException(502, "Every provider refresh interval failed")
        # Check how many candles were stored
        df = await load_candles(db, asset.ticker, "1d")
        return {
            **refresh,
            "ticker": ticker.strip().upper(),
            "candles": len(df),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to refresh data: {str(e)}")


@app.get("/api/candles/{ticker}")
async def get_candles(
    ticker: str, interval: str = "1d", db: AsyncSession = Depends(get_db),
):
    df = await load_candles(db, ticker.strip().upper(), interval)
    if df.empty:
        return []
    records = df.to_dict(orient="records")
    for r in records:
        if hasattr(r["timestamp"], "isoformat"):
            r["timestamp"] = r["timestamp"].isoformat()
    return records


@app.get("/api/candles/{ticker}/lineage")
async def get_candle_lineage(
    ticker: str,
    interval: str = "1d",
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
):
    if interval not in {"1d", "4h", "1h"}:
        raise HTTPException(400, "interval must be one of: 1d, 4h, 1h")
    if limit < 1 or limit > 1000:
        raise HTTPException(400, "limit must be between 1 and 1000")
    return await load_candle_lineage(
        db,
        ticker.strip().upper(),
        interval,
        limit,
    )


@app.get("/api/symbols/lookup/{ticker}", response_model=SymbolLookupResponse)
async def lookup_symbol(ticker: str, asset_type: str = "stock"):
    ticker = ticker.strip().upper()
    if settings.MARKET_DATA_MODE.strip().lower() == "fake":
        normalized_type = "crypto" if asset_type.lower() == "crypto" else "stock"
        quote = fake_quote(ticker, AssetType(normalized_type))
        return SymbolLookupResponse(
            ticker=ticker,
            name=str(quote["name"]),
            asset_type=normalized_type,
            recognized=True,
        )
    if asset_type.lower() == "crypto":
        symbol = get_binance_symbol(ticker)
        crypto_name = get_crypto_name(ticker)
        is_known = ticker in CRYPTO_NAMES_SET
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{settings.BINANCE_REST_URL.rstrip('/')}/ticker/price",
                    params={"symbol": symbol},
                )
                resp.raise_for_status()
            record_api_success("binance")
            return SymbolLookupResponse(ticker=ticker, name=crypto_name, asset_type="crypto", recognized=True)
        except Exception:
            # Known crypto tickers are recognized even without Binance validation
            return SymbolLookupResponse(ticker=ticker, name=crypto_name, asset_type="crypto", recognized=is_known)
    has_market_data = False
    try:
        fi = yf.Ticker(ticker).fast_info
        has_market_data = fi is not None and hasattr(fi, "last_price") and fi.last_price is not None and fi.last_price > 0
    except Exception:
        has_market_data = False
    name = ticker
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        name = (
            info.get("shortName")
            or info.get("longName")
            or info.get("displayName")
            or ticker
        )
    except Exception:
        pass
    recognized = has_market_data
    if recognized:
        record_api_success("yahoo")
    return SymbolLookupResponse(ticker=ticker, name=name, asset_type="stock", recognized=recognized)


async def _alpaca_stock_quote(ticker: str) -> QuoteResponse | None:
    """Try to get a stock quote from Alpaca. Returns None if unconfigured or fails."""
    credentials = await get_provider_credentials("alpaca")
    api_key = credentials.get("ALPACA_API_KEY")
    api_secret = credentials.get("ALPACA_API_SECRET")
    if not api_key or not api_secret:
        return None
    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
    }
    now = datetime.now(timezone.utc).isoformat()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            snap_resp = await client.get(
                f"{settings.ALPACA_DATA_URL.rstrip('/')}/stocks/{ticker}/snapshot",
                headers=headers,
            )
            snap_resp.raise_for_status()
            snap = snap_resp.json()
        trade = snap.get("latestTrade") or {}
        prev_bar = snap.get("prevDailyBar") or {}
        daily_bar = snap.get("dailyBar") or {}
        price = trade.get("p")
        trade_timestamp = trade.get("t")
        observed_at = trade_timestamp if isinstance(trade_timestamp, str) else now
        prev_close = prev_bar.get("c")
        volume = daily_bar.get("v")
        change_pct = round(((price - prev_close) / prev_close) * 100, 2) if price and prev_close else None
        record_api_success("alpaca")
        return QuoteResponse(
            ticker=ticker, name=ticker, asset_type="stock",
            price=float(price) if price else None,
            change_pct=change_pct,
            volume=float(volume) if volume else None,
            updated_at=observed_at,
        )
    except Exception as e:
        logger.debug(f"Alpaca quote failed for {ticker}: {e}")
        return None


@app.get("/api/quotes/{ticker}", response_model=QuoteResponse)
async def get_quote(ticker: str, asset_type: str = "stock"):
    ticker = ticker.strip().upper()
    if settings.MARKET_DATA_MODE.strip().lower() == "fake":
        normalized_type = AssetType.CRYPTO if asset_type.lower() == "crypto" else AssetType.STOCK
        return QuoteResponse(**fake_quote(ticker, normalized_type))
    now = datetime.now(timezone.utc).isoformat()
    if asset_type.lower() == "crypto":
        symbol = get_binance_symbol(ticker)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{settings.BINANCE_REST_URL.rstrip('/')}/ticker/24hr",
                    params={"symbol": symbol},
                )
                resp.raise_for_status()
                data = resp.json()
            record_api_success("binance")
            close_time = data.get("closeTime")
            observed_at = (
                datetime.fromtimestamp(float(close_time) / 1000, timezone.utc).isoformat()
                if close_time is not None
                else now
            )
            return QuoteResponse(
                ticker=ticker,
                name=get_crypto_name(ticker),
                asset_type="crypto",
                price=float(data.get("lastPrice")) if data.get("lastPrice") else None,
                change_pct=float(data.get("priceChangePercent")) if data.get("priceChangePercent") else None,
                volume=float(data.get("volume")) if data.get("volume") else None,
                updated_at=observed_at,
            )
        except Exception as e:
            logger.warning(f"Binance quote failed for {ticker}, falling back to yfinance: {e}")
        # Fallback: yfinance for crypto
        yf_ticker = f"{ticker}-USD" if not ticker.endswith("-USD") else ticker
        try:
            info = yf.Ticker(yf_ticker).fast_info
            try:
                last = info.last_price
            except Exception:
                last = None
            try:
                previous = info.previous_close
            except Exception:
                previous = None
            try:
                volume = info.last_volume
            except Exception:
                volume = None
            change_pct = round(((last - previous) / previous) * 100, 2) if last and previous else None
            record_api_success("yahoo")
            return QuoteResponse(
                ticker=ticker,
                name=get_crypto_name(ticker),
                asset_type="crypto",
                price=float(last) if last else None,
                change_pct=change_pct,
                volume=float(volume) if volume else None,
                updated_at=now,
            )
        except Exception as e:
            logger.warning(f"yfinance quote also failed for {ticker}: {e}")
            return QuoteResponse(
                ticker=ticker, name=get_crypto_name(ticker), asset_type="crypto",
                price=None, change_pct=None, volume=None, updated_at=now,
            )
    # Stocks: try Alpaca first, then Yahoo
    alpaca_quote = await _alpaca_stock_quote(ticker)
    if alpaca_quote:
        return alpaca_quote
    try:
        info = yf.Ticker(ticker).fast_info
        if info:
            record_api_success("yahoo")
        try:
            last = info.last_price
        except Exception:
            last = None
        try:
            previous = info.previous_close
        except Exception:
            previous = None
        try:
            volume = info.last_volume
        except Exception:
            volume = None
        change_pct = ((last - previous) / previous * 100) if last and previous else None
    except Exception as e:
        logger.warning(f"yfinance quote failed for {ticker}: {e}")
        last = None
        previous = None
        volume = None
        change_pct = None
    name = ticker
    try:
        name = yf.Ticker(ticker).info.get("shortName") or ticker
    except Exception:
        pass
    return QuoteResponse(
        ticker=ticker,
        name=name,
        asset_type="stock",
        price=float(last) if last else None,
        change_pct=round(change_pct, 2) if change_pct is not None else None,
        volume=float(volume) if volume else None,
        updated_at=now,
    )


@app.get("/api/status")
async def system_status(
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    """Return service uptime, connectivity, and aggregate data quality."""
    reports = await _all_data_quality(db, context)
    blocked = sum(not report.is_eligible for report in reports)
    warnings = sum(report.status == "warning" for report in reports)
    return {
        "service": "data-ingestion",
        "deployment_profile": settings.DEPLOYMENT_PROFILE,
        "market_data_mode": settings.MARKET_DATA_MODE,
        "started_at": _service_start_time,
        "current_time": datetime.now(timezone.utc).isoformat(),
        "last_api_calls": _api_call_log,
        "connectivity": _connectivity,
        "data_quality": {
            "total": len(reports),
            "healthy": len(reports) - blocked - warnings,
            "warnings": warnings,
            "blocked": blocked,
        },
        "downtime_log": _downtime_log[-10:],
    }


@app.get("/api/settings/credentials")
async def credential_status():
    """Return which credential groups are configured (without exposing values)."""
    if settings.MARKET_DATA_MODE.strip().lower() == "fake":
        return {"binance": True, "alpaca": True, "mode": "fake"}
    binance = await get_provider_credentials("binance")
    alpaca = await get_provider_credentials("alpaca")
    return {
        "binance": bool(binance.get("BINANCE_API_KEY") and binance.get("BINANCE_API_SECRET")),
        "alpaca": bool(alpaca.get("ALPACA_API_KEY") and alpaca.get("ALPACA_API_SECRET")),
    }


@app.post("/api/data/refresh/{ticker}")
async def refresh_data(
    ticker: str,
    context: TenantContext = Depends(require_watchlist_write),
    db: AsyncSession = Depends(get_db),
):
    owned = await _owned_asset(db, ticker=ticker, context=context)
    if owned is None:
        raise HTTPException(404, "Asset not found")
    asset, _ = owned
    refresh = await refresh_asset_data(asset.ticker, asset.asset_type)
    if refresh["status"] == "failed":
        raise HTTPException(502, "Every provider refresh interval failed")
    return refresh


# --- Phase 3: Price Alerts ---

class PriceAlertCreate(BaseModel):
    ticker: str
    condition: str  # "above" or "below"
    threshold: float


class PriceAlertResponse(BaseModel):
    id: int
    ticker: str
    condition: str
    threshold: float
    triggered: bool
    created_at: str | None
    triggered_at: str | None
    model_config = {"from_attributes": True}


@app.get("/api/price-alerts/check")
async def check_price_alerts(
    context: TenantContext = Depends(require_price_alerts_write),
    db: AsyncSession = Depends(get_db),
):
    """Check all active price alerts against current prices and trigger if met."""
    result = await db.execute(
        select(PriceAlert).where(
            PriceAlert.tenant_id == context.tenant_id,
            PriceAlert.user_key == context.user_key,
            PriceAlert.triggered == False,
        )
    )
    alerts = result.scalars().all()
    triggered_alerts = []
    for alert in alerts:
        try:
            asset_result = await db.execute(
                select(Asset.asset_type).where(Asset.ticker == alert.ticker)
            )
            asset_type = asset_result.scalar_one_or_none()
            if asset_type:
                quote_asset_type = asset_type.value
            elif alert.ticker in CRYPTO_NAMES_SET:
                quote_asset_type = "crypto"
            else:
                quote_asset_type = "stock"
            quote = await get_quote(alert.ticker, asset_type=quote_asset_type)
            price = quote.price
            if price is None:
                continue
            should_trigger = (
                (alert.condition == "above" and price >= alert.threshold) or
                (alert.condition == "below" and price <= alert.threshold)
            )
            if should_trigger:
                alert.triggered = True
                alert.triggered_at = datetime.now(timezone.utc)
                triggered_alerts.append({
                    "id": alert.id,
                    "ticker": alert.ticker,
                    "condition": alert.condition,
                    "threshold": alert.threshold,
                    "current_price": price,
                })
        except Exception as e:
            logger.warning(f"Price alert check failed for {alert.ticker}: {e}")
    if triggered_alerts:
        await db.commit()
    return {"checked": len(alerts), "triggered": triggered_alerts}


@app.post("/api/price-alerts")
async def create_price_alert(
    payload: PriceAlertCreate,
    context: TenantContext = Depends(require_price_alerts_write),
    db: AsyncSession = Depends(get_db),
):
    """Create a new price alert."""
    condition = payload.condition.lower()
    if condition not in ("above", "below"):
        raise HTTPException(400, "Condition must be 'above' or 'below'")
    alert = PriceAlert(
        tenant_id=context.tenant_id,
        user_key=context.user_key,
        ticker=payload.ticker.strip().upper(),
        condition=condition,
        threshold=payload.threshold,
    )
    db.add(alert)
    await db.commit()
    await db.refresh(alert)
    return {
        "id": alert.id,
        "ticker": alert.ticker,
        "condition": alert.condition,
        "threshold": alert.threshold,
        "triggered": alert.triggered,
        "created_at": alert.created_at.isoformat() if alert.created_at else None,
        "triggered_at": None,
    }


@app.get("/api/price-alerts")
async def list_price_alerts(
    context: TenantContext = Depends(require_price_alerts_read),
    db: AsyncSession = Depends(get_db),
):
    """List all price alerts (active and triggered)."""
    result = await db.execute(
        select(PriceAlert)
        .where(
            PriceAlert.tenant_id == context.tenant_id,
            PriceAlert.user_key == context.user_key,
        )
        .order_by(PriceAlert.created_at.desc())
    )
    alerts = result.scalars().all()
    return [
        {
            "id": a.id,
            "ticker": a.ticker,
            "condition": a.condition,
            "threshold": a.threshold,
            "triggered": a.triggered,
            "created_at": a.created_at.isoformat() if a.created_at else None,
            "triggered_at": a.triggered_at.isoformat() if a.triggered_at else None,
        }
        for a in alerts
    ]


@app.delete("/api/price-alerts/{alert_id}")
async def delete_price_alert(
    alert_id: int,
    context: TenantContext = Depends(require_price_alerts_write),
    db: AsyncSession = Depends(get_db),
):
    """Delete a price alert."""
    result = await db.execute(
        select(PriceAlert).where(
            PriceAlert.id == alert_id,
            PriceAlert.tenant_id == context.tenant_id,
            PriceAlert.user_key == context.user_key,
        )
    )
    alert = result.scalar_one_or_none()
    if not alert:
        raise HTTPException(404, "Price alert not found")
    await db.delete(alert)
    await db.commit()
    return {"status": "deleted", "id": alert_id}


# --- Phase 6: Earnings Calendar ---

_earnings_cache: dict[str, dict] = {}
_earnings_cache_time: dict[str, str] = {}


@app.get("/api/earnings/{ticker}")
async def get_earnings(ticker: str):
    """Get earnings calendar data for a ticker."""
    ticker = ticker.strip().upper()
    if settings.MARKET_DATA_MODE.strip().lower() == "fake":
        return {
            "ticker": ticker,
            "has_earnings": False,
            "next_earnings_date": None,
            "earnings": None,
        }
    cached_time = _earnings_cache_time.get(ticker)
    if cached_time:
        cache_age = (datetime.now(timezone.utc) - datetime.fromisoformat(cached_time)).total_seconds()
        if cache_age < 86400:  # 24h cache
            return _earnings_cache[ticker]

    try:
        t = yf.Ticker(ticker)
        cal = t.calendar
        if cal is None or (isinstance(cal, dict) and not cal):
            return {"ticker": ticker, "has_earnings": False, "next_earnings_date": None, "earnings": None}

        earnings_data = {}
        if isinstance(cal, dict):
            earnings_data = cal
        elif hasattr(cal, "to_dict"):
            earnings_data = cal.to_dict()

        next_date = None
        if "Earnings Date" in earnings_data:
            dates = earnings_data["Earnings Date"]
            if isinstance(dates, list) and dates:
                next_date = str(dates[0])
            elif isinstance(dates, dict):
                first = list(dates.values())[0] if dates else None
                next_date = str(first) if first else None
            else:
                next_date = str(dates) if dates else None

        result = {
            "ticker": ticker,
            "has_earnings": next_date is not None,
            "next_earnings_date": next_date,
            "earnings": earnings_data,
        }
        _earnings_cache[ticker] = result
        _earnings_cache_time[ticker] = datetime.now(timezone.utc).isoformat()
        return result
    except Exception as e:
        logger.warning(f"Earnings lookup failed for {ticker}: {e}")
        return {"ticker": ticker, "has_earnings": False, "next_earnings_date": None, "earnings": None}


@app.get("/api/earnings/upcoming/all")
async def get_upcoming_earnings(
    context: TenantContext = Depends(require_watchlist_read),
    db: AsyncSession = Depends(get_db),
):
    """Get earnings dates for all watchlist tickers within the next 14 days."""
    if settings.MARKET_DATA_MODE.strip().lower() == "fake":
        result = await db.execute(_watchlist_assets(context))
        return {"upcoming": [], "checked": len(result.scalars().all())}
    result = await db.execute(_watchlist_assets(context))
    assets = result.scalars().all()
    upcoming = []
    now = datetime.now(timezone.utc)
    for asset in assets:
        try:
            t = yf.Ticker(asset.ticker)
            cal = t.calendar
            if cal is None:
                continue
            earnings_data = cal if isinstance(cal, dict) else (cal.to_dict() if hasattr(cal, "to_dict") else {})
            if "Earnings Date" not in earnings_data:
                continue
            dates = earnings_data["Earnings Date"]
            next_date_str = None
            if isinstance(dates, list) and dates:
                next_date_str = str(dates[0])
            elif isinstance(dates, dict) and dates:
                next_date_str = str(list(dates.values())[0])
            elif dates:
                next_date_str = str(dates)
            if not next_date_str:
                continue
            try:
                from dateutil.parser import parse as dateparse
                next_date = dateparse(next_date_str)
                if next_date.tzinfo is None:
                    next_date = next_date.replace(tzinfo=timezone.utc)
                days_until = (next_date - now).days
                if 0 <= days_until <= 14:
                    upcoming.append({
                        "ticker": asset.ticker,
                        "name": asset.name,
                        "earnings_date": next_date_str,
                        "days_until": days_until,
                    })
            except Exception:
                continue
        except Exception:
            continue
    upcoming.sort(key=lambda x: x["days_until"])
    return {"upcoming": upcoming, "checked": len(assets)}
