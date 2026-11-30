import importlib.util
import unittest
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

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


async def ok(request):
    if request.method == "POST":
        await request.body()
    return JSONResponse({"ok": True})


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

        self.assertIn("X-Service-Identity edge", nginx)
        self.assertIn(
            "X-Internal-Service-Token ${EDGE_INTERNAL_TOKEN}",
            nginx,
        )
        self.assertIn(
            "/etc/nginx/templates/default.conf.template",
            dockerfile,
        )
        self.assertIn('"X-Service-Identity": "edge"', vite)
        self.assertIn(
            '"X-Internal-Service-Token": process.env.EDGE_INTERNAL_TOKEN',
            vite,
        )

    def test_all_services_enforce_identity_rotation_and_body_limits(self) -> None:
        for path in MODULE_PATHS:
            with self.subTest(path=path):
                contract = load_contract(path)
                app = Starlette(routes=[
                    Route("/health", ok),
                    Route("/api/private", ok, methods=["GET", "POST"]),
                ])
                app.add_middleware(
                    contract.ServiceBoundaryMiddleware,
                    mode="required",
                    allowed_callers={
                        "edge": f"{CURRENT_TOKEN},{PREVIOUS_TOKEN}",
                    },
                    max_body_bytes=1024,
                )
                client = TestClient(app)

                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.get("/api/private").status_code, 401)
                self.assertEqual(
                    client.get(
                        "/api/private",
                        headers={
                            "X-Service-Identity": "quant-engine",
                            "X-Internal-Service-Token": CURRENT_TOKEN,
                        },
                    ).status_code,
                    401,
                )
                for token in (CURRENT_TOKEN, PREVIOUS_TOKEN):
                    self.assertEqual(
                        client.get(
                            "/api/private",
                            headers={
                                "X-Service-Identity": "edge",
                                "X-Internal-Service-Token": token,
                            },
                        ).status_code,
                        200,
                    )
                self.assertEqual(
                    client.post(
                        "/api/private",
                        headers={
                            "X-Service-Identity": "edge",
                            "X-Internal-Service-Token": CURRENT_TOKEN,
                            "Content-Length": "1025",
                        },
                    ).status_code,
                    413,
                )
                self.assertEqual(
                    client.post(
                        "/api/private",
                        headers={
                            "X-Service-Identity": "edge",
                            "X-Internal-Service-Token": CURRENT_TOKEN,
                        },
                        content=iter([b"x" * 600, b"x" * 600]),
                    ).status_code,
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

    def test_cors_preflight_uses_explicit_origin_with_edge_auth(self) -> None:
        contract = load_contract(MODULE_PATHS[0])
        app = Starlette(routes=[Route("/api/private", ok)])
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["https://market.lab.example"],
            allow_credentials=True,
            allow_methods=["GET", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )
        app.add_middleware(
            contract.ServiceBoundaryMiddleware,
            mode="required",
            allowed_callers={"edge": CURRENT_TOKEN},
            max_body_bytes=1024,
        )
        client = TestClient(app)
        headers = {
            "X-Service-Identity": "edge",
            "X-Internal-Service-Token": CURRENT_TOKEN,
            "Access-Control-Request-Method": "GET",
        }

        allowed = client.options(
            "/api/private",
            headers={**headers, "Origin": "https://market.lab.example"},
        )
        denied = client.options(
            "/api/private",
            headers={**headers, "Origin": "https://evil.example"},
        )

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(
            allowed.headers["access-control-allow-origin"],
            "https://market.lab.example",
        )
        self.assertEqual(denied.status_code, 400)
        self.assertNotIn("access-control-allow-origin", denied.headers)


if __name__ == "__main__":
    unittest.main()
