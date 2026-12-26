from urllib.parse import urlparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    PORTFOLIO_ENGINE_URL: str = "http://portfolio-engine:8002"
    NOTIFICATION_DATABASE_URL: str = (
        "sqlite+aiosqlite:///./data/notifications.db"
    )
    NOTIFICATION_STORAGE_BACKEND: str = "sqlite-transition"
    CREDENTIAL_ENCRYPTION_KEYS: str = ""
    PORTFOLIO_TENANT_ID: str = "00000000-0000-7000-8000-000000000001"
    AUTH_ENABLED: bool = False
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
    SMTP_PORT: int = 587
    NOTIFY_TELEGRAM_ENABLED: bool = True
    NOTIFY_DISCORD_ENABLED: bool = True
    NOTIFY_SLACK_ENABLED: bool = True
    NOTIFY_EMAIL_ENABLED: bool = True
    NOTIFY_SMS_ENABLED: bool = True
    DEPLOYMENT_PROFILE: str = "single-node"
    PUBLIC_BASE_URL: str = ""
    FRONTEND_PORT: int = Field(default=3000, ge=1, le=65_535)
    ALLOWED_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"
    NOTIFICATION_MODE: str = "live"
    EVENT_QUARANTINE_PATH: str = ""
    TELEGRAM_API_BASE_URL: str = "https://api.telegram.org"
    TWILIO_API_BASE_URL: str = "https://api.twilio.com"
    NOTIFICATION_WORKER_POLL_SECONDS: float = 2.0
    NOTIFICATION_DELIVERY_LEASE_SECONDS: int = 120
    NOTIFICATION_DELIVERY_MAX_ATTEMPTS: int = 5
    NOTIFICATION_RETRY_BASE_SECONDS: int = 5
    NOTIFICATION_RETRY_MAX_SECONDS: int = 900

    @property
    def public_base_url(self) -> str:
        configured = self.PUBLIC_BASE_URL.strip()
        if configured:
            return configured.rstrip("/")
        return f"http://localhost:{self.FRONTEND_PORT}"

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
        }

    @model_validator(mode="after")
    def validate_deployment_profile(self) -> "Settings":
        profile = self.DEPLOYMENT_PROFILE.strip().lower()
        mode = self.NOTIFICATION_MODE.strip().lower()
        if mode not in {"live", "fake"}:
            raise ValueError("NOTIFICATION_MODE must be 'live' or 'fake'")
        if profile == "sandbox":
            if mode != "fake":
                raise ValueError("sandbox requires NOTIFICATION_MODE=fake")
            endpoint_hosts = {
                urlparse(self.TELEGRAM_API_BASE_URL).hostname,
                urlparse(self.TWILIO_API_BASE_URL).hostname,
            }
            if any(
                not host or not host.endswith(".invalid")
                for host in endpoint_hosts
            ):
                raise ValueError(
                    "sandbox notification endpoints must use reserved "
                    ".invalid hosts"
                )
        storage_backend = self.NOTIFICATION_STORAGE_BACKEND.strip().lower()
        if storage_backend not in {"sqlite-transition", "postgresql"}:
            raise ValueError(
                "NOTIFICATION_STORAGE_BACKEND must be "
                "'sqlite-transition' or 'postgresql'"
            )
        if storage_backend == "postgresql" and not (
            self.NOTIFICATION_DATABASE_URL.startswith("postgresql")
        ):
            raise ValueError(
                "postgresql notification storage requires a PostgreSQL URL"
            )
        if self.NOTIFICATION_WORKER_POLL_SECONDS <= 0:
            raise ValueError(
                "NOTIFICATION_WORKER_POLL_SECONDS must be greater than zero"
            )
        if self.NOTIFICATION_DELIVERY_LEASE_SECONDS < 3:
            raise ValueError(
                "NOTIFICATION_DELIVERY_LEASE_SECONDS must be at least 3"
            )
        if self.NOTIFICATION_DELIVERY_MAX_ATTEMPTS < 1:
            raise ValueError(
                "NOTIFICATION_DELIVERY_MAX_ATTEMPTS must be at least 1"
            )
        if self.NOTIFICATION_RETRY_BASE_SECONDS < 0:
            raise ValueError(
                "NOTIFICATION_RETRY_BASE_SECONDS must not be negative"
            )
        if (
            self.NOTIFICATION_RETRY_MAX_SECONDS
            < self.NOTIFICATION_RETRY_BASE_SECONDS
        ):
            raise ValueError(
                "NOTIFICATION_RETRY_MAX_SECONDS must be greater than or "
                "equal to NOTIFICATION_RETRY_BASE_SECONDS"
            )
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
