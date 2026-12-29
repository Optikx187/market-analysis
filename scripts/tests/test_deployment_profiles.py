import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(shutil.which("docker"), "Docker is required")
class DeploymentProfileTest(unittest.TestCase):
    def render(
        self,
        profile: str,
        *,
        enable_profile: bool = False,
        environment: dict[str, str] | None = None,
    ) -> dict:
        command = [
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            f"deploy/compose.{profile}.yml",
        ]
        if enable_profile:
            command.extend(["--profile", profile])
        command.extend(["config", "--format", "json"])
        result = subprocess.run(
            command,
            cwd=ROOT,
            env={**os.environ, **(environment or {})},
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_edge_only(self, model: dict) -> None:
        published = {
            name: service.get("ports", [])
            for name, service in model["services"].items()
            if service.get("ports")
        }
        self.assertEqual(set(published), {"frontend"})
        self.assertEqual(published["frontend"][0]["target"], 80)
        services = model["services"]
        for name in (
            "data-ingestion",
            "quant-engine",
            "quant-scanner-worker",
            "portfolio-engine",
            "notification-gateway",
        ):
            self.assertEqual(
                services[name]["environment"]["INTERNAL_SERVICE_AUTH_MODE"],
                "required",
            )
        expected_tokens = {
            "data-ingestion": {
                "EDGE_INTERNAL_TOKEN",
                "DATA_INGESTION_INTERNAL_TOKEN",
                "QUANT_ENGINE_INTERNAL_TOKEN",
                "PORTFOLIO_ENGINE_INTERNAL_TOKEN",
            },
            "quant-engine": {
                "EDGE_INTERNAL_TOKEN",
                "QUANT_ENGINE_INTERNAL_TOKEN",
                "PORTFOLIO_ENGINE_INTERNAL_TOKEN",
            },
            "quant-scanner-worker": {"QUANT_ENGINE_INTERNAL_TOKEN"},
            "portfolio-engine": {
                "EDGE_INTERNAL_TOKEN",
                "DATA_INGESTION_INTERNAL_TOKEN",
                "QUANT_ENGINE_INTERNAL_TOKEN",
                "PORTFOLIO_ENGINE_INTERNAL_TOKEN",
                "NOTIFICATION_GATEWAY_INTERNAL_TOKEN",
            },
            "notification-gateway": {
                "EDGE_INTERNAL_TOKEN",
                "QUANT_ENGINE_INTERNAL_TOKEN",
                "NOTIFICATION_GATEWAY_INTERNAL_TOKEN",
            },
        }
        for name, expected in expected_tokens.items():
            actual = {
                key
                for key in services[name]["environment"]
                if key.endswith("_INTERNAL_TOKEN")
                and key != "INTERNAL_SERVICE_TOKEN"
            }
            self.assertEqual(actual, expected)
        self.assertIn(
            "EDGE_INTERNAL_TOKEN",
            services["frontend"]["environment"],
        )

    def test_single_node_is_edge_only(self) -> None:
        model = self.render("single-node")
        self.assert_edge_only(model)
        for name in (
            "data-ingestion",
            "quant-engine",
            "portfolio-engine",
            "notification-gateway",
        ):
            self.assertEqual(
                model["services"][name]["environment"]["DEPLOYMENT_PROFILE"],
                "single-node",
            )

    def test_notification_worker_uses_frontend_public_url(self) -> None:
        model = self.render(
            "single-node",
            environment={
                "PUBLIC_BASE_URL": "",
                "FRONTEND_PORT": "3313",
            },
        )
        services = model["services"]
        gateway = services["notification-gateway"]["environment"]
        worker = services["notification-delivery-worker"]["environment"]

        self.assertEqual(worker["PUBLIC_BASE_URL"], gateway["PUBLIC_BASE_URL"])
        self.assertEqual(worker["FRONTEND_PORT"], gateway["FRONTEND_PORT"])
        self.assertEqual(worker["FRONTEND_PORT"], "3313")

    def test_sandbox_worker_uses_gateway_public_url_default(self) -> None:
        model = self.render(
            "sandbox",
            environment={"PUBLIC_BASE_URL": ""},
        )
        services = model["services"]
        gateway = services["notification-gateway"]["environment"]
        worker = services["notification-delivery-worker"]["environment"]

        self.assertEqual(worker["PUBLIC_BASE_URL"], "http://sandbox.market.test")
        self.assertEqual(worker["PUBLIC_BASE_URL"], gateway["PUBLIC_BASE_URL"])

    def test_sandbox_is_isolated_and_offline_safe(self) -> None:
        model = self.render("sandbox")
        self.assert_edge_only(model)
        services = model["services"]
        self.assertEqual(services["data-ingestion"]["environment"]["MARKET_DATA_MODE"], "fake")
        self.assertEqual(
            services["notification-gateway"]["environment"]["NOTIFICATION_MODE"],
            "fake",
        )
        for name in (
            "data-ingestion",
            "quant-engine",
            "quant-scanner-worker",
            "portfolio-engine",
            "notification-gateway",
        ):
            self.assertEqual(
                services[name]["environment"]["AUTH_ENABLED"],
                "true",
            )
        self.assertEqual(
            services["portfolio-engine"]["environment"]["LIVE_TRADING_ENABLED"],
            "false",
        )
        self.assertEqual(
            services["quant-scanner-worker"]["environment"]["SCAN_ENABLED"],
            "false",
        )
        self.assertTrue(
            services["data-ingestion"]["environment"]["BINANCE_REST_URL"].startswith(
                "https://binance.invalid/"
            )
        )
        volume_sources = {
            volume["source"]
            for name in (
                "data-ingestion",
                "quant-engine",
                "quant-scanner-worker",
                "portfolio-engine",
                "notification-gateway",
            )
            for volume in services[name].get("volumes", [])
            if volume["type"] == "volume"
        }
        self.assertEqual(
            volume_sources,
            {
                "sandbox-data-ingestion-db",
                "sandbox-quant-engine-db",
                "sandbox-portfolio-db",
                "sandbox-notification-gateway-db",
            },
        )

    def test_multi_worker_adds_private_lease_workers(self) -> None:
        model = self.render("multi-worker", enable_profile=True)
        self.assert_edge_only(model)
        worker = model["services"]["quant-scanner-worker"]
        self.assertFalse(worker.get("ports"))
        self.assertEqual(
            worker["command"],
            ["python", "-m", "app.scanner_worker"],
        )
        self.assertEqual(
            worker["environment"]["BACKTEST_DATABASE_PATH"],
            "/app/data/backtests.db",
        )
        self.assertEqual(
            worker["healthcheck"]["test"],
            ["CMD", "python", "-m", "app.scanner_worker_healthcheck"],
        )
        self.assertEqual(
            worker["environment"]["SCANNER_WORKER_STALE_SECONDS"],
            "30",
        )
        self.assertEqual(worker["deploy"]["replicas"], 2)

    def test_postgresql_uses_shared_storage_and_preserves_sqlite_source(self) -> None:
        model = self.render("postgresql", enable_profile=True)
        self.assert_edge_only(model)
        services = model["services"]
        ingestion = services["data-ingestion"]
        research = services["quant-engine"]
        scanner_worker = services["quant-scanner-worker"]
        portfolio = services["portfolio-engine"]
        self.assertEqual(
            ingestion["environment"]["MARKET_DATA_STORAGE_BACKEND"],
            "postgresql",
        )
        self.assertTrue(
            ingestion["environment"]["DATABASE_URL"].startswith(
                "postgresql+asyncpg://"
            )
        )
        runner = services["migration-runner"]
        self.assertFalse(runner.get("ports"))
        operations = services["postgresql-operations"]
        self.assertFalse(operations.get("ports"))
        self.assertTrue(
            operations["environment"]["POSTGRES_OPERATIONS_DATABASE_URL"].startswith(
                "postgresql://"
            )
        )
        source_mounts = {
            volume["source"]: volume
            for volume in runner["volumes"]
            if volume["source"] in {
                "data-ingestion-db",
                "quant-engine-db",
                "portfolio-db",
            }
        }
        self.assertEqual(
            set(source_mounts),
            {
                "data-ingestion-db",
                "quant-engine-db",
                "portfolio-db",
            },
        )
        self.assertTrue(
            all(volume["read_only"] for volume in source_mounts.values())
        )
        source_volume = next(
            volume
            for volume in ingestion["volumes"]
            if volume["source"] == "data-ingestion-db"
        )
        self.assertTrue(source_volume["read_only"])
        self.assertEqual(
            research["environment"]["RESEARCH_STORAGE_BACKEND"],
            "postgresql",
        )
        self.assertTrue(
            research["environment"]["RESEARCH_DATABASE_URL"].startswith(
                "postgresql+psycopg://"
            )
        )
        self.assertTrue(
            scanner_worker["environment"][
                "RESEARCH_DATABASE_URL"
            ].startswith("postgresql+psycopg://")
        )
        research_source = next(
            volume
            for volume in research["volumes"]
            if volume["source"] == "quant-engine-db"
        )
        self.assertTrue(research_source["read_only"])
        self.assertTrue(
            any(
                volume["source"] == "research-artifacts"
                and volume["target"] == "/app/artifacts"
                and not volume.get("read_only", False)
                for volume in research["volumes"]
            )
        )
        self.assertEqual(
            portfolio["environment"]["PORTFOLIO_STORAGE_BACKEND"],
            "postgresql",
        )
        self.assertTrue(
            portfolio["environment"]["DATABASE_URL"].startswith(
                "postgresql+asyncpg://"
            )
        )
        portfolio_source = next(
            volume
            for volume in portfolio["volumes"]
            if volume["source"] == "portfolio-db"
        )
        self.assertTrue(portfolio_source["read_only"])
        self.assertEqual(
            services["postgresql"]["image"],
            "postgres:16-alpine",
        )


if __name__ == "__main__":
    unittest.main()
