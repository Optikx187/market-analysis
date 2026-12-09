from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import exchange_calendars
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    RISK_REWARD_RATIO: float = 3.0
    ATR_STOP_MULTIPLIER: float = 1.5
    TRAILING_STOP_PCT: float = 0.02
    ATR_VOLATILITY_THRESHOLD: float = 2.0
    DATA_INGESTION_URL: str = "http://data-ingestion:8000"
    PORTFOLIO_ENGINE_URL: str = "http://portfolio-engine:8002"
    NOTIFICATION_GATEWAY_URL: str = "http://notification-gateway:8003"
    AUTH_ENABLED: bool = False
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
    SCAN_INTERVAL_MINUTES: int = 15
    SCAN_ENABLED: bool = True
    MARKET_HOURS_ONLY: bool = True
    SCANNER_WORKER_POLL_SECONDS: float = 5.0
    SCANNER_LEASE_SECONDS: int = 120
    SCANNER_MAX_ATTEMPTS: int = 3
    SCANNER_RETRY_SECONDS: int = 30
    SCANNER_WORKER_STALE_SECONDS: int = 30
    SCANNER_LAG_ALERT_SECONDS: int = 300
    SCANNER_DURATION_ALERT_SECONDS: int = 120
    SCANNER_ERROR_RATE_ALERT_PCT: float = 20.0
    SCANNER_OBSERVABILITY_WINDOW_MINUTES: int = 15
    EQUITY_EXCHANGE_CALENDAR: str = "XNYS"
    BACKTEST_DATABASE_PATH: str = "./backtests.db"
    RESEARCH_STORAGE_BACKEND: str = "sqlite-transition"
    RESEARCH_DATABASE_URL: str = ""
    RESEARCH_TENANT_ID: str = "00000000-0000-7000-8000-000000000001"
    RESEARCH_USER_KEY: str = "default"
    PORTFOLIO_TENANT_ID: str = "00000000-0000-7000-8000-000000000001"
    BACKTEST_ARTIFACT_DIRECTORY: str = "./artifacts"
    BACKTEST_INLINE_RESULT_MAX_BYTES: int = 262_144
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
            "portfolio-engine": self.PORTFOLIO_ENGINE_INTERNAL_TOKEN,
        }

    @property
    def research_database_url(self) -> str:
        configured = self.RESEARCH_DATABASE_URL.strip()
        if configured:
            if configured.startswith("postgresql://"):
                return configured.replace(
                    "postgresql://",
                    "postgresql+psycopg://",
                    1,
                )
            return configured
        database_path = Path(self.BACKTEST_DATABASE_PATH).resolve()
        return f"sqlite:///{database_path}"

    @model_validator(mode="after")
    def validate_research_storage(self) -> "Settings":
        backend = self.RESEARCH_STORAGE_BACKEND.strip().lower()
        if backend not in {"postgresql", "sqlite-transition"}:
            raise ValueError(
                "RESEARCH_STORAGE_BACKEND must be 'postgresql' "
                "or 'sqlite-transition'"
            )
        database_url = self.research_database_url
        if backend == "postgresql":
            if not database_url.startswith(
                ("postgresql+psycopg://", "postgresql://")
            ):
                raise ValueError(
                    "postgresql research storage requires a PostgreSQL "
                    "RESEARCH_DATABASE_URL"
                )
            UUID(self.RESEARCH_TENANT_ID)
        elif not database_url.startswith("sqlite:///"):
            raise ValueError(
                "sqlite-transition research storage requires a SQLite "
                "RESEARCH_DATABASE_URL"
            )
        if not self.RESEARCH_USER_KEY.strip():
            raise ValueError("RESEARCH_USER_KEY must not be empty")
        UUID(self.PORTFOLIO_TENANT_ID)
        if self.BACKTEST_INLINE_RESULT_MAX_BYTES < 1024:
            raise ValueError(
                "BACKTEST_INLINE_RESULT_MAX_BYTES must be at least 1024"
            )
        if self.SCANNER_WORKER_POLL_SECONDS <= 0:
            raise ValueError(
                "SCANNER_WORKER_POLL_SECONDS must be greater than zero"
            )
        if self.SCANNER_LEASE_SECONDS < 3:
            raise ValueError(
                "SCANNER_LEASE_SECONDS must be at least 3 seconds"
            )
        if self.SCANNER_MAX_ATTEMPTS < 1:
            raise ValueError(
                "SCANNER_MAX_ATTEMPTS must be at least 1"
            )
        if self.SCANNER_RETRY_SECONDS < 0:
            raise ValueError(
                "SCANNER_RETRY_SECONDS must not be negative"
            )
        if (
            self.SCANNER_WORKER_STALE_SECONDS
            <= self.SCANNER_WORKER_POLL_SECONDS
        ):
            raise ValueError(
                "SCANNER_WORKER_STALE_SECONDS must exceed the poll interval"
            )
        if self.SCANNER_LAG_ALERT_SECONDS < 1:
            raise ValueError(
                "SCANNER_LAG_ALERT_SECONDS must be at least 1"
            )
        if self.SCANNER_DURATION_ALERT_SECONDS < 1:
            raise ValueError(
                "SCANNER_DURATION_ALERT_SECONDS must be at least 1"
            )
        if not 0 < self.SCANNER_ERROR_RATE_ALERT_PCT <= 100:
            raise ValueError(
                "SCANNER_ERROR_RATE_ALERT_PCT must be greater than 0 "
                "and at most 100"
            )
        if self.SCANNER_OBSERVABILITY_WINDOW_MINUTES < 1:
            raise ValueError(
                "SCANNER_OBSERVABILITY_WINDOW_MINUTES must be at least 1"
            )
        if not self.EQUITY_EXCHANGE_CALENDAR.strip():
            raise ValueError(
                "EQUITY_EXCHANGE_CALENDAR must not be empty"
            )
        if (
            self.EQUITY_EXCHANGE_CALENDAR
            not in exchange_calendars.get_calendar_names()
        ):
            raise ValueError(
                "EQUITY_EXCHANGE_CALENDAR is not a known exchange calendar"
            )
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
