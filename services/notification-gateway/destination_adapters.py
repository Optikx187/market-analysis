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


def _deterministic_receipt(
    provider: str,
    destination_id: str,
) -> str:
    digest = hashlib.sha256(
        f"{provider}:{destination_id}:safe-test-v1".encode()
    ).hexdigest()[:20]
    return f"fake-{provider}-{digest}"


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
