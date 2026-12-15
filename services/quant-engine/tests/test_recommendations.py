from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError

from app.analysis_modules import (
    AnalysisContext,
    AnalysisRunRequest,
    CurrentSignalAnalysisModule,
    CurrentSignalAnalysisModuleV110,
    _recommendation_draft,
    _recommendation_policy,
    default_analysis_registry,
)
from app.analysis_store import AnalysisStore
from app.config import settings

SERVICE_ROOT = Path(__file__).resolve().parents[1]


def migrated_store(
    tmp_path: Path,
    *,
    user_key: str = "recommendation-tester",
) -> AnalysisStore:
    database = tmp_path / "recommendations.db"
    if not database.exists():
        original = settings.BACKTEST_DATABASE_PATH
        settings.BACKTEST_DATABASE_PATH = str(database)
        try:
            command.upgrade(
                Config(str(SERVICE_ROOT / "alembic.ini")),
                "head",
            )
        finally:
            settings.BACKTEST_DATABASE_PATH = original
    return AnalysisStore(str(database), user_key=user_key)


def frame() -> pd.DataFrame:
    values = pd.Series(range(360), dtype=float)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2025-01-01",
                periods=360,
                freq="D",
                tz="UTC",
            ),
            "open": 100 + values,
            "high": 102 + values,
            "low": 99 + values,
            "close": 101 + values,
            "volume": 100_000 + values,
        }
    )


def context(
    *,
    asset_type: str,
    horizon: str,
    generated_at: datetime,
) -> AnalysisContext:
    frames = {"1d": frame(), "4h": frame(), "1h": frame()}
    return AnalysisContext(
        request=AnalysisRunRequest(
            ticker="BTC" if asset_type == "crypto" else "AAPL",
            asset_type=asset_type,
            horizon=horizon,
        ),
        frames=frames,
        quality={
            "status": "healthy",
            "is_eligible": True,
            "candle_count": len(frames["1d"]),
        },
        generated_at=generated_at,
    )


def test_current_strategy_adapter_preserves_signal_output_for_all_horizons() -> None:
    generated_at = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
    legacy_context = context(
        asset_type="stock",
        horizon="short-term",
        generated_at=generated_at,
    )
    legacy = CurrentSignalAnalysisModule().run(legacy_context)
    adapter = CurrentSignalAnalysisModuleV110()

    for horizon in ("intraday", "swing", "long-term"):
        adapted = adapter.run(
            context(
                asset_type="stock",
                horizon=horizon,
                generated_at=generated_at,
            )
        )
        assert adapted.output == legacy.output
        assert adapted.recommendation is not None
        assert adapted.recommendation.strategy_version == "ema-rsi-atr-v1"
        assert adapted.normalized_event.module_version == "1.1.0"
        assert adapted.normalized_event.horizon == horizon


def test_equity_and_crypto_horizon_assumptions_are_distinct() -> None:
    generated_at = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
    module = CurrentSignalAnalysisModuleV110()
    records = {
        (asset_type, horizon): module.run(
            context(
                asset_type=asset_type,
                horizon=horizon,
                generated_at=generated_at,
            )
        ).recommendation
        for asset_type in ("stock", "crypto")
        for horizon in ("intraday", "swing", "long-term")
    }

    assert all(record is not None for record in records.values())
    assert records[("stock", "intraday")].expires_at == (
        generated_at + timedelta(hours=6)
    )
    assert records[("crypto", "intraday")].expires_at == (
        generated_at + timedelta(hours=12)
    )
    assert records[("stock", "swing")].assumptions.market_calendar == (
        "XNYS regular trading sessions"
    )
    assert records[("crypto", "swing")].assumptions.market_calendar == (
        "24/7 crypto market"
    )
    assert (
        records[("stock", "intraday")]
        .assumptions.estimated_round_trip_cost_bps
        < records[("crypto", "intraday")]
        .assumptions.estimated_round_trip_cost_bps
    )
    assert (
        records[("stock", "intraday")]
        .assumptions.minimum_median_dollar_volume
        < records[("stock", "long-term")]
        .assumptions.minimum_median_dollar_volume
    )
    assert (
        records[("stock", "intraday")].time_stop
        != records[("stock", "long-term")].time_stop
    )


def test_equity_intraday_recommendation_expires_at_session_close() -> None:
    generated_at = datetime(2026, 1, 2, 20, tzinfo=timezone.utc)
    result = CurrentSignalAnalysisModuleV110().run(
        context(
            asset_type="stock",
            horizon="intraday",
            generated_at=generated_at,
        )
    )

    assert result.recommendation is not None
    assert result.recommendation.expires_at == datetime(
        2026,
        1,
        2,
        21,
        tzinfo=timezone.utc,
    )
    assert (
        result.normalized_event.expires_at
        == result.recommendation.expires_at
    )


