import asyncio
import hashlib
import smtplib
from dataclasses import dataclass
from email.mime.text import MIMEText

import httpx

from config import settings


@dataclass(frozen=True)
class VerificationResult:
    provider_message_id: str
    provider_metadata: dict[str, object]


@dataclass(frozen=True)
class DeliveryAdapterResult:
    provider_message_id: str
    provider_metadata: dict[str, object]


class DeliveryAdapterError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool,
        retry_after_seconds: int | None = None,
        provider_metadata: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.provider_metadata = provider_metadata or {}


def _deterministic_receipt(
    provider: str,
    destination_id: str,
) -> str:
    digest = hashlib.sha256(
        f"{provider}:{destination_id}:safe-test-v1".encode()
    ).hexdigest()[:20]
    return f"fake-{provider}-{digest}"


def _delivery_receipt(provider: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(
        f"{provider}:{idempotency_key}".encode()
    ).hexdigest()[:24]
    return f"fake-{provider}-{digest}"


def _retry_after(response: httpx.Response) -> int | None:
    raw_value = response.headers.get("Retry-After")
    if not raw_value:
        return None
    try:
        return max(0, int(raw_value))
    except ValueError:
        return None


def _http_error(response: httpx.Response) -> DeliveryAdapterError:
    status_code = response.status_code
    retryable = status_code == 429 or status_code >= 500
    return DeliveryAdapterError(
        "provider_rate_limited" if status_code == 429 else "provider_http_error",
        f"Provider returned HTTP {status_code}",
        retryable=retryable,
        retry_after_seconds=_retry_after(response),
        provider_metadata={"http_status": status_code},
    )


async def deliver_destination(
    *,
    provider: str,
    destination_id: str,
    configuration: dict[str, object],
    subject: str | None,
    message: str,
    idempotency_key: str,
) -> DeliveryAdapterResult:
    if settings.NOTIFICATION_MODE.strip().lower() == "fake":
        return DeliveryAdapterResult(
            provider_message_id=_delivery_receipt(
                provider,
                idempotency_key,
            ),
            provider_metadata={
                "adapter": "deterministic-fake",
                "destination_id": destination_id,
                "idempotency_key": idempotency_key,
            },
        )

    try:
        if provider in {"discord", "slack"}:
            payload_key = "content" if provider == "discord" else "text"
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    str(configuration["WEBHOOK_URL"]),
                    json={payload_key: message},
                    headers={"Idempotency-Key": idempotency_key},
                )
            if response.is_error:
                raise _http_error(response)
            return DeliveryAdapterResult(
                provider_message_id=(
                    response.headers.get("X-Request-Id")
                    or f"http-{response.status_code}"
                ),
                provider_metadata={"http_status": response.status_code},
            )

        if provider == "telegram":
            url = (
                f"{settings.TELEGRAM_API_BASE_URL.rstrip('/')}/bot"
                f"{configuration['TELEGRAM_BOT_TOKEN']}/sendMessage"
            )
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    url,
                    json={
                        "chat_id": configuration["TELEGRAM_CHAT_ID"],
                        "text": message,
                    },
                    headers={"Idempotency-Key": idempotency_key},
                )
            if response.is_error:
                raise _http_error(response)
            payload = response.json()
            result = (
                payload.get("result", {})
                if isinstance(payload, dict)
                else {}
            )
            message_id = (
                str(result.get("message_id"))
                if isinstance(result, dict)
                and result.get("message_id") is not None
                else f"http-{response.status_code}"
            )
            return DeliveryAdapterResult(
                provider_message_id=message_id,
                provider_metadata={"http_status": response.status_code},
            )

        if provider == "sms":
            account_sid = str(configuration["TWILIO_ACCOUNT_SID"])
            url = (
                f"{settings.TWILIO_API_BASE_URL.rstrip('/')}/2010-04-01/"
                f"Accounts/{account_sid}/Messages.json"
            )
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(
                    url,
                    data={
                        "To": configuration["SMS_TO_NUMBER"],
                        "From": configuration["TWILIO_FROM_NUMBER"],
                        "Body": message,
                    },
                    auth=(
                        account_sid,
                        str(configuration["TWILIO_AUTH_TOKEN"]),
                    ),
                    headers={"Idempotency-Key": idempotency_key},
                )
            if response.is_error:
                raise _http_error(response)
            payload = response.json()
            message_id = (
                str(payload.get("sid"))
                if isinstance(payload, dict) and payload.get("sid")
                else f"http-{response.status_code}"
            )
            return DeliveryAdapterResult(
                provider_message_id=message_id,
                provider_metadata={"http_status": response.status_code},
            )

        if provider == "email":
            await asyncio.to_thread(
                _send_email_delivery,
                configuration,
                subject or "Market Analysis notification",
                message,
                idempotency_key,
            )
            return DeliveryAdapterResult(
                provider_message_id=f"smtp-{hashlib.sha256(idempotency_key.encode()).hexdigest()[:24]}",
                provider_metadata={"transport": "smtp"},
            )
    except DeliveryAdapterError:
        raise
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise DeliveryAdapterError(
            "provider_unavailable",
            "Provider request failed",
            retryable=True,
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise DeliveryAdapterError(
            "invalid_destination_configuration",
            "Destination configuration is invalid",
            retryable=False,
        ) from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise DeliveryAdapterError(
            "provider_unavailable",
            "Provider request failed",
            retryable=True,
        ) from exc
    raise DeliveryAdapterError(
        "unsupported_provider",
        f"Unsupported destination provider: {provider}",
        retryable=False,
    )


async def verify_destination(
    *,
    provider: str,
    destination_id: str,
    configuration: dict[str, object],
) -> VerificationResult:
    if settings.NOTIFICATION_MODE.strip().lower() == "fake":
        return VerificationResult(
            provider_message_id=_deterministic_receipt(
                provider,
                destination_id,
            ),
            provider_metadata={
                "adapter": "deterministic-fake",
                "test_event": "notification.destination.test.v1",
            },
        )

    message = (
        "Market Analysis destination verification. "
        "No trading action is required."
    )
    if provider in {"discord", "slack"}:
        webhook_url = str(configuration["WEBHOOK_URL"])
        payload_key = "content" if provider == "discord" else "text"
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                webhook_url,
                json={payload_key: message},
            )
            response.raise_for_status()
        return VerificationResult(
            provider_message_id=(
                response.headers.get("X-Request-Id")
                or f"http-{response.status_code}"
            ),
            provider_metadata={"http_status": response.status_code},
        )

    if provider == "telegram":
        url = (
            f"{settings.TELEGRAM_API_BASE_URL.rstrip('/')}/bot"
            f"{configuration['TELEGRAM_BOT_TOKEN']}/sendMessage"
        )
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                url,
                json={
                    "chat_id": configuration["TELEGRAM_CHAT_ID"],
                    "text": message,
                },
            )
            response.raise_for_status()
        payload = response.json()
        result = payload.get("result", {}) if isinstance(payload, dict) else {}
        message_id = (
            str(result.get("message_id"))
            if isinstance(result, dict) and result.get("message_id") is not None
            else f"http-{response.status_code}"
        )
        return VerificationResult(
            provider_message_id=message_id,
            provider_metadata={"http_status": response.status_code},
        )

    if provider == "sms":
        account_sid = str(configuration["TWILIO_ACCOUNT_SID"])
        url = (
            f"{settings.TWILIO_API_BASE_URL.rstrip('/')}/2010-04-01/"
            f"Accounts/{account_sid}/Messages.json"
        )
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                data={
                    "To": configuration["SMS_TO_NUMBER"],
                    "From": configuration["TWILIO_FROM_NUMBER"],
                    "Body": message,
                },
                auth=(
                    account_sid,
                    str(configuration["TWILIO_AUTH_TOKEN"]),
                ),
            )
            response.raise_for_status()
        payload = response.json()
        message_id = (
            str(payload.get("sid"))
            if isinstance(payload, dict) and payload.get("sid")
            else f"http-{response.status_code}"
        )
        return VerificationResult(
            provider_message_id=message_id,
            provider_metadata={"http_status": response.status_code},
        )

    if provider == "email":
        await asyncio.to_thread(_send_email_test, configuration, message)
        return VerificationResult(
            provider_message_id="smtp-accepted",
            provider_metadata={"transport": "smtp"},
        )

    raise ValueError(f"Unsupported destination provider: {provider}")


