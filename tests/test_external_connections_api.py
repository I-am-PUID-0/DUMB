"""Real ASGI, JWT validation, private stores and synthetic Arr observations."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_notice_preferences_api import AsgiClient

BASE = "/process/external-connections"
EXPECTED_FAMILIES = (
    "radarr",
    "sonarr",
    "prowlarr",
    "lidarr",
    "whisparr",
    "plex",
    "jellyfin",
    "emby",
    "sabnzbd",
    "qbittorrent",
    "seerr",
)


class ExternalConnectionApiTests(unittest.TestCase):
    def test_family_capability_is_statically_readable_for_docs(self):
        # The media planner follows module imports and literal sequences, not
        # function-local statements or runtime conversions of the family list.
        root = Path(__file__).resolve().parents[1]
        router = ast.parse((root / "api/routers/process.py").read_bytes())
        (endpoint,) = (
            node
            for node in router.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "get_capabilities"
        )
        self.assertEqual(len(endpoint.body), 1)
        self.assertIsInstance(endpoint.body[0], ast.Return)
        result = endpoint.body[0].value
        self.assertIsInstance(result, ast.Dict)
        (expression,) = (
            value
            for key, value in zip(result.keys, result.values)
            if isinstance(key, ast.Constant)
            and key.value == "external_connection_families"
        )
        self.assertIsInstance(expression, ast.Name)
        (binding,) = (
            alias
            for node in router.body
            if isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module == "utils.external_families"
            for alias in node.names
            if (alias.asname or alias.name) == expression.id
        )
        module = ast.parse((root / "utils/external_families.py").read_bytes())
        (declaration,) = (
            node
            for node in module.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == binding.name for t in node.targets
            )
        )
        from utils.external_families import FAMILIES

        self.assertEqual(ast.literal_eval(declaration.value), EXPECTED_FAMILIES)
        self.assertEqual(FAMILIES, EXPECTED_FAMILIES)

    def test_isolated_api(self):
        # Other discovery modules install lightweight FastAPI doubles.
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_external_connections_api"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    from fastapi import FastAPI
    from api.routers import external_connections as routes
    from utils.auth import create_access_token
    from utils.auth_config import AuthConfigManager, User
    from utils.external_enrollment import EnrollmentError
    from utils.external_connection_policy import policy_directory

    class Cases(unittest.TestCase):
        def test_capabilities_serialize_the_ordered_family_list(self):
            from api.routers.process import process_router
            from utils.external_families import ARR_ACTIVITY, FAMILIES

            self.app.include_router(process_router, prefix="/process")
            self.assertEqual(self.client.get("/process/capabilities").status_code, 401)
            response = self.client.get("/process/capabilities", headers=self.manager)
            self.assertEqual(response.status_code, 200)
            capabilities = response.json()
            self.assertEqual(capabilities["external_connection_families_protocol"], 1)
            families = capabilities["external_connection_families"]
            self.assertEqual(families, list(FAMILIES))
            self.assertEqual(families, list(EXPECTED_FAMILIES))
            self.assertEqual(ARR_ACTIVITY, ("radarr", "sonarr"))

        def test_encoded_credential_limit_is_a_field_error(self):
            self.provision()
            login = json.dumps(
                {"username": "é" * 2048, "password": "é" * 2048}, ensure_ascii=False
            )
            error = self.call(
                "POST",
                "/preview",
                json={**self.payload, "service_key": "qbittorrent", "api_key": login},
                status=422,
            )
            self.assertIn("too long", error.json()["detail"])
            self.inspect.assert_not_called()

        def test_extended_inventory_requires_negotiation(self):
            self.provision()
            self.payload["service_key"] = "plex"
            self.inspect.return_value = ("1.40.0", 2, b"state")
            row = self.call(
                "POST",
                "/confirm",
                json={**self.payload, "confirmation": self.preview()},
                status=201,
            ).json()
            self.assertEqual(self.call().json()["services"], [])
            headers = {**self.manager, "X-DUMB-Inventory": "2"}
            self.assertEqual(
                self.call(headers=headers).json()["services"],
                [{**row, "label": "Movies"}],
            )
            headers["If-Match"] = chr(34) + row["revision"] + chr(34)
            self.call(path="/" + row["id"] + "/mappings", headers=headers, status=403)
            self.policy.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "manage": ["local:manager"],
                        "inspect": [],
                        "activity": ["local:manager"],
                        "mappings": ["local:manager"],
                    }
                )
            )
            with patch.object(
                routes.CredentialStore, "use", side_effect=AssertionError
            ):
                self.call(
                    path="/" + row["id"] + "/mappings", headers=headers, status=409
                )
                self.call(
                    path="/" + row["id"] + "/activity", headers=headers, status=412
                )

        def test_declared_mapping_reviews_and_dependency_fence(self):
            self.provision()
            row = self.call(
                "POST",
                "/confirm",
                json={**self.payload, "confirmation": self.preview()},
                status=201,
            ).json()
            target = "/" + row["id"] + "/mappings"
            headers = {**self.manager, "If-Match": '"' + row["revision"] + '"'}
            self.call(path=target, headers=headers, status=403)
            self.policy.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "manage": ["local:manager"],
                        "inspect": ["local:reader"],
                        "mappings": ["local:manager", "local:reader"],
                    }
                )
            )
            self.assertFalse(self.call(headers=self.reader).json()["can_map"])
            self.assertTrue(self.call().json()["can_map"])
            self.call(path=target, status=428)
            self.call(
                path=target, headers={**headers, "If-Match": '"wrong"'}, status=412
            )
            self.assertEqual(
                self.call(path=target, headers=headers).json(), {"options": []}
            )
            source = {
                "provider": "local",
                "service_key": "sabnzbd",
                "key": "Primary",
                "path": "/completed",
            }
            dest = {
                "provider": "external_api",
                "service_key": row["service_key"],
                "key": row["id"],
                "revision": row["revision"],
                "path": "/container/arrival",
            }
            document = {
                "version": 1,
                "locations": [
                    {
                        "id": "incoming",
                        "label": "Incoming",
                        "kind": "downloads",
                        "controller_path": "/data/incoming",
                        "views": [source, dest],
                    }
                ],
            }
            file = self.root / "storage.json"
            file.write_text(json.dumps(document))
            file.chmod(0o644)
            self.call(path=target, headers=headers, status=503)
            file.chmod(0o600)
            query = dict(
                storage_id="incoming",
                producer_key="Primary",
                producer_family="sabnzbd",
                client_id=3,
            )
            self.assertEqual(
                self.call(path=target, headers=headers).json()["options"][0][
                    "producer_key"
                ],
                "Primary",
            )
            self.call(
                "POST",
                target + "/preview",
                headers=headers,
                json={**query, "url": "https://arr.example.org"},
                status=422,
            )
            self.call(
                "DELETE",
                "/" + row["id"],
                headers={**headers, "X-DUMB-Confirm": "disconnect"},
                status=409,
            )
            with patch(
                "utils.external_integrations._observe",
                return_value=(
                    {"remotePath": source["path"], "localPath": dest["path"]},
                    9,
                    b"observed",
                ),
            ):
                preview = self.call(
                    "POST", target + "/preview", headers=headers, json=query
                ).json()
                self.assertEqual(preview["action"], "already_present")
                self.assertEqual(preview["remote_path"], "/completed")
                self.assertEqual(preview["local_path"], "/container/arrival")
                body = {
                    **query,
                    "confirmation": preview["confirmation"],
                    "consent": False,
                }
                self.call(
                    "POST", target + "/apply", headers=headers, json=body, status=409
                )
                body["consent"] = True
                result = self.call(
                    "POST", target + "/apply", headers=headers, json=body
                ).json()
                self.assertEqual(result["mapping_id"], 9)
                self.assertFalse(result["storage_verified"])
                self.call(
                    "POST", target + "/apply", headers=headers, json=body, status=409
                )
                body["confirmation"] = self.call(
                    "POST", target + "/preview", headers=headers, json=query
                ).json()["confirmation"]
                file.unlink()
                self.call(
                    "POST", target + "/apply", headers=headers, json=body, status=409
                )
                dest["path"] = "/other"
                file.write_text(json.dumps(document))
                file.chmod(0o600)
                self.call(
                    "POST", target + "/apply", headers=headers, json=body, status=409
                )
            dest["revision"] = "c" * 32
            file.write_text(json.dumps(document))
            self.call(
                "DELETE",
                "/" + row["id"],
                headers={**headers, "X-DUMB-Confirm": "disconnect"},
                status=409,
            )
            file.write_text("not-json")
            self.call(
                "DELETE",
                "/" + row["id"],
                headers={**headers, "X-DUMB-Confirm": "disconnect"},
                status=503,
            )
            file.unlink()
            self.call(
                "DELETE",
                "/" + row["id"],
                headers={**headers, "X-DUMB-Confirm": "disconnect"},
                status=204,
            )
            self.call(path=target, headers=headers, status=412)

        def test_activity_requires_separate_access_exact_revision_and_no_remote_headers(
            self,
        ):
            self.provision()
            row = self.call(
                "POST",
                "/confirm",
                json={**self.payload, "confirmation": self.preview()},
                status=201,
            ).json()
            target = "/" + row["id"] + "/activity"
            headers = {
                **self.manager,
                "If-Match": '"' + row["revision"] + '"',
                "Cookie": "private-marker",
            }
            self.call(path=target, headers=headers, status=403)
            self.policy.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "manage": ["local:manager"],
                        "inspect": ["local:reader"],
                        "activity": ["local:manager", "local:reader"],
                    }
                )
            )
            self.assertFalse(self.call(headers=self.reader).json()["can_view_activity"])
            self.assertTrue(self.call().json()["can_view_activity"])
            self.call(path=target, headers=self.reader, status=403)
            self.call(path=target, status=428)
            self.call(
                path=target,
                headers={**headers, "If-Match": '"' + "f" * 32 + '"'},
                status=412,
            )
            with patch(
                "utils.external_activity._snapshot",
                return_value={"service_key": "radarr"},
            ) as observe:
                self.assertEqual(
                    self.call(path=target, headers=headers).json(),
                    {"service_key": "radarr"},
                )
                observe.assert_called_once()
                self.call(
                    "DELETE",
                    "/" + row["id"],
                    headers={**headers, "X-DUMB-Confirm": "disconnect"},
                    status=204,
                )
                self.call(path=target, headers=headers, status=412)
                observe.assert_called_once()

        def setUp(self):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.base = Path(tmp.name)
            self.root = self.base / "private"
            self.enterContext(
                patch.dict(
                    os.environ, {"DUMB_AUTH_CONFIG_PATH": str(self.base / "users.json")}
                )
            )
            self.enterContext(patch.object(routes.policy, "ROOT", self.root))
            self.mount = self.enterContext(
                patch.object(
                    routes.policy,
                    "require_local_path",
                    return_value={"path": str(self.root), "filesystem": "ext4"},
                )
            )
            self.auth = AuthConfigManager()
            self.auth.config.enabled = True
            self.auth.config.mode = "hybrid"
            self.auth.config.oidc = {"enabled": True, "allowed_groups": []}
            self.auth.config.users = [
                User(username=name, password="unused-fixture-hash")
                for name in ("manager", "reader", "other")
            ]
            self.auth.save_config()
            self.manager = self.headers("manager")
            self.reader = self.headers("reader")
            self.app = FastAPI()
            self.app.include_router(routes.external_connections_router, prefix=BASE)
            from api.routers.external_mappings import external_mappings_router

            self.app.include_router(external_mappings_router, prefix=BASE)
            self.client = AsgiClient(self.app)
            self.payload = dict(
                service_key="radarr",
                label="Movies",
                url="https://arr.example.org",
                api_key="private-marker",
            )
            self.inspect = self.enterContext(
                patch(
                    "utils.external_enrollment._inspect",
                    return_value=("6.0", 2, b"state"),
                )
            )
            self.addCleanup(routes._window.cache_clear)

        @staticmethod
        def headers(name, provider="local"):
            return {
                "Authorization": "Bearer "
                + create_access_token(name, provider=provider)
            }

        def provision(self):
            self.root.mkdir(mode=0o700)
            for folder in ("registry", "credentials"):
                (self.root / folder).mkdir(mode=0o700)
            self.policy = self.root / "access.json"
            self.policy.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "inspect": ["local:reader"],
                        "manage": ["local:manager"],
                    }
                )
            )
            self.policy.chmod(0o600)

        def call(self, method="GET", path="", *, headers=None, status=200, **kwargs):
            response = self.client.request(
                method,
                BASE + path,
                headers=self.manager if headers is None else headers,
                **kwargs,
            )
            self.assertEqual(status, response.status_code, response.text)
            self.assertIn("no-store", response.headers["cache-control"])
            for marker in ("private-marker", "arr.example.org"):
                self.assertNotIn(marker, response.text + str(response.headers))
            return response

        def preview(self):
            return self.call("POST", "/preview", json=self.payload).json()[
                "confirmation"
            ]

        def test_principal_and_permission_before_private_or_network_access(self):
            with patch.object(
                routes.policy, "policy_directory", side_effect=AssertionError
            ):
                self.call(headers={}, status=401)
                self.call(headers={"Authorization": "Bearer invalid"}, status=401)
                self.auth.config.enabled = False
                self.auth.save_config()
                self.call(status=403)
                self.auth.config.enabled = True
                self.auth.save_config()
            self.call(status=503)
            self.assertFalse(self.root.exists())
            self.provision()
            with patch.object(routes, "ExternalRegistry", side_effect=AssertionError):
                self.call(headers=self.headers("manager", "oidc"), status=403)
                self.call(headers=self.headers("other"), status=403)
                self.call(
                    "POST",
                    "/preview",
                    json=self.payload,
                    headers=self.reader,
                    status=403,
                )
                self.call("DELETE", "/missing", headers=self.reader, status=403)
                self.call(
                    "POST",
                    "/confirm",
                    json={**self.payload, "confirmation": "unknown"},
                    headers=self.reader,
                    status=403,
                )
            self.assertFalse(self.call(headers=self.reader).json()["can_manage"])
            self.assertFalse(self.inspect.called)
            self.assertFalse(any((self.root / "registry").iterdir()))

        def test_confirm_disconnect_and_replay(self):
            self.provision()
            self.assertEqual(
                self.call().json(),
                {
                    "services": [],
                    "can_manage": True,
                    "can_view_activity": False,
                    "can_map": False,
                },
            )
            ticket = self.preview()
            pending = self.preview()
            self.assertFalse(any((self.root / "credentials").iterdir()))
            body = {**self.payload, "confirmation": ticket}
            self.call("POST", "/confirm", json={**body, "label": "Changed"}, status=502)
            row = self.call("POST", "/confirm", json=body, status=201).json()
            self.assertEqual(set(row), {"id", "revision", "service_key"})
            self.assertEqual(
                self.call(headers=self.reader).json()["services"],
                [{**row, "label": "Movies"}],
            )
            self.call(
                "POST",
                "/confirm",
                json={**body, "confirmation": self.preview()},
                status=409,
            )
            target = "/" + row["id"]
            headers = {**self.manager, "If-Match": '"' + row["revision"] + '"'}
            self.call("DELETE", target, status=428)
            self.call("DELETE", target, headers=headers, status=409)
            headers["X-DUMB-Confirm"] = "disconnect"
            with patch.object(routes, "cancel_refresh", return_value=False) as cancel:
                for stale in ["*", 'W/"old"', '"' + ("a" * 32) + '"']:
                    self.call(
                        "DELETE",
                        target,
                        headers={**headers, "If-Match": stale},
                        status=412,
                    )
                cancel.assert_not_called()
                self.call("DELETE", target, headers=headers, status=409)
                cancel.assert_called_once_with(row["id"], row["revision"])
            self.assertEqual(self.call().json()["services"][0]["id"], row["id"])
            self.inspect.reset_mock()
            self.assertEqual(
                self.call("DELETE", target, headers=headers, status=204).text, ""
            )
            self.call("DELETE", target, headers=headers, status=404)
            self.assertFalse(self.call().json()["services"])
            self.call(
                "POST", "/confirm", json={**body, "confirmation": pending}, status=502
            )
            self.inspect.assert_not_called()
            self.assertNotIn(
                "private-marker", next(self.root.rglob("credential.json")).read_text()
            )

        def _retry_after_interrupted_disconnect(self, *, legacy):
            from utils.external_credentials import ExternalAccess

            self.provision()
            access = ExternalAccess(True, True, manage=True)
            registry = routes.ExternalRegistry(self.root / "registry")
            credentials = routes.CredentialStore(self.root / "credentials")

            def register(name):
                return registry.register(
                    "radarr",
                    name,
                    "https://arr.example.org/" + name,
                    on_register=lambda row: credentials.create(
                        access, row.id, row.revision, "private-marker-" + name
                    ),
                )

            row = register("original")
            if not legacy:
                other = register("other")
            target = "/" + row.id
            headers = {
                **self.manager,
                "X-DUMB-Confirm": "disconnect",
                "If-Match": '"' + row.revision + '"',
            }
            replace = os.replace

            def interrupt(source, destination, **kwargs):
                if destination == "external-instances.json":
                    raise OSError("private-marker")
                return replace(source, destination, **kwargs)

            with patch("os.replace", side_effect=interrupt):
                self.call("DELETE", target, headers=headers, status=503)
            if legacy:
                register("new")
            else:
                registry.rename(
                    other.id,
                    other.revision,
                    "Changed",
                    on_change=lambda updated: credentials.stage_edit(
                        access, other.id, other.revision, updated.revision
                    ),
                )
            before = registry.list()
            stale = self.call(
                "DELETE",
                target,
                headers={**headers, "If-Match": '"' + "0" * 32 + '"'},
                status=412,
            )
            self.assertEqual(
                stale.json(), {"detail": "Connection changed. Refresh and review."}
            )
            conflict = self.call("DELETE", target, headers=headers, status=409)
            self.assertEqual(registry.list(), before)
            self.assertFalse(credentials.is_current(access, row.id, row.revision))
            self.inspect.assert_not_called()
            return conflict.json()

        def test_disconnect_with_changed_survivor_has_actionable_conflict(self):
            self.assertEqual(
                self._retry_after_interrupted_disconnect(legacy=False),
                {
                    "detail": "Other connections were added or changed. Restore their previously checked names and addresses or disconnect the new or changed connections, then retry."
                },
            )

        def test_disconnect_with_legacy_tombstone_has_actionable_conflict(self):
            self.assertEqual(
                self._retry_after_interrupted_disconnect(legacy=True),
                {
                    "detail": "No checks were saved for the other connections. Verify their credential storage. Review dependencies before disconnecting any remaining active connections, then retry."
                },
            )

        def test_volatile_and_nested_mounts_are_refused(self):
            self.provision()
            for filesystem in ("overlay", "tmpfs", "ramfs"):
                self.mount.return_value = {
                    "path": str(self.root),
                    "filesystem": filesystem,
                }
                self.call(status=503)
            self.mount.return_value = {"path": str(self.root), "filesystem": "ext4"}
            for child in ("registry", "credentials/a", "access.json"):
                with patch.object(
                    routes.policy,
                    "mount_records",
                    return_value=[{"path": str(self.root / child)}],
                ):
                    self.call(status=503)
            self.inspect.assert_not_called()

        def test_uncertain_commit_is_not_an_ordinary_connection_failure(self):
            self.provision()
            ticket = self.preview()
            with patch.object(
                routes.CredentialStore,
                "create",
                side_effect=routes.CredentialCommitUncertain("private-marker"),
            ):
                response = self.call(
                    "POST",
                    "/confirm",
                    json={**self.payload, "confirmation": ticket},
                    status=503,
                )
            self.assertIn("Reconcile", response.json()["detail"])
            self.assertEqual(self.call().json()["services"], [])

        def test_policy_is_reread_and_bound_to_preview(self):
            self.provision()
            ticket = self.preview()
            self.policy.write_text('{"version":1,"inspect":[],"manage":[]}')
            self.call(status=403)
            self.policy.write_text(
                '{"version":1,"inspect":[],"manage":["local:manager"]}'
            )
            self.call(
                "POST",
                "/confirm",
                json={**self.payload, "confirmation": ticket},
                status=502,
            )
            self.policy.chmod(0o644)
            self.call(status=503)
            self.policy.chmod(0o600)
            for bad in (
                "not-json",
                '{"version":1,"manage":[],"inspect":[],"inspect":["local:manager"]}',
                '{"version":1,"manage":["local:*"],"inspect":[]}',
            ):
                self.policy.write_text(bad)
                self.call(status=503)

        def test_preview_rejects_secrets_or_addresses_in_the_public_label(self):
            self.provision()
            for label in (
                "private-marker",
                "Movies api_key=unrelated-marker",
                "X-Api-Key: unrelated-marker",
                "API Key: unrelated-marker",
                "Bearer unrelated-marker",
                "RADARR_API_KEY=unrelated-marker",
                "DUMB_GITHUB_TOKEN=unrelated-marker",
                "POSTGRES_PASSWORD=unrelated-marker",
                "api_key%EF%BC%9Dunrelated-marker",
                "ACCESS%5ftoken%3dunrelated-marker",
                "ｔｏｋｅｎ＝unrelated-marker",
                'Movies "password": "unrelated-marker"',
                "ARR.EXAMPLE.ORG",
                "https://media.example.org",
            ):
                self.call(
                    "POST",
                    "/preview",
                    json={**self.payload, "label": label},
                    status=422,
                )
            self.inspect.assert_not_called()

        def test_legacy_label_is_hidden_but_row_stays_manageable(self):
            self.provision()
            registry = routes.ExternalRegistry(self.root / "registry")
            old = registry.register(
                "radarr", "RADARR_API_KEY=unrelated-marker", "https://old.example.org"
            )
            normal = registry.register(
                "sonarr", "Key West: Movies", "https://safe.example.org"
            )
            for actor in (self.manager, self.reader):
                result = self.call(headers=actor)
                self.assertNotIn("unrelated-marker", result.text)
                rows = {r["id"]: r for r in result.json()["services"]}
                self.assertEqual(rows[normal.id]["label"], normal.label)
                self.assertEqual(rows[old.id]["revision"], old.revision)
                self.assertEqual(
                    rows[old.id]["label"], f"External service {old.id[:8]}"
                )
            self.assertIn(old, registry.list())
            self.inspect.assert_not_called()

        def test_reject_secrets_in_login_labels_and_proxy_paths_before_network(self):
            self.provision()
            self.call(
                "POST",
                "/preview",
                json={
                    **self.payload,
                    "url": "https://arr.example.org/Private%2Dmarker",
                },
                status=422,
            )
            login = json.dumps(
                {"username": "test-downloader", "password": "example-passphrase"}
            )
            for field, value in (
                ("label", "Test-Downloader"),
                ("url", "https://download.example.org/test%2Ddownloader"),
            ):
                self.call(
                    "POST",
                    "/preview",
                    json={
                        **self.payload,
                        "service_key": "qbittorrent",
                        "api_key": login,
                        field: value,
                    },
                    status=422,
                )
            self.inspect.assert_not_called()

        def test_request_and_storage_errors_are_bounded(self):
            self.provision()
            self.call(
                "POST", "/preview", json={**self.payload, "manage": True}, status=422
            )
            self.call(
                "POST",
                "/preview",
                json={**self.payload, "api_key": "private-marker" * 3000},
                status=413,
            )
            self.call(
                "POST",
                "/preview",
                content="private-marker",
                headers={**self.manager, "Content-Type": "application/json"},
                status=422,
            )
            self.call("POST", "/preview", content="private-marker", status=415)
            self.inspect.side_effect = EnrollmentError("private-marker")
            self.call("POST", "/preview", json=self.payload, status=502)
            self.inspect.side_effect = None
            with policy_directory() as directory:
                routes.fcntl.flock(directory, routes.fcntl.LOCK_EX)
                self.call("POST", "/preview", json=self.payload, status=409)
            self.policy.rename(self.base / "moved")
            self.policy.symlink_to(self.base / "moved")
            self.call(status=503)

    result = unittest.TextTestRunner().run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
    )
    sys.exit(not result.wasSuccessful())
