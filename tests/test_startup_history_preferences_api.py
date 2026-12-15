"""Real authenticated startup-history routes, isolated from discovery stubs."""

from contextlib import nullcontext
from functools import wraps
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_notice_preferences_api import AsgiClient
from utils.notice_preferences import NoticePreferencesStore
from utils.startup_history_preferences import (
    STARTUP_HISTORY_ROOT_NAME,
    StartupHistoryPreferencesStore,
)


def isolated(method):
    @wraps(method)
    def run(self):
        identifier = f"tests.test_startup_history_preferences_api.{type(self).__name__}.{method.__name__}"
        if os.environ.get("DUMB_STARTUP_HISTORY_TEST_ID") == identifier:
            return method(self)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", identifier],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "DUMB_STARTUP_HISTORY_TEST_ID": identifier},
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    return run


class StartupHistoryPreferenceApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.store = StartupHistoryPreferencesStore(
            self.config, persistence_work=lambda: nullcontext()
        )
        self.legacy = NoticePreferencesStore(
            self.config, persistence_work=lambda: nullcontext()
        )
        self.status = {
            "phase": "degraded",
            "startup_id": "b" * 64,
            "startup_history_subject": "a" * 64,
            "startup_history_dismissible": True,
            "current_readiness": {
                "protocol": 1,
                "state": "ready",
                "fresh": True,
                "checked_at": 1000,
            },
        }
        environment = patch.dict(
            os.environ, {"DUMB_AUTH_CONFIG_PATH": str(self.parent / "users.json")}
        )
        environment.start()
        self.addCleanup(environment.stop)

    def client(self, store=None):
        from fastapi import FastAPI
        from api.routers.preferences import (
            get_notice_preferences_store,
            get_startup_history_preferences_store,
            get_startup_history_status,
            preferences_router,
        )

        app = FastAPI()
        app.include_router(preferences_router, prefix="/preferences")
        app.dependency_overrides[get_notice_preferences_store] = lambda: self.legacy
        app.dependency_overrides[get_startup_history_preferences_store] = (
            lambda: store or self.store
        )
        app.dependency_overrides[get_startup_history_status] = lambda: self.status
        return AsgiClient(app)

    @staticmethod
    def body(snapshot, subject="a" * 64, action="dismiss", **change):
        return {
            "expected_installation_id": snapshot["installation_id"],
            "expected_principal_id": snapshot["principal_id"],
            "updates": [
                {"kind": "startup_history", "subject": subject, "action": action}
            ],
            **change,
        }

    def enable_accounts(self):
        from utils.auth_config import AuthConfigManager, User
        from utils.auth import create_access_token

        manager = AuthConfigManager()
        manager.config.enabled = True
        manager.config.mode = "hybrid"
        manager.config.oidc = {"enabled": True, "allowed_groups": []}
        manager.config.users = [
            User(username="fixture-account", password="unused-fixture-hash"),
            User(username="second-fixture", password="unused-fixture-hash"),
        ]
        manager.save_config()
        return manager, create_access_token

    @isolated
    def test_dismissal_is_private_durable_and_absent_from_legacy_wire(self):
        with self.client() as client:
            response = client.get("/preferences/startup-history")
            self.assertEqual(200, response.status_code, response.text)
            self.assertEqual("no-store, private", response.headers["cache-control"])
            self.assertEqual([], response.json()["records"])
            self.assertFalse((self.parent / STARTUP_HISTORY_ROOT_NAME).exists())
            saved = client.patch(
                "/preferences/startup-history", json=self.body(response.json())
            )
            self.assertEqual(200, saved.status_code, saved.text)
            self.assertEqual("no-store, private", saved.headers["cache-control"])
            self.assertEqual("startup_history", saved.json()["records"][0]["kind"])
            self.assertEqual(
                saved.json()["records"],
                client.get("/preferences/startup-history").json()["records"],
            )
            self.assertEqual([], client.get("/preferences/notices").json()["records"])
            self.assertEqual(
                409,
                client.patch(
                    "/preferences/startup-history", json=self.body(response.json())
                ).status_code,
            )

    @isolated
    def test_active_degraded_recovery_and_changed_subject_cannot_be_dismissed(self):
        with self.client() as client:
            snapshot = client.get("/preferences/startup-history").json()
            for phase, dismissible, subject in (
                ("degraded", False, "a" * 64),
                ("recovery_required", False, "a" * 64),
                ("stabilizing", False, "a" * 64),
                ("degraded", True, "c" * 64),
            ):
                with self.subTest(phase=phase, subject=subject):
                    self.status.update(
                        phase=phase,
                        startup_history_dismissible=dismissible,
                        startup_history_subject=subject,
                    )
                    rejected = client.patch(
                        "/preferences/startup-history", json=self.body(snapshot)
                    )
                    self.assertEqual(409, rejected.status_code, rejected.text)
                    self.assertEqual(
                        "startup_history_not_dismissible",
                        rejected.json()["detail"]["code"],
                    )
            self.assertFalse((self.parent / STARTUP_HISTORY_ROOT_NAME).exists())

    @isolated
    def test_restore_and_forget_are_presentation_only_during_recovery(self):
        with self.client() as client:
            snapshot = client.get("/preferences/startup-history").json()
            saved = client.patch(
                "/preferences/startup-history", json=self.body(snapshot)
            ).json()
            self.status.update(
                phase="recovery_required", startup_history_dismissible=False
            )
            restored = client.patch(
                "/preferences/startup-history", json=self.body(saved, action="restore")
            )
            self.assertEqual(200, restored.status_code, restored.text)
            self.assertEqual([], restored.json()["records"])
            forgotten = client.patch(
                "/preferences/startup-history",
                json=self.body(restored.json(), action="forget"),
            )
            self.assertEqual(200, forgotten.status_code, forgotten.text)
            self.assertEqual("recovery_required", self.status["phase"])
            self.assertFalse(self.status["startup_history_dismissible"])

    @isolated
    def test_accounts_providers_authentication_and_revocation_remain_isolated(self):
        from utils.auth import create_refresh_token

        manager, token = self.enable_accounts()
        with self.client() as client:
            self.assertEqual(
                401, client.get("/preferences/startup-history").status_code
            )
            for bearer in (
                "invalid-token",
                create_refresh_token("fixture-account"),
                token("fixture-account", provider="unsupported"),
            ):
                self.assertEqual(
                    401,
                    client.get(
                        "/preferences/startup-history",
                        headers={"Authorization": "Bearer " + bearer},
                    ).status_code,
                )
            headers = {"Authorization": "Bearer " + token("fixture-account")}
            snapshot = client.get(
                "/preferences/startup-history", headers=headers
            ).json()
            saved = client.patch(
                "/preferences/startup-history",
                headers=headers,
                json=self.body(snapshot),
            )
            self.assertEqual(200, saved.status_code, saved.text)
            for name, provider in (
                ("second-fixture", "local"),
                ("fixture-account", "oidc"),
            ):
                identity = {"Authorization": "Bearer " + token(name, provider=provider)}
                other = client.get("/preferences/startup-history", headers=identity)
                self.assertEqual([], other.json()["records"])
                self.assertEqual(
                    409,
                    client.patch(
                        "/preferences/startup-history",
                        headers=identity,
                        json=self.body(saved.json()),
                    ).status_code,
                )
            manager.config.users[0].disabled = True
            manager.save_config()
            self.assertEqual(
                401,
                client.get("/preferences/startup-history", headers=headers).status_code,
            )

    @isolated
    def test_requests_are_bounded_and_never_echo_supplied_invalid_fields(self):
        with self.client() as client:
            snapshot = client.get("/preferences/startup-history").json()
            for body in (
                self.body(snapshot, subject="private-invalid-subject"),
                self.body(snapshot, action="seen"),
                self.body(snapshot, action="complete"),
            ):
                rejected = client.patch("/preferences/startup-history", json=body)
                self.assertEqual(400, rejected.status_code, rejected.text)
                self.assertNotIn("private-invalid-subject", rejected.text)
            selected = client.patch(
                "/preferences/startup-history",
                json=self.body(snapshot, account="private-invalid-account"),
            )
            self.assertEqual(422, selected.status_code, selected.text)
            self.assertNotIn("private-invalid-account", selected.text)
            oversized = client.patch(
                "/preferences/startup-history",
                content="x" * 32769,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(413, oversized.status_code, oversized.text)
            self.assertFalse((self.parent / STARTUP_HISTORY_ROOT_NAME).exists())
