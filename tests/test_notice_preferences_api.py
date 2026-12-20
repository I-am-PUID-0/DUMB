"""Real FastAPI/auth contracts in fresh interpreters, never discovery stubs."""

from contextlib import nullcontext
from functools import wraps
import asyncio
import json as json_module
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from utils.notice_preferences import NoticePreferencesStore, ROOT_NAME


class AsgiClient:
    """Exercise actual ASGI routes without adding an optional HTTP client library."""

    def __init__(self, app):
        self.app = app

    def __enter__(self):
        return self

    def __exit__(self, *_unused):
        return False

    def request(self, method, path, *, json=None, content=None, headers=None):
        body = (
            json_module.dumps(json).encode() if json is not None else (content or b"")
        )
        if isinstance(body, str):
            body = body.encode()
        request_headers = {key.lower(): value for key, value in (headers or {}).items()}
        if json is not None:
            request_headers.setdefault("content-type", "application/json")
        messages, consumed = [], False

        async def receive():
            nonlocal consumed
            if consumed:
                return {"type": "http.disconnect"}
            consumed = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        async def execute():
            await self.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "root_path": "",
                    "query_string": b"",
                    "client": ("127.0.0.1", 12345),
                    "server": ("127.0.0.1", 80),
                    "headers": [
                        (key.encode(), value.encode())
                        for key, value in request_headers.items()
                    ],
                },
                receive,
                send,
            )

        asyncio.run(execute())
        start = next(
            message for message in messages if message["type"] == "http.response.start"
        )
        raw = b"".join(message.get("body", b"") for message in messages)

        class Response:
            status_code = start["status"]
            text = raw.decode()
            headers = {key.decode(): value.decode() for key, value in start["headers"]}

            @staticmethod
            def json():
                return json_module.loads(raw)

        return Response()

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def patch(self, path, **kwargs):
        return self.request("PATCH", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)


def isolated(method):
    @wraps(method)
    def run(self):
        identifier = (
            f"tests.test_notice_preferences_api.{type(self).__name__}.{method.__name__}"
        )
        if os.environ.get("DUMB_NOTICE_PREFERENCE_TEST_ID") == identifier:
            return method(self)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", identifier],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "DUMB_NOTICE_PREFERENCE_TEST_ID": identifier},
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    return run


