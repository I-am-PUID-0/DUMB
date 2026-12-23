import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from api.routers import metrics as metrics_router


class PrometheusMetricsRouterTests(unittest.TestCase):
    def run_endpoint(self, authorization, collector):
        return asyncio.run(
            metrics_router.get_prometheus_metrics(
                authorization=authorization, collector=collector
            )
        )

    def assert_endpoint_error(self, expected_status, authorization, collector):
        try:
            self.run_endpoint(authorization, collector)
        except Exception as error:
            self.assertEqual(getattr(error, "status_code", None), expected_status)
            return error
        self.fail(f"Expected HTTP {expected_status} from the Prometheus endpoint")

    def test_endpoint_is_disabled_without_a_scrape_token(self):
        collector = type("Collector", (), {})()

        with tempfile.TemporaryDirectory() as temp_dir:
            secret_path = Path(temp_dir) / "absent-token"
            with (
                patch.object(
                    metrics_router, "_PROMETHEUS_TOKEN_SECRET_PATH", secret_path
                ),
                patch.dict(os.environ, {"DUMB_PROMETHEUS_TOKEN": "  "}),
            ):
                error = self.assert_endpoint_error(404, "Bearer any-token", collector)

        self.assertEqual(error.status_code, 404)

    def test_endpoint_rejects_missing_or_incorrect_bearer_tokens(self):
        collector = type("Collector", (), {})()

        with tempfile.TemporaryDirectory() as temp_dir:
            secret_path = Path(temp_dir) / "absent-token"
            with (
                patch.object(
                    metrics_router, "_PROMETHEUS_TOKEN_SECRET_PATH", secret_path
                ),
                patch.dict(os.environ, {"DUMB_PROMETHEUS_TOKEN": "scrape-secret"}),
            ):
                for authorization in (
                    None,
                    "Basic scrape-secret",
                    "Bearer wrong",
                    "Bearer inválido",
                ):
                    with self.subTest(authorization=authorization):
                        error = self.assert_endpoint_error(
                            401, authorization, collector
                        )
                        self.assertEqual(error.headers["WWW-Authenticate"], "Bearer")

    def test_valid_bearer_returns_only_system_metrics(self):
        system = {
            "cpu_percent": 42.0,
            "disk": {"total": 1000, "path": "/secret/path"},
            "network_interfaces": [{"name": "secret-interface"}],
        }

        class FakeCollector:
            def system_metrics(self):
                return system

            def snapshot(self):
                raise AssertionError("the Prometheus scrape must not collect services")

        with tempfile.TemporaryDirectory() as temp_dir:
            secret_path = Path(temp_dir) / "absent-token"
            with (
                patch.object(
                    metrics_router, "_PROMETHEUS_TOKEN_SECRET_PATH", secret_path
                ),
                patch.dict(os.environ, {"DUMB_PROMETHEUS_TOKEN": "scrape-secret"}),
            ):
                response = self.run_endpoint("Bearer scrape-secret", FakeCollector())

        body = response.body.decode("utf-8")
        self.assertIn("dumb_system_cpu_usage_percent 42.0", body)
        self.assertNotIn("/secret/path", body)
        self.assertNotIn("secret-interface", body)
        self.assertIn("text/plain", response.headers["content-type"])

    def test_docker_secret_takes_precedence_over_the_environment_token(self):
        collector = type("Collector", (), {"system_metrics": lambda self: {}})()

        with tempfile.TemporaryDirectory() as temp_dir:
            secret_path = Path(temp_dir) / "prometheus-token"
            secret_path.write_text("docker-secret\n", encoding="utf-8")
            with (
                patch.object(
                    metrics_router, "_PROMETHEUS_TOKEN_SECRET_PATH", secret_path
                ),
                patch.dict(os.environ, {"DUMB_PROMETHEUS_TOKEN": "env-secret"}),
            ):
                self.assert_endpoint_error(401, "Bearer env-secret", collector)
                response = self.run_endpoint("Bearer docker-secret", collector)

        self.assertIn("text/plain", response.headers["content-type"])

    def test_system_collection_does_not_block_the_event_loop(self):
        release_collection = threading.Event()
        collection_entered = threading.Event()

        class FakeCollector:
            def system_metrics(self):
                collection_entered.set()
                release_collection.wait()
                return {"cpu_percent": 1.0}

        async def verify_responsiveness():
            request = asyncio.create_task(
                metrics_router.get_prometheus_metrics(
                    authorization="Bearer scrape-secret", collector=FakeCollector()
                )
            )
            entered = await asyncio.to_thread(collection_entered.wait, 1)
            await asyncio.sleep(0.02)
            responsive = not release_collection.is_set()
            release_collection.set()
            await request
            return entered, responsive

        release_timer = threading.Timer(2, release_collection.set)
        release_timer.start()
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                secret_path = Path(temp_dir) / "absent-token"
                with (
                    patch.object(
                        metrics_router,
                        "_PROMETHEUS_TOKEN_SECRET_PATH",
                        secret_path,
                    ),
                    patch.dict(os.environ, {"DUMB_PROMETHEUS_TOKEN": "scrape-secret"}),
                ):
                    entered, responsive = asyncio.run(verify_responsiveness())
        finally:
            release_collection.set()
            release_timer.cancel()

        self.assertTrue(entered)
        self.assertTrue(responsive)


if __name__ == "__main__":
    unittest.main()
