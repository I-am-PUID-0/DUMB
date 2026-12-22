from functools import wraps
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.test_notice_preferences_api import AsgiClient


def isolated_api(method):
    @wraps(method)
    def run(self):
        identifier = (
            f"tests.test_startup_readiness_api.{type(self).__name__}.{method.__name__}"
        )
        if os.environ.get("DUMB_READINESS_TEST_ID") == identifier:
            return method(self)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", identifier],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "DUMB_READINESS_TEST_ID": identifier},
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    return run


class StartupReadinessApiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(
            patch.dict(
                os.environ, {"DUMB_AUTH_CONFIG_PATH": str(self.root / "users.json")}
            )
        )

    def client(self):
        from fastapi import FastAPI
        from api.routers.process import process_router
        from utils.dependencies import get_process_handler
        from utils.processes import ProcessHandler

        handler = object.__new__(ProcessHandler)
        self.enterContext(
            patch(
                "utils.processes.CONFIG_MANAGER",
                SimpleNamespace(
                    config={"example": {"enabled": True, "process_name": "Example"}},
                    get=lambda *_args, **_kwargs: None,
                    find_key_for_process=lambda name: (
                        ("example", None) if name == "Example" else (None, None)
                    ),
                    get_instance=lambda *_args: {
                        "enabled": True,
                        "process_name": "Example",
                    },
                ),
            )
        )
        with patch.object(ProcessHandler, "_write_startup_state"):
            handler.init_attributes(Mock())
        handler.startup_state_path = str(self.root / "startup.json")
        handler.set_startup_expected_services(["Example"])
        handler.external_processes["Example"] = os.getpid()
        handler.get_process_health = Mock(
            return_value={"status": "healthy", "reason": None}
        )
        handler.complete_startup({"Example": "Original launch failed"})
        app = FastAPI()
        app.include_router(process_router, prefix="/process")
        app.dependency_overrides[get_process_handler] = lambda: handler
        return AsgiClient(app), handler

    @isolated_api
    def test_recheck_is_authenticated_nonblocking_and_preserves_history(self):
        from utils.auth import create_access_token
        from utils.auth_config import AuthConfigManager, User

        manager = AuthConfigManager()
        manager.config.enabled = True
        manager.config.users = [
            User(username="fixture-account", password="unused-fixture-hash")
        ]
        manager.save_config()
        release = threading.Event()
        self.addCleanup(release.set)
        client, handler = self.client()
        original = handler._refresh_startup_readiness

        def refresh(**kwargs):
            if kwargs.get("force"):
                release.wait(3)
            return original(**kwargs)

        handler._refresh_startup_readiness = refresh
        headers = {"Authorization": "Bearer " + create_access_token("fixture-account")}
        body = {"expected_startup_id": handler.startup_id}
        with client:
            self.assertEqual(
                401,
                client.post("/process/startup-status/recheck", json=body).status_code,
            )
            self.assertEqual("idle", handler.startup_recheck["state"])
            received = client.get("/process/startup-status", headers=headers)
            self.assertEqual(200, received.status_code, received.text)
            self.assertEqual("no-store, private", received.headers["cache-control"])
            checked = client.post(
                "/process/startup-status/recheck", headers=headers, json=body
            )
            self.assertEqual(200, checked.status_code, checked.text)
            self.assertEqual("running", checked.json()["recheck"]["state"])
            self.assertEqual("no-store, private", checked.headers["cache-control"])
            self.assertEqual(
                {"Example": "Original launch failed"}, checked.json()["failures"]
            )
            self.assertEqual("degraded", checked.json()["phase"])
        release.set()
        deadline = time.monotonic() + 4
        while (
            handler._startup_status_view()["recheck"]["state"] == "running"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        self.assertEqual("complete", handler._startup_status_view()["recheck"]["state"])

    @isolated_api
    def test_restart_stop_gap_is_admitted_and_failed_resume_stays_required(self):
        from api.routers import process as routes
        from utils.auth_config import AuthConfigManager

        authorization = AuthConfigManager()
        authorization.config.enabled = False
        authorization.save_config()
        client, handler = self.client()
        # client() installs the exact fixture manager in the process module.
        from utils.processes import CONFIG_MANAGER as fixture_configuration

        handler._process_group_alive = Mock(return_value=False)
        observed = []

        def stop(name):
            observed.append(handler.active_startup_attempts.get("example", 0))
            handler.external_processes.pop(name, None)
            process = Mock(pid=12345)
            process.poll.return_value = 0
            handler._record_readiness_stopped(
                name,
                process,
                process.pid,
                handler._readiness_configuration_identity(name),
                handler._readiness_stop_generation(name),
            )
            self.assertEqual(
                handler.get_startup_status()["expected_services"], ["Example"]
            )

        handler.stop_process = Mock(side_effect=stop)
        updater = SimpleNamespace(
            auto_update=Mock(return_value=(None, "fixture failure"))
        )
        state = SimpleNamespace(get_status=Mock(return_value="stopped"))
        protection = Mock()
        protection.begin_planned.return_value = {
            "status": "allowed",
            "token": "fixture",
        }
        logger = Mock()
        client.app.dependency_overrides[routes.get_updater] = lambda: updater
        client.app.dependency_overrides[routes.get_api_state] = lambda: state
        client.app.dependency_overrides[routes.get_logger] = lambda: logger
        client.app.dependency_overrides[routes.get_media_protection_manager] = (
            lambda: protection
        )
        with (
            patch.object(routes, "CONFIG_MANAGER", fixture_configuration),
            patch.object(
                routes,
                "_run_migration_lifecycle_admitted",
                side_effect=lambda _name, _action, callback: callback(),
            ),
            client,
        ):
            response = client.post(
                "/process/restart-service", json={"process_name": "Example"}
            )
            self.assertEqual(response.status_code, 500, response.text)
            status = client.get("/process/startup-status").json()
        self.assertEqual(observed, [1])
        self.assertEqual(handler.active_startup_attempts, {})
        self.assertEqual(status["expected_services"], ["Example"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")
        self.assertEqual(status["failures"], {"Example": "Original launch failed"})

    @isolated_api
    def test_operator_stop_route_grants_verified_inactive_intent_without_disabling(
        self,
    ):
        from api.routers import process as routes
        from utils.auth_config import AuthConfigManager

        authorization = AuthConfigManager()
        authorization.config.enabled = False
        authorization.save_config()
        client, handler = self.client()
        from utils.processes import CONFIG_MANAGER as fixture_configuration

        handler.external_processes.clear()
        process = Mock(pid=12345)
        process.poll.return_value = 0
        handler.process_names["Example"] = process
        handler.processes[process.pid] = {
            "name": "Example",
            "internal_name": "Example",
            "process_obj": process,
        }
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        handler._signal_process_group = Mock(return_value=process.pid)
        handler._process_group_alive = Mock(return_value=False)
        handler._update_running_processes_file = Mock()
        state = SimpleNamespace(shutdown_in_progress=set())
        updater = SimpleNamespace(
            auto_update=Mock(
                side_effect=AssertionError("Deferred restart must not start")
            )
        )
        protection, logger = Mock(), Mock()
        protection.begin_planned.return_value = {
            "status": "allowed",
            "token": "fixture",
        }
        client.app.dependency_overrides[routes.get_updater] = lambda: updater
        client.app.dependency_overrides[routes.get_api_state] = lambda: state
        client.app.dependency_overrides[routes.get_logger] = lambda: logger
        client.app.dependency_overrides[routes.get_media_protection_manager] = (
            lambda: protection
        )
        with (
            patch.object(routes, "CONFIG_MANAGER", fixture_configuration),
            patch.object(routes, "record_diagnostic_event"),
            patch.object(
                routes,
                "_run_migration_lifecycle_admitted",
                side_effect=lambda _name, _action, callback: callback(),
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
            ),
            client,
        ):
            response = client.post(
                "/process/stop-service", json={"process_name": "Example"}
            )
            self.assertEqual(response.status_code, 200, response.text)
            status = client.get("/process/startup-status").json()
            protection.begin_planned.return_value = {
                "status": "deferred",
                "preflight": {},
            }
            deferred = client.post(
                "/process/restart-service", json={"process_name": "Example"}
            )
            self.assertEqual(deferred.status_code, 200, deferred.text)
            self.assertEqual(deferred.json()["status"], "protection_required")
            self.assertEqual(
                client.get("/process/startup-status").json()["expected_services"], []
            )
        self.assertTrue(fixture_configuration.config["example"]["enabled"])
        self.assertEqual(status["expected_services"], [])
        self.assertEqual(status["inactive_services"]["Example"]["state"], "stopped")
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertEqual(state.shutdown_in_progress, set())

    @isolated_api
    def test_stop_refusal_is_reported_and_media_protection_is_failed(self):
        from api.routers import process as routes
        from utils.auth_config import AuthConfigManager

        authorization = AuthConfigManager()
        authorization.config.enabled = False
        authorization.save_config()
        client, handler = self.client()
        handler.stop_process = Mock(return_value=(False, "Fixture lifecycle blocker"))
        state = SimpleNamespace(shutdown_in_progress=set())
        protection, logger = Mock(), Mock()
        protection.begin_planned.return_value = {
            "status": "allowed",
            "token": "fixture",
        }
        client.app.dependency_overrides[routes.get_api_state] = lambda: state
        client.app.dependency_overrides[routes.get_logger] = lambda: logger
        client.app.dependency_overrides[routes.get_media_protection_manager] = (
            lambda: protection
        )
        with (
            patch.object(routes, "record_diagnostic_event") as record_event,
            patch.object(
                routes,
                "_run_migration_lifecycle_admitted",
                side_effect=lambda _name, _action, callback: callback(),
            ),
            client,
        ):
            response = client.post(
                "/process/stop-service", json={"process_name": "Example"}
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("Fixture lifecycle blocker", response.json()["detail"])
        protection.complete_planned.assert_called_once_with("fixture", success=False)
        record_event.assert_not_called()
        self.assertEqual(state.shutdown_in_progress, set())

    @isolated_api
    def test_restart_refusal_does_not_count_existing_process_as_success(self):
        from api.routers import process as routes
        from utils.auth_config import AuthConfigManager
        from utils.processes import CONFIG_MANAGER as fixture_configuration

        authorization = AuthConfigManager()
        authorization.config.enabled = False
        authorization.save_config()
        client, handler = self.client()
        handler.stop_process = Mock(return_value=(False, "Fixture lifecycle blocker"))
        state = SimpleNamespace(get_status=Mock(return_value="running"))
        updater = SimpleNamespace(auto_update=Mock())
        protection, logger = Mock(), Mock()
        protection.begin_planned.return_value = {
            "status": "allowed",
            "token": "fixture",
        }
        client.app.dependency_overrides[routes.get_updater] = lambda: updater
        client.app.dependency_overrides[routes.get_api_state] = lambda: state
        client.app.dependency_overrides[routes.get_logger] = lambda: logger
        client.app.dependency_overrides[routes.get_media_protection_manager] = (
            lambda: protection
        )
        with (
            patch.object(routes, "CONFIG_MANAGER", fixture_configuration),
            patch.object(routes, "record_diagnostic_event") as record_event,
            patch.object(
                routes,
                "_run_migration_lifecycle_admitted",
                side_effect=lambda _name, _action, callback: callback(),
            ),
            client,
        ):
            response = client.post(
                "/process/restart-service", json={"process_name": "Example"}
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("Fixture lifecycle blocker", response.json()["detail"])
        updater.auto_update.assert_not_called()
        protection.complete_planned.assert_called_once_with("fixture", success=False)
        record_event.assert_not_called()

    @isolated_api
    def test_invalid_stale_and_oversized_requests_are_bounded_without_echo(self):
        from utils.auth_config import AuthConfigManager

        manager = AuthConfigManager()
        manager.config.enabled = False
        manager.save_config()
        client, handler = self.client()
        with client:
            for body in (
                {"expected_startup_id": "private-invalid"},
                {"expected_startup_id": handler.startup_id, "token": "private-invalid"},
                [],
            ):
                rejected = client.post("/process/startup-status/recheck", json=body)
                self.assertEqual(422, rejected.status_code, rejected.text)
                self.assertNotIn("private-invalid", rejected.text)
            stale = client.post(
                "/process/startup-status/recheck",
                json={"expected_startup_id": "0" * 64},
            )
            self.assertEqual(409, stale.status_code, stale.text)
            self.assertEqual("idle", handler.startup_recheck["state"])
            oversized = client.post(
                "/process/startup-status/recheck",
                content="x" * 1025,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(413, oversized.status_code, oversized.text)
            self.assertEqual("idle", handler.startup_recheck["state"])
