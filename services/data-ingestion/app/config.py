import uuid
from urllib.parse import urlparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite+aiosqlite:///./data_ingestion.db"
    MARKET_DATA_STORAGE_BACKEND: str = "sqlite-transition"
    QUANT_ENGINE_URL: str = "http://quant-engine:8001"
    PORTFOLIO_ENGINE_URL: str = "http://portfolio-engine:8002"
    PORTFOLIO_TENANT_ID: str = "00000000-0000-7000-8000-000000000001"
    AUTH_ENABLED: bool = False
    ORGANIZATION_ENFORCEMENT_ENABLED: bool = True
    LEGACY_CONFIG_OWNER_TENANT_ID: str = ""
    LEGACY_CONFIG_OWNER_USER_KEY: str = "default"
    LEGACY_CONFIG_OWNERSHIP_CONFIRMED: bool = False
    INTERNAL_SERVICE_TOKEN: str = ""
    INTERNAL_SERVICE_AUTH_MODE: str = "development-disabled"
    EDGE_INTERNAL_TOKEN: str = ""
    DATA_INGESTION_INTERNAL_TOKEN: str = ""
    QUANT_ENGINE_INTERNAL_TOKEN: str = ""
    PORTFOLIO_ENGINE_INTERNAL_TOKEN: str = ""
    NOTIFICATION_GATEWAY_INTERNAL_TOKEN: str = ""
    INTERNAL_MAX_REQUEST_BODY_BYTES: int = Field(
        default=1_048_576,
        ge=1_024,
        le=10_485_760,
    )
    DEPLOYMENT_PROFILE: str = "single-node"
    PUBLIC_BASE_URL: str = "http://localhost:3000"
    ALLOWED_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"
    MARKET_DATA_MODE: str = "live"
    BINANCE_REST_URL: str = "https://api.binance.com/api/v3"
    YAHOO_CHART_URL: str = "https://query2.finance.yahoo.com/v8/finance/chart"
    ALPACA_DATA_URL: str = "https://data.alpaca.markets/v2"
    ALPACA_TRADING_URL: str = "https://paper-api.alpaca.markets"
    MARKET_DATA_OVERLAP_BARS: int = 2
    MARKET_DATA_MAX_BACKFILL_BARS: int = 1000

    @property
    def allowed_origins(self) -> list[str]:
        origins = [
            origin.strip().rstrip("/")
            for origin in self.ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]
        if not origins:
            raise ValueError("ALLOWED_ORIGINS must contain at least one origin")
        for origin in origins:
            parsed = urlparse(origin)
            if (
                origin == "*"
                or parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.params
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"Invalid allowed origin: {origin}")
        return list(dict.fromkeys(origins))

    @property
    def internal_allowed_callers(self) -> dict[str, str]:
        return {
            "edge": self.EDGE_INTERNAL_TOKEN,
            "quant-engine": self.QUANT_ENGINE_INTERNAL_TOKEN,
            "portfolio-engine": self.PORTFOLIO_ENGINE_INTERNAL_TOKEN,
        }

    @property
    def legacy_config_owner_tenant_id(self) -> str:
        return (
            self.LEGACY_CONFIG_OWNER_TENANT_ID.strip()
            or self.PORTFOLIO_TENANT_ID.strip()
        )

    @model_validator(mode="after")
    def validate_deployment_profile(self) -> "Settings":
        profile = self.DEPLOYMENT_PROFILE.strip().lower()
        mode = self.MARKET_DATA_MODE.strip().lower()
        storage_backend = self.MARKET_DATA_STORAGE_BACKEND.strip().lower()
        if mode not in {"live", "fake"}:
            raise ValueError("MARKET_DATA_MODE must be 'live' or 'fake'")
        if storage_backend not in {"postgresql", "sqlite-transition"}:
            raise ValueError(
                "MARKET_DATA_STORAGE_BACKEND must be 'postgresql' "
                "or 'sqlite-transition'"
            )
        if storage_backend == "postgresql" and not self.DATABASE_URL.startswith(
            ("postgresql+asyncpg://", "postgresql://")
        ):
            raise ValueError(
                "postgresql market-data storage requires a PostgreSQL DATABASE_URL"
            )
        if storage_backend == "sqlite-transition" and not self.DATABASE_URL.startswith(
            "sqlite+aiosqlite://"
        ):
            raise ValueError(
                "sqlite-transition market-data storage requires an async SQLite DATABASE_URL"
            )
        try:
            uuid.UUID(self.PORTFOLIO_TENANT_ID)
            uuid.UUID(self.legacy_config_owner_tenant_id)
        except ValueError as exc:
            raise ValueError(
                "PORTFOLIO_TENANT_ID and LEGACY_CONFIG_OWNER_TENANT_ID "
                "must be UUIDs"
            ) from exc
        if not self.LEGACY_CONFIG_OWNER_USER_KEY.strip():
            raise ValueError("LEGACY_CONFIG_OWNER_USER_KEY must not be empty")
        if self.AUTH_ENABLED and not self.ORGANIZATION_ENFORCEMENT_ENABLED:
            raise ValueError(
                "ORGANIZATION_ENFORCEMENT_ENABLED may only be disabled "
                "for auth-disabled single-operator compatibility"
            )
        if (
            self.AUTH_ENABLED
            and self.INTERNAL_SERVICE_AUTH_MODE.strip().lower()
            != "required"
        ):
            raise ValueError(
                "Authenticated data-ingestion requires internal service authentication"
            )
        if self.MARKET_DATA_OVERLAP_BARS < 1:
            raise ValueError("MARKET_DATA_OVERLAP_BARS must be at least 1")
        if self.MARKET_DATA_MAX_BACKFILL_BARS < 201:
            raise ValueError(
                "MARKET_DATA_MAX_BACKFILL_BARS must be at least 201"
            )
        if profile == "sandbox":
            if mode != "fake":
                raise ValueError("sandbox requires MARKET_DATA_MODE=fake")
            external_hosts = {
                urlparse(url).hostname
                for url in (
                    self.BINANCE_REST_URL,
                    self.YAHOO_CHART_URL,
                    self.ALPACA_DATA_URL,
                    self.ALPACA_TRADING_URL,
                )
            }
            if any(not host or not host.endswith(".invalid") for host in external_hosts):
                raise ValueError("sandbox provider endpoints must use reserved .invalid hosts")
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
