from functools import wraps
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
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