def _send_email_test(
    configuration: dict[str, object],
    message: str,
) -> None:
    smtp_host = str(configuration["SMTP_HOST"])
    smtp_port = int(configuration.get("SMTP_PORT", settings.SMTP_PORT))
    smtp_user = str(configuration.get("SMTP_USER", ""))
    smtp_password = str(configuration.get("SMTP_PASSWORD", ""))
    email_from = str(
        configuration.get("EMAIL_FROM")
        or smtp_user
        or "market-analysis@localhost"
    )
    email_to = str(configuration["EMAIL_TO"])
    email = MIMEText(message)
    email["Subject"] = "Market Analysis destination verification"
    email["From"] = email_from
    email["To"] = email_to
    with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
        server.starttls()
        if smtp_user and smtp_password:
            server.login(smtp_user, smtp_password)
        server.send_message(email)


def _send_email_delivery(
    configuration: dict[str, object],
    subject: str,
    message: str,
    idempotency_key: str,
) -> None:
    smtp_host = str(configuration["SMTP_HOST"])
    smtp_port = int(configuration.get("SMTP_PORT", settings.SMTP_PORT))
    smtp_user = str(configuration.get("SMTP_USER", ""))
    smtp_password = str(configuration.get("SMTP_PASSWORD", ""))
    email_from = str(
        configuration.get("EMAIL_FROM")
        or smtp_user
        or "market-analysis@localhost"
    )
    email_to = str(configuration["EMAIL_TO"])
    email = MIMEText(message)
    email["Subject"] = subject
    email["From"] = email_from
    email["To"] = email_to
    email["X-Market-Analysis-Idempotency-Key"] = idempotency_key
    with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
        server.starttls()
        if smtp_user and smtp_password:
            server.login(smtp_user, smtp_password)
        server.send_message(email)