@pytest.mark.parametrize(
    ("direction", "stop_loss"),
    [("BUY", 99.95), ("SELL", 100.05)],
)
def test_actionable_entry_zone_stays_inside_stop(
    direction: str,
    stop_loss: float,
) -> None:
    generated_at = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
    analysis_context = context(
        asset_type="stock",
        horizon="swing",
        generated_at=generated_at,
    )
    recommendation = _recommendation_draft(
        analysis_context,
        {
            "signal": {
                "direction": direction,
                "suppressed": False,
                "trigger_price": 100.0,
                "atr_value": 10.0,
                "stop_loss": stop_loss,
                "target_price": 110.0 if direction == "BUY" else 90.0,
                "reason": "Deterministic boundary fixture",
            }
        },
        expires_at=generated_at + timedelta(days=3),
        policy=_recommendation_policy("stock", "swing"),
    )

    assert recommendation.entry_zone is not None
    if direction == "BUY":
        assert recommendation.entry_zone["low"] > stop_loss
    else:
        assert recommendation.entry_zone["high"] < stop_loss


def test_recommendations_are_immutable_scoped_and_project_current_state(
    tmp_path: Path,
) -> None:
    store = migrated_store(tmp_path)
    registry = default_analysis_registry()
    store.sync_registry(registry)
    module = registry.get("current-signal-analysis")
    assert module.definition.module_version == "1.1.0"
    generated_at = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)

    first_context = context(
        asset_type="stock",
        horizon="intraday",
        generated_at=generated_at,
    )
    first = store.save_run(
        module.definition,
        first_context.request,
        module.run(first_context),
        started_at=generated_at,
        completed_at=generated_at + timedelta(seconds=1),
    )["recommendation_record"]
    second_context = context(
        asset_type="stock",
        horizon="intraday",
        generated_at=generated_at + timedelta(hours=1),
    )
    second = store.save_run(
        module.definition,
        second_context.request,
        module.run(second_context),
        started_at=generated_at + timedelta(hours=1),
        completed_at=generated_at + timedelta(hours=1, seconds=1),
    )["recommendation_record"]

    history = store.list_recommendations(
        ticker="AAPL",
        horizon="intraday",
        now=generated_at + timedelta(hours=2),
    )
    assert [item["lifecycle_status"] for item in history] == [
        "current",
        "superseded",
    ]
    assert history[1]["superseded_by"] == second["recommendation_id"]
    assert store.list_recommendations(
        current_only=True,
        now=generated_at + timedelta(hours=2),
    ) == [history[0]]
    expired = store.get_recommendation(
        second["recommendation_id"],
        now=generated_at + timedelta(hours=7),
    )
    assert expired["lifecycle_status"] == "expired"
    assert first["audience"]["user_key"] == "recommendation-tester"
    assert first["lineage"]["frames"]
    assert len(first["record_sha256"]) == 64

    other_user = migrated_store(tmp_path, user_key="other-user")
    with pytest.raises(KeyError):
        other_user.get_recommendation(first["recommendation_id"])
    assert other_user.list_recommendations() == []

    with pytest.raises(DatabaseError, match="immutable"):
        with store.engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE recommendation_records SET ticker='MSFT' "
                    "WHERE recommendation_id=:recommendation_id"
                ),
                {"recommendation_id": first["recommendation_id"]},
            )


def test_swing_recommendation_supersedes_legacy_short_term_alias(
    tmp_path: Path,
) -> None:
    store = migrated_store(tmp_path)
    registry = default_analysis_registry()
    store.sync_registry(registry)
    module = registry.get("current-signal-analysis")
    generated_at = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
    for offset, horizon in enumerate(("short-term", "swing")):
        run_context = context(
            asset_type="stock",
            horizon=horizon,
            generated_at=generated_at + timedelta(hours=offset),
        )
        store.save_run(
            module.definition,
            run_context.request,
            module.run(run_context),
            started_at=run_context.generated_at,
            completed_at=run_context.generated_at + timedelta(seconds=1),
        )

    history = store.list_recommendations(
        ticker="AAPL",
        horizon="short-term",
        now=generated_at + timedelta(hours=2),
    )

    assert [item["horizon"] for item in history] == [
        "swing",
        "short-term",
    ]
    assert [item["lifecycle_status"] for item in history] == [
        "current",
        "superseded",
    ]
    assert store.list_recommendations(
        ticker="AAPL",
        horizon="swing",
        current_only=True,
        now=generated_at + timedelta(hours=2),
    ) == [history[0]]


def test_legacy_module_version_does_not_create_recommendation_record(
    tmp_path: Path,
) -> None:
    store = migrated_store(tmp_path)
    registry = default_analysis_registry()
    store.sync_registry(registry)
    module = registry.get("current-signal-analysis", "1.0.0")
    generated_at = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
    legacy_context = context(
        asset_type="stock",
        horizon="short-term",
        generated_at=generated_at,
    )
    persisted = store.save_run(
        module.definition,
        legacy_context.request,
        module.run(legacy_context),
        started_at=generated_at,
        completed_at=generated_at + timedelta(seconds=1),
    )

    assert "recommendation_record" not in persisted
    assert store.list_recommendations() == []
