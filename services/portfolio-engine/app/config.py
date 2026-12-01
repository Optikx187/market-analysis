import os
import uuid
from typing import Optional
from urllib.parse import urlparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite+aiosqlite:///./portfolio.db"
    PORTFOLIO_STORAGE_BACKEND: str = "sqlite-transition"
    PORTFOLIO_TENANT_ID: str = "00000000-0000-7000-8000-000000000001"
    INITIAL_BALANCE: float = 10_000.0
    QUANT_ENGINE_URL: str = "http://quant-engine:8001"
    DATA_INGESTION_URL: str = "http://data-ingestion:8000"
    NOTIFICATION_GATEWAY_URL: str = "http://notification-gateway:8003"
    RISK_REWARD_RATIO: float = 3.0
    ATR_STOP_MULTIPLIER: float = 1.5
    ATR_VOLATILITY_THRESHOLD: float = 2.0
    TRAILING_STOP_PCT: float = 0.02
    MAX_PORTFOLIO_HEAT_PCT: float = 0.08
    MAX_TICKER_EXPOSURE_PCT: float = 0.20
    MAX_SECTOR_EXPOSURE_PCT: float = 0.35
    MAX_ASSET_CLASS_EXPOSURE_PCT: float = 0.70
    MAX_DIRECTIONAL_EXPOSURE_PCT: float = 0.80
    MAX_CORRELATED_EXPOSURE_PCT: float = 0.40
    CORRELATION_THRESHOLD: float = 0.75
    DAILY_LOSS_LIMIT_PCT: float = 0.03
    WEEKLY_LOSS_LIMIT_PCT: float = 0.06
    MAX_DRAWDOWN_PCT: float = 0.12
    VOLATILITY_TARGET_PCT: float = 0.15
    FRACTIONAL_KELLY_CAP: float = 0.10
    EQUITY_SHOCK_PCT: float = 0.05
    CRYPTO_SHOCK_PCT: float = 0.20
    ATTRIBUTION_MIN_SAMPLE_SIZE: int = 20
    ATTRIBUTION_CANDLE_INTERVAL: str = "1d"
    PAPER_SPREAD_PCT: float = 0.0005
    PAPER_SLIPPAGE_PCT: float = 0.0005
    PAPER_VOLUME_PARTICIPATION_PCT: float = 0.01
    PAPER_FEE_PCT: float = 0.0
    PAPER_ORDER_CANDLE_INTERVAL: str = "1d"
    ACTION_ITEM_CANDLE_INTERVAL: str = "1d"
    ACTION_STOP_PROXIMITY_PCT: float = 0.25
    ACTION_EARNINGS_WINDOW_DAYS: int = 7
    LIVE_TRADING_ENABLED: bool = False
    LIVE_BROKER: str = "alpaca"
    LIVE_BROKER_BASE_URL: str = "https://paper-api.alpaca.markets"
    LIVE_ACK_PHRASE: str = "ENABLE LIVE TRADING"
    LIVE_OPERATOR_TOKEN: str = ""
    LIVE_MAX_ORDER_NOTIONAL_USD: float = 1_000.0
    LIVE_MAX_PRICE_AGE_SECONDS: float = 300.0
    AUTH_ENABLED: bool = False
    ORGANIZATION_ENFORCEMENT_ENABLED: bool = True
    JWT_SECRET: str = "change-me-in-production"
    SETTINGS_OPERATOR_TOKEN: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRY_HOURS: int = 24
    CREDENTIAL_ENCRYPTION_KEYS: str = ""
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
            "data-ingestion": self.DATA_INGESTION_INTERNAL_TOKEN,
            "quant-engine": self.QUANT_ENGINE_INTERNAL_TOKEN,
            "notification-gateway": self.NOTIFICATION_GATEWAY_INTERNAL_TOKEN,
        }

    @model_validator(mode="after")
    def validate_deployment_profile(self) -> "Settings":
        storage_backend = self.PORTFOLIO_STORAGE_BACKEND.strip().lower()
        if storage_backend not in {"postgresql", "sqlite-transition"}:
            raise ValueError(
                "PORTFOLIO_STORAGE_BACKEND must be 'postgresql' "
                "or 'sqlite-transition'"
            )
        if storage_backend == "postgresql":
            if not self.DATABASE_URL.startswith(
                ("postgresql+asyncpg://", "postgresql://")
            ):
                raise ValueError(
                    "postgresql portfolio storage requires a PostgreSQL DATABASE_URL"
                )
            try:
                uuid.UUID(self.PORTFOLIO_TENANT_ID)
            except ValueError as exc:
                raise ValueError(
                    "PORTFOLIO_TENANT_ID must be a UUID for PostgreSQL storage"
                ) from exc
        elif not self.DATABASE_URL.startswith("sqlite+aiosqlite://"):
            raise ValueError(
                "sqlite-transition portfolio storage requires an async SQLite DATABASE_URL"
            )
        if self.DEPLOYMENT_PROFILE.strip().lower() != "sandbox":
            return self
        if self.LIVE_TRADING_ENABLED:
            raise ValueError("sandbox cannot enable live trading")
        broker_host = urlparse(self.LIVE_BROKER_BASE_URL).hostname or ""
        if broker_host not in {"localhost", "127.0.0.1"} and not broker_host.endswith(
            ".invalid"
        ):
            raise ValueError("sandbox broker endpoint must be local or use a reserved .invalid host")
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings(_env_file=os.getenv("HOST_ENV_PATH", ".env"))
