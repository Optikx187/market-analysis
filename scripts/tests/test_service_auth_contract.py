import asyncio
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATHS = (
    ROOT / "services" / "data-ingestion" / "app" / "service_auth.py",
    ROOT / "services" / "quant-engine" / "app" / "service_auth.py",
    ROOT / "services" / "portfolio-engine" / "app" / "service_auth.py",
    ROOT / "services" / "notification-gateway" / "service_auth.py",
)
CURRENT_TOKEN = "current-service-token-value-00000001"
PREVIOUS_TOKEN = "previous-service-token-value-000001"


def load_contract(path: Path):
    spec = importlib.util.spec_from_file_location(
        f"service_auth_{path.parent.name.replace('-', '_')}",
        path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def ok_app(scope, receive, send) -> None:
    if scope["method"] == "POST":
        while True:
            message = await receive()
            if not message.get("more_body", False):
                break
    body = json.dumps({"ok": True}).encode()
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"application/json")],
    })
    await send({"type": "http.response.body", "body": body})


def request(
    contract,
    *,
    path: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    chunks: tuple[bytes, ...] = (),
) -> tuple[int, dict[str, str]]:
    raw_headers = [
        (key.lower().encode(), value.encode())
        for key, value in (headers or {}).items()
    ]
    messages = [
        {
            "type": "http.request",
            "body": chunk,
            "more_body": index < len(chunks) - 1,
        }
        for index, chunk in enumerate(chunks)
    ] or [{"type": "http.request", "body": b"", "more_body": False}]
    responses: list[dict[str, object]] = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        responses.append(message)

    middleware = contract.ServiceBoundaryMiddleware(
        ok_app,
        mode="required",
        allowed_callers={"edge": f"{CURRENT_TOKEN},{PREVIOUS_TOKEN}"},
        max_body_bytes=1024,
    )
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    asyncio.run(middleware(scope, receive, send))
    start = next(
        message
        for message in responses
        if message["type"] == "http.response.start"
    )
    response_headers = {
        key.decode(): value.decode()
        for key, value in start.get("headers", ())
    }
    return int(start["status"]), response_headers


class ServiceAuthContractTest(unittest.TestCase):
    def test_edge_proxies_inject_credentials_server_side(self) -> None:
        nginx = (
            ROOT / "services" / "frontend" / "nginx.conf"
        ).read_text(encoding="utf-8")
        dockerfile = (
            ROOT / "services" / "frontend" / "Dockerfile"
        ).read_text(encoding="utf-8")
        vite = (
            ROOT / "services" / "frontend" / "vite.config.ts"
        ).read_text(encoding="utf-8")
        entrypoint = (
            ROOT / "services" / "frontend" / "start-nginx.sh"
        ).read_text(encoding="utf-8")

        self.assertIn("X-Service-Identity edge", nginx)
        self.assertIn(
            "X-Internal-Service-Token ${EDGE_INTERNAL_PRIMARY_TOKEN}",
            nginx,
        )
        self.assertIn(
            "/etc/nginx/templates/default.conf.template",
            dockerfile,
        )
        self.assertIn("sed -i 's/\\r$//'", dockerfile)
        self.assertIn('"X-Service-Identity": "edge"', vite)
        self.assertIn(
            '"X-Internal-Service-Token": edgeToken',
            vite,
        )
        self.assertIn("recommendations", nginx)
        self.assertIn('"/api/recommendations"', vite)
        self.assertIn('${EDGE_INTERNAL_TOKEN:-}', entrypoint)
        self.assertIn("EDGE_INTERNAL_PRIMARY_TOKEN", entrypoint)

    def test_all_services_enforce_identity_rotation_and_body_limits(self) -> None:
        for path in MODULE_PATHS:
            with self.subTest(path=path):
                contract = load_contract(path)
                self.assertEqual(
                    request(contract, path="/health")[0],
                    200,
                )
                self.assertEqual(
                    request(contract, path="/api/private")[0],
                    401,
                )
                self.assertEqual(
                    request(
                        contract,
                        path="/api/private",
                        headers={
                            "X-Service-Identity": "quant-engine",
                            "X-Internal-Service-Token": CURRENT_TOKEN,
                        },
                    )[0],
                    401,
                )
                for token in (CURRENT_TOKEN, PREVIOUS_TOKEN):
                    self.assertEqual(
                        request(
                            contract,
                            path="/api/private",
                            headers={
                                "X-Service-Identity": "edge",
                                "X-Internal-Service-Token": token,
                            },
                        )[0],
                        200,
                    )
                self.assertEqual(
                    request(
                        contract,
                        path="/api/private",
                        method="POST",
                        headers={
                            "X-Service-Identity": "edge",
                            "X-Internal-Service-Token": CURRENT_TOKEN,
                            "Content-Length": "1025",
                        },
                    )[0],
                    413,
                )
                self.assertEqual(
                    request(
                        contract,
                        path="/api/private",
                        method="POST",
                        headers={
                            "X-Service-Identity": "edge",
                            "X-Internal-Service-Token": CURRENT_TOKEN,
                        },
                        chunks=(b"x" * 600, b"x" * 600),
                    )[0],
                    413,
                )

    def test_required_mode_fails_closed_and_compatibility_is_bounded(self) -> None:
        for path in MODULE_PATHS:
            with self.subTest(path=path):
                contract = load_contract(path)
                with self.assertRaisesRegex(RuntimeError, "Missing"):
                    contract.validate_service_auth_configuration(
                        mode="required",
                        deployment_profile="single-node",
                        allowed_callers={"edge": ""},
                    )
                with self.assertRaisesRegex(RuntimeError, "at least 32"):
                    contract.validate_service_auth_configuration(
                        mode="required",
                        deployment_profile="single-node",
                        allowed_callers={"edge": "short"},
                    )
                with self.assertRaisesRegex(RuntimeError, "multi-worker"):
                    contract.validate_service_auth_configuration(
                        mode="development-disabled",
                        deployment_profile="multi-worker",
                        allowed_callers={},
                    )
                contract.validate_service_auth_configuration(
                    mode="development-disabled",
                    deployment_profile="sandbox",
                    allowed_callers={},
                )


if __name__ == "__main__":
    unittest.main()