class NoticePreferenceApiTests(unittest.TestCase):
    @isolated
    def test_native_signin_visibility_is_authenticated_bounded_and_namespace_bound(
        self,
    ):
        from api.routers.preferences import (
            get_cleanuparr_native_signin_preferences_store,
        )
        from utils.cleanuparr_native_signin_preferences import (
            CleanuparrNativeSigninPreferencesStore,
            native_signin_notice_subject,
        )

        _manager, token = self.enable_accounts()
        # PATCH and GET both include server_time in the compared snapshots.
        store = CleanuparrNativeSigninPreferencesStore(
            self.config, clock=lambda: 1000, persistence_work=lambda: nullcontext()
        )
        with self.client() as client:
            client.app.dependency_overrides[
                get_cleanuparr_native_signin_preferences_store
            ] = lambda: store
            url = "/preferences/cleanuparr-native-signin"
            rejected = client.get(url)
            self.assertEqual(rejected.status_code, 401)
            self.assertEqual(rejected.headers["cache-control"], "no-store, private")
            headers = {"Authorization": "Bearer " + token("example-account")}
            snapshot = client.get(url, headers=headers).json()
            subject = native_signin_notice_subject("Books")
            update = {
                "kind": "cleanuparr_native_signin",
                "subject": subject,
                "action": "dismiss",
            }
            saved = client.patch(
                url, headers=headers, json=self.body(snapshot, updates=[update])
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.headers["cache-control"], "no-store, private")
            self.assertEqual(saved.headers["vary"], "Authorization, Cookie")
            self.assertEqual(saved.json()["records"][0]["subject"], subject)
            self.assertTrue(saved.json()["records"][0]["dismissed"])
            self.assertEqual(client.get(url, headers=headers).json(), saved.json())
            for other in (
                {"Authorization": "Bearer " + token("second-account")},
                {
                    "Authorization": "Bearer "
                    + token("example-account", provider="oidc")
                },
            ):
                self.assertEqual(client.get(url, headers=other).json()["records"], [])
                self.assertEqual(
                    client.patch(
                        url,
                        headers=other,
                        json=self.body(saved.json(), updates=[update]),
                    ).status_code,
                    409,
                )
            for endpoint in ("/notices", "/cleanuparr-migration"):
                self.assertEqual(
                    client.get("/preferences" + endpoint, headers=headers).json()[
                        "records"
                    ],
                    [],
                )
            invalid = client.patch(
                url,
                headers=headers,
                json=self.body(
                    saved.json(), updates=[{**update, "password": "private-example"}]
                ),
            )
            self.assertEqual(invalid.status_code, 400, invalid.text)
            self.assertNotIn("private-example", invalid.text)
            self.assertEqual(
                client.patch(url, headers=headers, content=b" " * 32769).status_code,
                413,
            )
            restored = client.patch(
                url,
                headers=headers,
                json=self.body(saved.json(), updates=[{**update, "action": "restore"}]),
            )
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertEqual(restored.json()["records"], [])
        self.assertEqual(self.config.read_text(), "{}")

    @isolated
    def test_migration_visibility_has_its_own_authenticated_private_namespace(self):
        from api.routers.preferences import get_cleanuparr_notice_preferences_store
        from utils.cleanuparr_preferences import CleanuparrNoticePreferencesStore

        _manager, token = self.enable_accounts()
        migration_store = CleanuparrNoticePreferencesStore(
            self.config, persistence_work=lambda: nullcontext()
        )
        with self.client() as client:
            client.app.dependency_overrides[get_cleanuparr_notice_preferences_store] = (
                lambda: migration_store
            )
            url = "/preferences/cleanuparr-migration"
            rejected = client.get(url)
            self.assertEqual(rejected.status_code, 401)
            self.assertEqual(rejected.headers["cache-control"], "no-store, private")
            headers = {"Authorization": "Bearer " + token("example-account")}
            snapshot = client.get(url, headers=headers).json()
            subject = "cleanuparr:" + "a" * 64
            response = client.patch(
                url,
                headers=headers,
                json=self.body(
                    snapshot,
                    updates=[
                        {
                            "kind": "cleanuparr_migration",
                            "subject": subject,
                            "action": "snooze",
                            "duration_seconds": 7 * 86400,
                        }
                    ],
                ),
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["cache-control"], "no-store, private")
            self.assertIn("Authorization", response.headers["vary"])
            self.assertEqual(response.json()["records"][0]["subject"], subject)
            self.assertEqual(
                client.get("/preferences/notices", headers=headers).json()["records"],
                [],
            )
            other = {"Authorization": "Bearer " + token("second-account")}
            self.assertEqual(client.get(url, headers=other).json()["records"], [])
            cross_account = client.patch(
                url,
                headers=other,
                json=self.body(
                    response.json(),
                    updates=[
                        {
                            "kind": "cleanuparr_migration",
                            "subject": subject,
                            "action": "dismiss",
                        }
                    ],
                ),
            )
            self.assertEqual(cross_account.status_code, 409)
            self.assertEqual(
                cross_account.headers["cache-control"], "no-store, private"
            )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.store = NoticePreferencesStore(
            self.config, persistence_work=lambda: nullcontext()
        )
        self.environment = patch.dict(
            os.environ, {"DUMB_AUTH_CONFIG_PATH": str(self.parent / "users.json")}
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def client(self, store=None):
        from fastapi import FastAPI
        from api.routers.preferences import (
            get_notice_preferences_store,
            preferences_router,
        )

        app = FastAPI()
        app.include_router(preferences_router, prefix="/preferences")
        app.dependency_overrides[get_notice_preferences_store] = (
            lambda: store or self.store
        )
        return AsgiClient(app)

    @staticmethod
    def body(snapshot, **change):
        return {
            "expected_installation_id": snapshot["installation_id"],
            "expected_principal_id": snapshot["principal_id"],
            "updates": [
                {
                    "kind": "project_update",
                    "subject": "project:example:2.0.0",
                    "action": "dismiss",
                }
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
            User(username="example-account", password="unused-fixture-hash"),
            User(username="second-account", password="unused-fixture-hash"),
        ]
        manager.save_config()
        return manager, create_access_token

    @isolated
    def test_shared_get_patch_contract_and_first_write_context_binding(self):
        with self.client() as client:
            first = client.get("/preferences/notices")
            self.assertEqual(200, first.status_code, first.text)
            self.assertEqual("no-store, private", first.headers["cache-control"])
            snapshot = first.json()
            self.assertEqual(1, snapshot["schema_version"])
            self.assertEqual("shared", snapshot["principal_scope"])
            self.assertIsNone(snapshot["installation_id"])
            self.assertFalse((self.parent / ROOT_NAME).exists())
            saved = client.patch("/preferences/notices", json=self.body(snapshot))
            self.assertEqual(200, saved.status_code, saved.text)
            self.assertEqual("no-store, private", saved.headers["cache-control"])
            self.assertTrue(saved.json()["records"][0]["dismissed"])
            self.assertNotEqual(snapshot["principal_id"], saved.json()["principal_id"])
            retried = client.patch("/preferences/notices", json=self.body(snapshot))
            self.assertEqual(409, retried.status_code, retried.text)
            self.assertEqual("no-store, private", retried.headers["cache-control"])
            self.assertEqual(
                saved.json()["records"],
                client.get("/preferences/notices").json()["records"],
            )

    @isolated
    def test_accounts_and_identity_providers_never_read_each_others_choices(self):
        _manager, token = self.enable_accounts()
        with self.client() as client:

            def headers(name="example-account", provider="local"):
                return {"Authorization": "Bearer " + token(name, provider=provider)}

            alice = headers()
            snapshot = client.get("/preferences/notices", headers=alice).json()
            saved = client.patch(
                "/preferences/notices", headers=alice, json=self.body(snapshot)
            )
            self.assertEqual(200, saved.status_code, saved.text)
            self.assertEqual("account", saved.json()["principal_scope"])
            for identity in (headers("second-account"), headers(provider="oidc")):
                other = client.get("/preferences/notices", headers=identity)
                self.assertEqual(200, other.status_code, other.text)
                self.assertEqual([], other.json()["records"])
                switched = client.patch(
                    "/preferences/notices",
                    headers=identity,
                    json=self.body(saved.json()),
                )
                self.assertEqual(409, switched.status_code, switched.text)
            self.assertEqual(
                saved.json()["records"],
                client.get("/preferences/notices", headers=alice).json()["records"],
            )

    @isolated
    def test_authentication_is_required_and_revoked_or_wrong_token_types_are_refused(
        self,
    ):
        from utils.auth import create_refresh_token

        manager, token = self.enable_accounts()
        with self.client() as client:
            self.assertEqual(401, client.get("/preferences/notices").status_code)
            for bearer in (
                "invalid-token",
                create_refresh_token("example-account"),
                token("example-account", provider="unsupported"),
            ):
                self.assertEqual(
                    401,
                    client.get(
                        "/preferences/notices",
                        headers={"Authorization": "Bearer " + bearer},
                    ).status_code,
                )
            valid = token("example-account")
            manager.config.users[0].disabled = True
            manager.save_config()
            self.assertEqual(
                401,
                client.get(
                    "/preferences/notices", headers={"Authorization": "Bearer " + valid}
                ).status_code,
            )
        self.assertFalse((self.parent / ROOT_NAME).exists())

    @isolated
    def test_auth_disabled_never_uses_a_browser_supplied_account_selector(self):
        with self.client() as client:
            snapshot = client.get(
                "/preferences/notices",
                headers={"Authorization": "Bearer invalid-token"},
            ).json()
            self.assertEqual("shared", snapshot["principal_scope"])
            result = client.patch(
                "/preferences/notices",
                json=self.body(snapshot, principal_id="client-selected-account"),
            )
            self.assertEqual(422, result.status_code, result.text)
            self.assertNotIn("client-selected-account", result.text)
            self.assertFalse((self.parent / ROOT_NAME).exists())

    @isolated
    def test_bindings_are_required_and_controller_replacement_is_rejected_before_write(
        self,
    ):
        with self.client() as first:
            snapshot = first.get("/preferences/notices").json()
            incomplete = {"updates": self.body(snapshot)["updates"]}
            self.assertEqual(
                422, first.patch("/preferences/notices", json=incomplete).status_code
            )
        replacement = NoticePreferencesStore(
            self.config,
            context_nonce="replacement",
            persistence_work=lambda: nullcontext(),
        )
        with self.client(replacement) as second:
            result = second.patch("/preferences/notices", json=self.body(snapshot))
            self.assertEqual(409, result.status_code, result.text)
        self.assertFalse((self.parent / ROOT_NAME).exists())

    @isolated
    def test_invalid_operations_and_request_size_are_bounded(self):
        with self.client() as client:
            snapshot = client.get("/preferences/notices").json()
            invalid = [
                {
                    "kind": "setup_checklist",
                    "subject": "run-example",
                    "action": "complete",
                }
            ]
            self.assertEqual(
                400,
                client.patch(
                    "/preferences/notices", json=self.body(snapshot, updates=invalid)
                ).status_code,
            )
            too_many = self.body(snapshot)["updates"] * 33
            self.assertEqual(
                422,
                client.patch(
                    "/preferences/notices", json=self.body(snapshot, updates=too_many)
                ).status_code,
            )
            oversized = client.patch(
                "/preferences/notices",
                content="x" * 32769,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(413, oversized.status_code, oversized.text)
            self.assertEqual(
                405, client.post("/preferences/notices", json={}).status_code
            )
        self.assertFalse((self.parent / ROOT_NAME).exists())

    @isolated
    def test_walkthrough_position_accepts_null_action_and_cannot_change_runs(self):
        with self.client() as client:
            snapshot = client.get("/preferences/notices").json()
            position = {
                "runId": "run-example",
                "activeActionId": None,
                "includeOptionalChecks": True,
                "paused": False,
            }
            update = {
                "kind": "setup_walkthrough",
                "subject": "run-example",
                "action": "position",
                "value": position,
            }
            result = client.patch(
                "/preferences/notices", json=self.body(snapshot, updates=[update])
            )
            self.assertEqual(200, result.status_code, result.text)
            self.assertEqual(position, result.json()["records"][0]["value"])
            update["value"] = {**position, "runId": "different-run"}
            rejected = client.patch(
                "/preferences/notices", json=self.body(result.json(), updates=[update])
            )
            self.assertEqual(400, rejected.status_code, rejected.text)

    @isolated
    def test_optional_storage_failure_is_visible_and_retains_state(self):
        with self.client() as client:
            snapshot = client.get("/preferences/notices").json()
            saved = client.patch("/preferences/notices", json=self.body(snapshot))
            self.assertEqual(200, saved.status_code, saved.text)
            state = self.parent / ROOT_NAME / "state.json"
            state.write_text("retained-invalid-fixture")
            unavailable = client.get("/preferences/notices")
            self.assertEqual(503, unavailable.status_code, unavailable.text)
            self.assertEqual("retained-invalid-fixture", state.read_text())
            self.assertEqual("{}", self.config.read_text())
