import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app import main
from app.database import Base, get_db
from app.models import Asset, PriceAlert, WatchlistEntry
from app.tenant_context import (
    TenantContext,
    require_price_alerts_read,
    require_price_alerts_write,
    require_watchlist_read,
    require_watchlist_write,
)

ORGANIZATION_A = "00000000-0000-7000-8000-00000000000a"
ORGANIZATION_B = "00000000-0000-7000-8000-00000000000b"


@pytest.fixture
def tenant_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, async_sessionmaker[AsyncSession]]]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'tenant-isolation.db'}"
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async def create_tables() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    async def context(request: Request) -> TenantContext:
        return TenantContext(
            tenant_id=request.headers["X-Organization-Id"],
            user_key=request.headers["X-Test-User-Key"],
        )

    async def fake_refresh(*_args, **_kwargs):
        return {"status": "success"}

    asyncio.run(create_tables())
    monkeypatch.setattr(main, "refresh_asset_data", fake_refresh)
    main.app.dependency_overrides[get_db] = override_get_db
    for dependency in (
        require_watchlist_read,
        require_watchlist_write,
        require_price_alerts_read,
        require_price_alerts_write,
    ):
        main.app.dependency_overrides[dependency] = context
    yield TestClient(main.app), session_factory
    main.app.dependency_overrides.clear()
    asyncio.run(engine.dispose())


def _headers(
    organization_id: str,
    user_key: str = "user-1",
) -> dict[str, str]:
    return {
        "X-Organization-Id": organization_id,
        "X-Test-User-Key": user_key,
    }


def test_watchlists_are_isolated_while_asset_catalog_is_shared(
    tenant_client: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = tenant_client
    apple = {"ticker": "AAPL", "name": "Apple", "asset_type": "stock"}
    bitcoin = {"ticker": "BTC", "name": "Bitcoin", "asset_type": "crypto"}

    assert client.post(
        "/api/assets",
        headers=_headers(ORGANIZATION_A),
        json=apple,
    ).status_code == 200
    assert client.post(
        "/api/assets",
        headers=_headers(ORGANIZATION_B),
        json=bitcoin,
    ).status_code == 200

    organization_a = client.get(
        "/api/assets",
        headers=_headers(ORGANIZATION_A),
    )
    organization_b = client.get(
        "/api/assets",
        headers=_headers(ORGANIZATION_B),
    )
    assert [asset["ticker"] for asset in organization_a.json()] == ["AAPL"]
    assert [asset["ticker"] for asset in organization_b.json()] == ["BTC"]
    assert client.get(
        "/api/data-quality/AAPL",
        headers=_headers(ORGANIZATION_B),
    ).status_code == 404

    assert client.post(
        "/api/assets",
        headers=_headers(ORGANIZATION_B),
        json={**apple, "name": "Untrusted replacement"},
    ).status_code == 200
    assert client.get(
        "/api/assets",
        headers=_headers(ORGANIZATION_B),
    ).json()[0]["name"] == "Apple"
    assert client.delete(
        "/api/assets/AAPL",
        headers=_headers(ORGANIZATION_A),
    ).status_code == 200
    assert client.get(
        "/api/assets",
        headers=_headers(ORGANIZATION_A),
    ).json() == []
    assert [
        asset["ticker"]
        for asset in client.get(
            "/api/assets",
            headers=_headers(ORGANIZATION_B),
        ).json()
    ] == ["AAPL", "BTC"]

    async def counts() -> tuple[int, int, bool]:
        async with session_factory() as session:
            asset_count = await session.scalar(
                select(func.count()).select_from(Asset)
            )
            entry_count = await session.scalar(
                select(func.count()).select_from(WatchlistEntry)
            )
            apple_active = await session.scalar(
                select(Asset.is_active).where(Asset.ticker == "AAPL")
            )
            return int(asset_count or 0), int(entry_count or 0), bool(apple_active)

    assert asyncio.run(counts()) == (2, 2, True)


def test_price_alert_reads_and_mutations_are_tenant_scoped(
    tenant_client: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = tenant_client
    created = client.post(
        "/api/price-alerts",
        headers=_headers(ORGANIZATION_A),
        json={
            "ticker": "AAPL",
            "condition": "above",
            "threshold": 200,
        },
    )
    assert created.status_code == 200
    alert_id = created.json()["id"]

    assert client.get(
        "/api/price-alerts",
        headers=_headers(ORGANIZATION_B),
    ).json() == []
    assert client.delete(
        f"/api/price-alerts/{alert_id}",
        headers=_headers(ORGANIZATION_B),
    ).status_code == 404
    assert [alert["id"] for alert in client.get(
        "/api/price-alerts",
        headers=_headers(ORGANIZATION_A),
    ).json()] == [alert_id]

    async def owner() -> tuple[str, str]:
        async with session_factory() as session:
            alert = await session.scalar(
                select(PriceAlert).where(PriceAlert.id == alert_id)
            )
            assert alert is not None
            return alert.tenant_id, alert.user_key

    assert asyncio.run(owner()) == (ORGANIZATION_A, "user-1")
