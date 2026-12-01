"""Internal service authentication and request-boundary helpers."""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

Message = dict[str, Any]
Scope = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

IDENTITY_HEADER = b"x-service-identity"
TOKEN_HEADER = b"x-internal-service-token"
PUBLIC_PATHS = frozenset({"/health", "/ready"})


def primary_token(value: str) -> str:
    return next(
        (token.strip() for token in value.split(",") if token.strip()),
        "",
    )


def service_headers(identity: str, token_value: str) -> dict[str, str]:
    token = primary_token(token_value)
    if not identity.strip() or not token:
        raise RuntimeError("Outbound internal service credentials are required")
    return {
        "X-Service-Identity": identity,
        "X-Internal-Service-Token": token,
    }


def validate_service_auth_configuration(
    *,
    mode: str,
    deployment_profile: str,
    allowed_callers: Mapping[str, str],
) -> None:
    normalized_mode = mode.strip().lower()
    if normalized_mode not in {"required", "development-disabled"}:
        raise RuntimeError(
            "INTERNAL_SERVICE_AUTH_MODE must be required or development-disabled"
        )
    if normalized_mode == "development-disabled":
        if deployment_profile.strip().lower() == "multi-worker":
            raise RuntimeError(
                "multi-worker deployments require internal service authentication"
            )
        return
    missing = [
        identity
        for identity, tokens in allowed_callers.items()
        if not primary_token(tokens)
    ]
    if missing:
        raise RuntimeError(
            "Missing internal service credentials for: " + ", ".join(sorted(missing))
        )
    weak = [
        identity
        for identity, tokens in allowed_callers.items()
        if any(
            len(token.strip()) < 32
            for token in tokens.split(",")
            if token.strip()
        )
    ]
    if weak:
        raise RuntimeError(
            "Internal service credentials must be at least 32 characters: "
            + ", ".join(sorted(weak))
        )


class ServiceBoundaryMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        mode: str,
        allowed_callers: Mapping[str, str],
        max_body_bytes: int,
    ) -> None:
        if not 1_024 <= max_body_bytes <= 10_485_760:
            raise RuntimeError(
                "INTERNAL_MAX_REQUEST_BODY_BYTES must be between 1024 and 10485760"
            )
        self.app = app
        self.required = mode.strip().lower() == "required"
        self.allowed_callers = {
            identity: tuple(
                token.strip()
                for token in tokens.split(",")
                if token.strip()
            )
            for identity, tokens in allowed_callers.items()
        }
        self.max_body_bytes = max_body_bytes

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", ()))
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                too_large = int(content_length) > self.max_body_bytes
            except ValueError:
                await self._json(send, 400, "Invalid Content-Length")
                return
            if too_large:
                await self._json(send, 413, "Request body exceeds service limit")
                return
        if self.required and scope.get("path", "") not in PUBLIC_PATHS:
            identity = headers.get(IDENTITY_HEADER, b"").decode(
                "utf-8",
                errors="ignore",
            )
            presented = headers.get(TOKEN_HEADER, b"").decode(
                "utf-8",
                errors="ignore",
            )
            expected = self.allowed_callers.get(identity, ())
            if not presented or not any(
                hmac.compare_digest(presented, token)
                for token in expected
            ):
                await self._json(send, 401, "Internal service authentication required")
                return
        messages: list[Message] = []
        received_bytes = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] == "http.disconnect":
                break
            if message["type"] != "http.request":
                continue
            received_bytes += len(message.get("body", b""))
            if received_bytes > self.max_body_bytes:
                await self._json(send, 413, "Request body exceeds service limit")
                return
            if not message.get("more_body", False):
                break

        message_index = 0

        async def replay_receive() -> Message:
            nonlocal message_index
            if message_index < len(messages):
                message = messages[message_index]
                message_index += 1
                return message
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay_receive, send)

    @staticmethod
    async def _json(send: Send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})
