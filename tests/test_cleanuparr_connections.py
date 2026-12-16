"""Native API contracts, ownership boundaries and reversible helper transition."""

from __future__ import annotations

import copy
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from utils.arrangement_http import ApiError, ApiResponse
from utils import cleanuparr_settings as settings
from utils import cleanuparr_transition as transition


class NativeApi:
    """Small native HTTP contract, not an implementation-mirroring serializer."""

    def __init__(self):
        self.calls = []
        self.account = False
        self.complete = False
        self.rows = {
            app: []
            for app in ("sonarr", "radarr", "lidarr", "readarr", "whisparr", "chaptarr")
        }
        self.clients = []
        self.policy = {
            "general": {"dryRun": False, "httpTimeout": 100, "log": {}, "auth": {}},
            "queue_cleaner": {"enabled": False},
            "download_cleaner": {"enabled": False},
            "malware_blocker": {"enabled": False},
            "seeker": {
                "searchEnabled": False,
                "proactiveSearchEnabled": False,
                "searchInterval": 3,
                "instances": [],
            },
        }
        self.activation_error = False
        self.on_activation = None

    def factory(self, _url, **kwargs):
        api = self

        class Client:
            headers = dict(kwargs.get("headers") or {})

            def request(self, method, path, json=None, **_kwargs):
                api.calls.append((method, path, copy.deepcopy(json)))
                status, document = api.request(method, path, json)
                return ApiResponse(
                    status,
                    (
                        b""
                        if document is None
                        else __import__("json").dumps(document).encode()
                    ),
                )

        return Client()

    def request(self, method, path, body):
        if path == "/health/ready":
            return 200, {"status": "Healthy"}
        if path == "/api/auth/status":
            return 200, {"setupCompleted": self.complete}
        if path == "/api/auth/setup/account":
            if self.account:
                return 409, {}
            self.account = True
            return 201, {"userId": str(uuid.uuid4())}
        if path == "/api/auth/setup/complete":
            self.complete = True
            return 200, {"message": "Setup complete"}
        if path == "/api/auth/login":
            return 200, {
                "requiresTwoFactor": False,
                "tokens": {"accessToken": "fixture-access"},
            }
        if path == "/api/account/api-key":
            return 200, {"apiKey": "fixture-native-key"}
        if path.endswith("/test"):
            return 200, {"message": "Connection successful"}
        name = path.removeprefix("/api/configuration/")
        if name in self.policy:
            if method == "PUT":
                self.policy[name] = copy.deepcopy(body)
                if name == "seeker" and body.get("proactiveSearchEnabled"):
                    if self.on_activation:
                        self.on_activation()
                    if self.activation_error:
                        raise ApiError("The application API request timed out.")
                return 200, {"message": "Updated"}
            if name == "seeker":
                result = copy.deepcopy(self.policy[name])
                known = {row["arrInstanceId"] for row in result["instances"]}
                result["instances"] += [
                    {"arrInstanceId": row["id"], "enabled": False}
                    for rows in self.rows.values()
                    for row in rows
                    if row["id"] not in known
                ]
                return 200, result
            return 200, copy.deepcopy(self.policy[name])
        parts = name.split("/")
        family = parts[0]
        rows = self.clients if family == "download_client" else self.rows[family]
        if len(parts) == 1 and method == "GET":
            return 200, {
                (
                    "clients" if family == "download_client" else "instances"
                ): copy.deepcopy(rows)
            }
        if method == "POST":
            row = {**copy.deepcopy(body), "id": str(uuid.uuid4())}
            rows.append(row)
            return 201, copy.deepcopy(row)
        if method == "PUT":
            identity = parts[-1]
            row = next(item for item in rows if item["id"] == identity)
            row.update(copy.deepcopy(body))
            return 200, copy.deepcopy(row)
        raise AssertionError((method, path))


class ProcessFixture:
    def __init__(self):
        self.running = True
        self.group_survives = False
        self.process_names = {
            "NeutArr Fixture": SimpleNamespace(
                pid=424242, poll=lambda: None if self.running else 0
            )
        }
        self.calls = []

    def stop_process(self, name):
        self.calls.append(("stop", name))
        self.running = False
        return None

    def _process_group_alive(self, _group):
        return self.running or self.group_survives

    def start_process(self, name):
        self.calls.append(("start", name))
        self.running = True
        return True, None


class CleanuparrFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.addCleanup(patch.stopall)
        patch.object(settings, "_DIRECTORY", str(self.root / "private")).start()
        self.api = NativeApi()
        self.target = {
            "enabled": True,
            "process_name": "Cleanuparr Fixture",
            "port": 11011,
            "config_dir": str(self.root / "target"),
            "arr_instances": ["sonarr.fixture"],
            "downloader_instances": [],
        }
        self.xml = self.root / "sonarr.xml"
        self.xml.write_text(
            "<Config><ApiKey>fixture-arr-key</ApiKey><UrlBase>/sonarr-fixture</UrlBase></Config>"
        )
        self.config = {
            "cleanuparr": {"instances": {"fixture": self.target}},
            "sonarr": {
                "instances": {
                    "fixture": {
                        "enabled": True,
                        "use_cleanuparr": True,
                        "port": 8989,
                        "config_file": str(self.xml),
                    }
                }
            },
        }

    def bootstrap(self):
        return settings.authenticated_client(
            "fixture", self.target, bootstrap=True, client_factory=self.api.factory
        )


class CleanuparrConnectionsTests(CleanuparrFixture):
    def test_opted_in_default_chaptarr_singleton_joins_the_only_enabled_helper(self):
        defaults = json.loads(
            (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
        )
        config = {
            "chaptarr": copy.deepcopy(defaults["chaptarr"]),
            "cleanuparr": copy.deepcopy(defaults["cleanuparr"]),
        }
        config["chaptarr"].update(
            enabled=True, use_cleanuparr=True, config_file=str(self.xml)
        )
        helper = config["cleanuparr"]["instances"]["Default"]
        helper.update(
            enabled=True,
            core_service="decypharr",
            arr_instance_name="decypharr",
            arr_instances=None,
        )
        selected = settings.selected_arr_connections(config, helper)
        self.assertEqual([item[:2] for item in selected], [("chaptarr", "chaptarr")])
        helper["arr_instances"] = []
        self.assertEqual(settings.selected_arr_connections(config, helper), [])
        helper["arr_instances"] = ["chaptarr"]
        self.assertEqual(
            settings.selected_arr_connections(config, helper)[0][0], "chaptarr"
        )
        helper["arr_instances"] = None
        config["chaptarr"]["core_service"] = "infinidysk"
        self.assertEqual(settings.selected_arr_connections(config, helper), [])
        config["chaptarr"]["core_service"] = "decypharr"
        self.assertEqual(
            settings.selected_arr_connections(config, helper)[0][0], "chaptarr"
        )

    def test_unscoped_chaptarr_multiple_helpers_defers_visibly_until_assigned(self):
        config = copy.deepcopy(self.config)
        config["chaptarr"] = {
            "enabled": True,
            "use_cleanuparr": True,
            "port": 8789,
            "config_file": str(self.xml),
        }
        first = config["cleanuparr"]["instances"]["fixture"]
        first["arr_instances"] = None
        config["cleanuparr"]["instances"]["second"] = {
            **copy.deepcopy(first),
            "port": 11012,
        }
        with self.assertRaises(settings.CleanuparrAssignmentError):
            settings.selected_arr_connections(config, first)
        outcomes = []
        ok, _error = settings.patch_cleanuparr_config(
            outcomes, configuration=config, client_factory=self.api.factory
        )
        self.assertFalse(ok)
        self.assertTrue(
            any(
                row.execution == "waiting_input"
                and "explicit arr_instances" in row.detail
                for row in outcomes
            )
        )
        first["arr_instances"] = ["chaptarr"]
        self.assertEqual(
            settings.selected_arr_connections(config, first)[0][0], "chaptarr"
        )

    def test_masked_native_credentials_use_protected_ownership_without_rewrites(self):
        self.assertTrue(
            settings.patch_cleanuparr_config(
                configuration=self.config, client_factory=self.api.factory
            )[0]
        )
        self.api.rows["sonarr"][0]["apiKey"] = settings.NATIVE_SECRET_PLACEHOLDER
        self.api.calls.clear()
        self.assertTrue(
            settings.patch_cleanuparr_config(
                configuration=self.config, client_factory=self.api.factory
            )[0]
        )
        self.assertFalse(
            any(
                method == "PUT" and "/sonarr/instances/" in path
                for method, path, _body in self.api.calls
            )
        )
        tests = [
            body
            for method, path, body in self.api.calls
            if method == "POST" and path.endswith("/instances/test")
        ]
        self.assertEqual(tests[0]["apiKey"], settings.NATIVE_SECRET_PLACEHOLDER)

    def test_native_login_reveal_is_scoped_and_never_includes_api_key(self):
        self.bootstrap()
        result = settings.managed_native_credentials(self.config, "fixture")
        self.assertEqual(set(result), {"instance", "username", "password"})
        self.assertEqual(result["username"], "dumb-admin")
        other = copy.deepcopy(self.target)
        other["port"] += 1
        with self.assertRaises(settings.CleanuparrSetupError):
            settings.managed_native_credentials(
                {"cleanuparr": {"instances": {"fixture": other}}}, "fixture"
            )
        with self.assertRaises(settings.CleanuparrSetupError):
            settings.managed_native_credentials(self.config, "other")

    def test_native_login_can_be_rediscovered_after_reload_without_consuming_or_resetting_it(
        self,
    ):
        _client, path, _state = self.bootstrap()
        before = path.read_bytes()
        first = settings.managed_native_credentials(self.config, "fixture")
        reloaded = json.loads(json.dumps(self.config))
        target = reloaded["cleanuparr"]["instances"]["fixture"]
        target.update(auto_setup=True, bind_address="0.0.0.0")
        target["env"] = {"BIND_ADDRESS": "0.0.0.0"}
        calls = len(self.api.calls)
        for _attempt in range(2):
            repeated = settings.managed_native_credentials(reloaded, "fixture")
            self.assertEqual(set(repeated), {"instance", "username", "password"})
            self.assertTrue(repeated == first)
        self.assertTrue(path.read_bytes() == before)
        self.assertEqual(len(self.api.calls), calls)

    def test_native_login_endpoint_requires_auth_and_disables_caching(self):
        if os.environ.get("DUMB_CLEANUPARR_API_TEST_CHILD") != "1":
            # Other discovery modules deliberately install FastAPI doubles in
            # sys.modules. Exercise this actual ASGI contract in a fresh child
            # without removing or mutating their global test boundaries.
            child = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "unittest",
                    "tests.test_cleanuparr_connections.CleanuparrConnectionsTests.test_native_login_endpoint_requires_auth_and_disables_caching",
                ],
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "DUMB_CLEANUPARR_API_TEST_CHILD": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            return
        from fastapi import FastAPI, HTTPException
        from api.routers import cleanuparr as router

        self.bootstrap()
        patch.object(
            router, "CONFIG_MANAGER", SimpleNamespace(config=self.config)
        ).start()
        app = FastAPI()
        app.include_router(router.cleanuparr_router, prefix="/process")

        def require_login():
            raise HTTPException(401, "Authentication required")

        app.dependency_overrides[router.get_optional_current_user] = require_login

        async def request():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)

            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/process/cleanuparr-native-credentials",
                    "query_string": b"instance=fixture",
                    "root_path": "",
                    "headers": [],
                    "server": ("testserver", 80),
                    "client": ("127.0.0.1", 1234),
                },
                receive,
                send,
            )
            start = next(
                item for item in messages if item["type"] == "http.response.start"
            )
            body = b"".join(
                item.get("body", b"")
                for item in messages
                if item["type"] == "http.response.body"
            )
            return start["status"], dict(start["headers"]), json.loads(body)

        self.assertEqual(asyncio.run(request())[0], 401)
        app.dependency_overrides[router.get_optional_current_user] = (
            lambda: "fixture-admin"
        )
        status, headers, body = asyncio.run(request())
        self.assertEqual(status, 200)
        self.assertEqual(headers[b"cache-control"], b"no-store, private")
        self.assertEqual(headers[b"pragma"], b"no-cache")
        self.assertEqual(set(body), {"instance", "username", "password"})
        self.assertNotIn("fixture-native-key", json.dumps(body))

    def test_fresh_bootstrap_pauses_all_jobs_and_retains_credentials(self):
        client, path, state = self.bootstrap()
        self.assertEqual(client.headers["X-Api-Key"], "fixture-native-key")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.api.policy["general"]["dryRun"])
        self.assertTrue(state["initialized"])
        before = path.read_bytes()
        self.bootstrap()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(
            sum(path == "/api/auth/setup/account" for _, path, _ in self.api.calls), 1
        )
        self.assertFalse(self.api.policy["seeker"]["searchEnabled"])

    def test_existing_account_is_never_reset_or_completed(self):
        self.api.account = True
        self.api.complete = True
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "existing Cleanuparr account"
        ):
            self.bootstrap()
        self.assertEqual([method for method, _, _ in self.api.calls], ["GET"])

    def test_interrupted_safe_policy_initialization_is_retried_before_links(self):
        _, path, state = self.bootstrap()
        state["initialized"] = False
        settings.write_ownership(path, state)
        self.api.policy["queue_cleaner"]["enabled"] = True
        self.bootstrap()
        self.assertFalse(self.api.policy["queue_cleaner"]["enabled"])

    def test_owned_disabled_link_survives_key_rotation_and_explicit_retirement(self):
        ok, error = settings.patch_cleanuparr_config(
            configuration=self.config, client_factory=self.api.factory
        )
        self.assertTrue(ok, error)
        row = self.api.rows["sonarr"][0]
        row["enabled"] = False
        self.xml.write_text(
            "<Config><ApiKey>rotated-fixture-key</ApiKey><UrlBase>/sonarr-fixture</UrlBase></Config>"
        )
        ok, error = settings.patch_cleanuparr_config(
            configuration=self.config, client_factory=self.api.factory
        )
        self.assertTrue(ok, error)
        self.assertEqual(row["apiKey"], "rotated-fixture-key")
        self.assertFalse(row["enabled"])
        self.assertFalse(self.api.clients)
        self.target["arr_instances"] = []
        ok, error = settings.patch_cleanuparr_config(
            configuration=self.config, client_factory=self.api.factory
        )
        self.assertTrue(ok, error)
        self.assertEqual(len(self.api.rows["sonarr"]), 1)

    def test_native_user_edit_and_custom_connection_are_preserved(self):
        self.assertTrue(
            settings.patch_cleanuparr_config(
                configuration=self.config, client_factory=self.api.factory
            )[0]
        )
        self.api.rows["sonarr"][0]["name"] = "Operator name"
        custom = {
            "id": "operator",
            "name": "Unrelated",
            "url": "http://127.0.0.1:9999",
            "enabled": True,
        }
        self.api.rows["sonarr"].append(copy.deepcopy(custom))
        before = copy.deepcopy(self.api.rows)
        ok, _ = settings.patch_cleanuparr_config(
            configuration=self.config, client_factory=self.api.factory
        )
        self.assertFalse(ok)
        self.assertEqual(self.api.rows, before)


class CleanuparrTransitionTests(CleanuparrFixture):
    def setUp(self):
        super().setUp()
        patch.object(transition, "_source_listener_closed", return_value=True).start()
        patch.object(
            transition, "_source_group_id", side_effect=lambda process: process.pid
        ).start()
        self.source_root = self.root / "source"
        self.source_root.mkdir()
        self.source_file = self.source_root / "sonarr.json"
        self.source_file.write_text(
            json.dumps(
                {
                    "instances": [
                        {
                            "name": "Fixture",
                            "api_url": "http://127.0.0.1:8989/sonarr-fixture",
                            "api_key": "fixture-arr-key",
                            "enabled": True,
                        }
                    ],
                    "hunt_missing_items": 1,
                    "hunt_upgrade_items": 1,
                    "sleep_duration": 900,
                    "hourly_cap": 20,
                }
            )
        )
        (self.source_root / "general.json").write_text(
            json.dumps({"stateful_management_hours": 168})
        )
        self.config["neutarr"] = {
            "instances": {
                "fixture": {
                    "enabled": True,
                    "process_name": "NeutArr Fixture",
                    "config_dir": str(self.root / "source-service"),
                    "env": {"NEUTARR_CONFIG_DIR": str(self.source_root)},
                }
            }
        }
        self.target["arr_instances"] = None
        self.handler = ProcessFixture()
        self.saves = []
        self.disk = self.root / "controller.json"
        self.disk.write_text(json.dumps(self.config))

        def atomic(data):
            self.saves.append(copy.deepcopy(data))
            self.disk.write_text(json.dumps(data))

        self.manager = SimpleNamespace(
            config=self.config, file_path=str(self.disk), _atomic_write=atomic
        )
        self.transitions = str(self.root / "transitions")
        patch.object(transition, "_DIRECTORY", self.transitions).start()

    def prepare(self):
        plan = transition.preview_transition(self.config, "fixture", "fixture")
        return transition.prepare_transition(
            self.manager,
            self.handler,
            "fixture",
            "fixture",
            plan["source_fingerprint"],
            directory=self.transitions,
            client_factory=self.api.factory,
        )

    def test_preview_is_read_only_and_credential_free(self):
        before = {path.name: path.read_bytes() for path in self.source_root.iterdir()}
        plan = transition.preview_transition(self.config, "fixture", "fixture")
        self.assertEqual(plan["status"], "preview")
        self.assertEqual(plan["target_process_name"], "Cleanuparr Fixture")
        self.assertNotIn("fixture-arr-key", json.dumps(plan))
        self.assertNotIn("api_url", json.dumps(plan))
        self.assertFalse(self.api.calls)
        self.assertFalse(Path(self.transitions).exists())
        self.assertEqual(
            {path.name: path.read_bytes() for path in self.source_root.iterdir()},
            before,
        )

    def test_changed_source_is_refused_before_target_mutation(self):
        plan = transition.preview_transition(self.config, "fixture", "fixture")
        self.source_file.write_text(self.source_file.read_text() + " ")
        with self.assertRaisesRegex(
            transition.TransitionConflict, "changed since preview"
        ):
            transition.prepare_transition(
                self.manager,
                self.handler,
                "fixture",
                "fixture",
                plan["source_fingerprint"],
                directory=self.transitions,
                client_factory=self.api.factory,
            )
        self.assertFalse(self.api.calls)
        self.assertTrue(self.handler.running)

    def test_prepare_cutover_and_rollback_preserve_native_source_and_order(self):
        before = self.source_file.read_bytes()
        prepared = self.prepare()
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(prepared["target_process_name"], "Cleanuparr Fixture")
        self.assertTrue(self.handler.running)
        self.assertFalse(self.saves)
        self.api.on_activation = lambda: self.assertFalse(self.handler.running)
        result = transition.cutover_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.transitions,
            client_factory=self.api.factory,
        )
        self.assertEqual(result["status"], "cutover_complete")
        self.assertFalse(self.config["neutarr"]["instances"]["fixture"]["enabled"])
        self.assertFalse(self.api.policy["general"]["dryRun"])
        self.assertTrue(self.api.policy["seeker"]["proactiveSearchEnabled"])
        self.assertFalse(self.api.policy["queue_cleaner"]["enabled"])
        self.assertEqual(self.source_file.read_bytes(), before)
        result = transition.rollback_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            directory=self.transitions,
            client_factory=self.api.factory,
        )
        self.assertEqual(result["status"], "rolled_back")
        self.assertTrue(self.handler.running)
        self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])
        self.assertEqual(self.source_file.read_bytes(), before)

    def test_target_drift_refuses_cutover_without_stopping_source(self):
        prepared = self.prepare()
        self.api.rows["sonarr"][0]["url"] = "http://127.0.0.1:9999"
        with self.assertRaisesRegex(
            transition.TransitionConflict, "connection changed"
        ):
            transition.cutover_transition(
                self.manager,
                self.handler,
                prepared["prepared_id"],
                prepared["source_fingerprint"],
                True,
                directory=self.transitions,
                client_factory=self.api.factory,
            )
        self.assertTrue(self.handler.running)

    def test_prepared_root_urls_serialized_by_native_uri_switch_without_reprepare(self):
        self.xml.write_text(
            "<Config><ApiKey>fixture-arr-key</ApiKey><UrlBase></UrlBase></Config>"
        )
        document = json.loads(self.source_file.read_text())
        document["instances"][0]["api_url"] = "http://127.0.0.1:8989"
        self.source_file.write_text(json.dumps(document))
        radarr_xml = self.root / "radarr.xml"
        radarr_xml.write_text(
            "<Config><ApiKey>fixture-radarr-key</ApiKey><UrlBase></UrlBase></Config>"
        )
        self.config["radarr"] = {
            "instances": {
                "fixture": {
                    "enabled": True,
                    "port": 7878,
                    "config_file": str(radarr_xml),
                }
            }
        }
        (self.source_root / "radarr.json").write_text(
            json.dumps(
                {
                    "instances": [
                        {
                            "name": "Fixture Radarr",
                            "api_url": "http://127.0.0.1:7878",
                            "api_key": "fixture-radarr-key",
                            "enabled": True,
                        }
                    ],
                    "hunt_missing_items": 1,
                }
            )
        )
        self.disk.write_text(json.dumps(self.config))
        request = self.api.request

        def native_uri_response(method, path, body):
            code, result = request(method, path, body)
            if "/sonarr" in path or "/radarr" in path:
                rows = result.get("instances", []) if isinstance(result, dict) else []
                if isinstance(result, dict) and "url" in result:
                    rows = [result]
                for row in rows:
                    if row["url"] in {"http://127.0.0.1:8989", "http://127.0.0.1:7878"}:
                        row["url"] += "/"
                    if method == "GET":
                        row["apiKey"] = settings.NATIVE_SECRET_PLACEHOLDER
            return code, result

        with patch.object(self.api, "request", side_effect=native_uri_response):
            prepared = self.prepare()
            path = transition._path(prepared["prepared_id"], directory=self.transitions)
            record = transition.read_ownership(path)
            before_connections = copy.deepcopy(record["native_connections"])
            owned_path = settings._state_path("fixture")
            owned_before = settings.read_ownership(owned_path)["connections"]
            self.assertEqual(len(before_connections), 2)
            self.assertTrue(
                all(
                    not item["body"]["url"].endswith("/") for item in before_connections
                )
            )
            self.api.calls.clear()
            result = transition.cutover_transition(
                self.manager,
                self.handler,
                prepared["prepared_id"],
                prepared["source_fingerprint"],
                True,
                directory=self.transitions,
                client_factory=self.api.factory,
            )
        self.assertEqual(result["status"], "cutover_complete")
        self.assertFalse(self.handler.running)
        self.assertEqual(
            transition.read_ownership(path)["native_connections"], before_connections
        )
        self.assertEqual(
            settings.read_ownership(owned_path)["connections"], owned_before
        )
        self.assertFalse(
            any(
                method == "PUT" and "/instances/" in endpoint
                for method, endpoint, _body in self.api.calls
            )
        )

    def test_root_serialization_never_masks_real_connection_drift_before_source_stop(
        self,
    ):
        self.xml.write_text(
            "<Config><ApiKey>fixture-arr-key</ApiKey><UrlBase></UrlBase></Config>"
        )
        document = json.loads(self.source_file.read_text())
        document["instances"][0]["api_url"] = "http://127.0.0.1:8989"
        self.source_file.write_text(json.dumps(document))
        prepared = self.prepare()
        row = self.api.rows["sonarr"][0]
        baseline = {
            **copy.deepcopy(row),
            "url": row["url"] + "/",
            "apiKey": settings.NATIVE_SECRET_PLACEHOLDER,
        }
        for field, value in (
            ("url", "https://127.0.0.1:8989/"),
            ("url", "http://localhost:8989/"),
            ("url", "http://127.0.0.1:9999/"),
            ("url", "http://127.0.0.1:8989/sonarr/"),
            ("url", "http://127.0.0.1:8989/?query=changed"),
            ("url", "http://127.0.0.1:8989/#changed"),
            ("url", "http://127.0.0.1:8989//"),
            ("name", "Operator changed"),
            ("version", 4),
            ("externalUrl", "https://example.invalid/"),
            ("apiKey", "changed-fixture-key"),
            ("enabled", False),
        ):
            with self.subTest(field=field, value=value):
                row.clear()
                row.update({**baseline, field: value})
                with self.assertRaisesRegex(
                    transition.TransitionConflict, "connection changed"
                ):
                    transition.cutover_transition(
                        self.manager,
                        self.handler,
                        prepared["prepared_id"],
                        prepared["source_fingerprint"],
                        True,
                        directory=self.transitions,
                        client_factory=self.api.factory,
                    )
                self.assertTrue(self.handler.running)
                self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])
        self.assertFalse(any(call[0] == "stop" for call in self.handler.calls))

    def test_root_compatibility_is_exact_and_does_not_change_legacy_fingerprints(self):
        desired = {
            "name": "Fixture",
            "enabled": True,
            "url": "http://127.0.0.1:8989",
            "version": 3,
            "externalUrl": None,
            "apiKey": "fixture-key",
        }
        native = {
            **desired,
            "url": desired["url"] + "/",
            "apiKey": settings.NATIVE_SECRET_PLACEHOLDER,
        }
        legacy_native = settings._connection_public(
            native, credential_digests=settings._credential_digests(desired)
        )
        legacy_reviewed = settings._connection_public(desired)
        self.assertNotEqual(
            settings.fingerprint(legacy_native), settings.fingerprint(legacy_reviewed)
        )
        self.assertTrue(transition._prepared_connection_matches(native, desired))
        self.assertEqual(
            settings._connection_public(
                native, credential_digests=settings._credential_digests(desired)
            ),
            legacy_native,
        )
        self.assertEqual(settings._connection_public(desired), legacy_reviewed)
        self.assertTrue(
            transition._native_root_url_equivalent(
                "https://example.invalid:8443/", "https://example.invalid:8443"
            )
        )
        self.assertTrue(
            transition._native_root_url_equivalent(
                "http://[::1]:8989", "http://[::1]:8989/"
            )
        )
        for expected, current in (
            ("http://example.invalid/sonarr", "http://example.invalid/sonarr/"),
            ("http://example.invalid?", "http://example.invalid?/"),
            ("http://example.invalid#", "http://example.invalid#/"),
            (
                "http://fixture:credential@example.invalid",
                "http://fixture:credential@example.invalid/",
            ),
            ("ftp://example.invalid", "ftp://example.invalid/"),
        ):
            with self.subTest(expected=expected):
                self.assertFalse(
                    transition._native_root_url_equivalent(current, expected)
                )

    def test_uncertain_activation_retains_stopped_source_until_explicit_rollback(self):
        prepared = self.prepare()
        self.api.activation_error = True
        with self.assertRaises(ApiError):
            transition.cutover_transition(
                self.manager,
                self.handler,
                prepared["prepared_id"],
                prepared["source_fingerprint"],
                True,
                directory=self.transitions,
                client_factory=self.api.factory,
            )
        self.assertFalse(self.handler.running)
        retained = transition.transition_status(
            source_instance="fixture", directory=self.transitions
        )
        self.assertEqual(retained["status"], "cutover_failed")
        self.api.activation_error = False
        transition.rollback_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            directory=self.transitions,
            client_factory=self.api.factory,
        )
        self.assertTrue(self.handler.running)

    def test_cutover_requires_explicit_policy_review(self):
        prepared = self.prepare()
        with self.assertRaisesRegex(
            transition.TransitionConflict, "explicitly acknowledge"
        ):
            transition.cutover_transition(
                self.manager,
                self.handler,
                prepared["prepared_id"],
                prepared["source_fingerprint"],
                False,
                directory=self.transitions,
                client_factory=self.api.factory,
            )
        self.assertTrue(self.handler.running)

    def test_real_void_stop_success_has_physical_closure_proof(self):
        prepared = self.prepare()
        result = transition.cutover_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.transitions,
            client_factory=self.api.factory,
        )
        self.assertTrue(result["source_stopped"])
        self.assertTrue(result["source_stop_attempted"])
        record = settings.read_ownership(
            transition._path(prepared["prepared_id"], directory=self.transitions)
        )
        self.assertTrue(record["source_stop_evidence"]["leader_exited"])
        self.assertTrue(record["source_stop_evidence"]["group_closed"])
        self.assertTrue(record["source_stop_evidence"]["listener_closed"])

    def test_stop_refusal_leaves_source_and_target_searches_unchanged(self):
        prepared = self.prepare()
        with patch.object(
            self.handler, "stop_process", return_value=(False, "fixture refusal")
        ):
            with self.assertRaisesRegex(
                transition.TransitionConflict, "could not be verified"
            ):
                transition.cutover_transition(
                    self.manager,
                    self.handler,
                    prepared["prepared_id"],
                    prepared["source_fingerprint"],
                    True,
                    directory=self.transitions,
                    client_factory=self.api.factory,
                )
        status = transition.transition_status(
            prepared["prepared_id"], directory=self.transitions
        )
        self.assertTrue(self.handler.running)
        self.assertFalse(status["source_stopped"])
        self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])
        transition.rollback_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            directory=self.transitions,
            client_factory=self.api.factory,
        )
        self.assertNotIn(("start", "NeutArr Fixture"), self.handler.calls)

    def test_removed_registry_with_surviving_group_blocks_activation_and_second_source(
        self,
    ):
        prepared = self.prepare()

        def incomplete_stop(_name):
            self.handler.running = False
            self.handler.group_survives = True
            self.handler.process_names.clear()
            return None

        with patch.object(self.handler, "stop_process", side_effect=incomplete_stop):
            with self.assertRaises(transition.TransitionConflict):
                transition.cutover_transition(
                    self.manager,
                    self.handler,
                    prepared["prepared_id"],
                    prepared["source_fingerprint"],
                    True,
                    directory=self.transitions,
                    client_factory=self.api.factory,
                )
        record = settings.read_ownership(
            transition._path(prepared["prepared_id"], directory=self.transitions)
        )
        self.assertTrue(record["source_stop_evidence"]["leader_exited"])
        self.assertFalse(record["source_stop_evidence"]["group_closed"])
        self.assertFalse(record["source_stopped"])
        self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])
        with self.assertRaisesRegex(
            transition.TransitionConflict, "restart was withheld"
        ):
            transition.rollback_transition(
                self.manager,
                self.handler,
                prepared["prepared_id"],
                directory=self.transitions,
                client_factory=self.api.factory,
            )
        self.assertNotIn(("start", "NeutArr Fixture"), self.handler.calls)

    def test_stop_error_after_kill_retains_observed_physical_shutdown(self):
        prepared = self.prepare()

        def failed_after_kill(_name):
            self.handler.running = False
            self.handler.process_names.clear()
            raise RuntimeError("fixture exception after physical shutdown")

        with patch.object(self.handler, "stop_process", side_effect=failed_after_kill):
            with self.assertRaisesRegex(
                transition.TransitionConflict, "shutdown reported an error"
            ):
                transition.cutover_transition(
                    self.manager,
                    self.handler,
                    prepared["prepared_id"],
                    prepared["source_fingerprint"],
                    True,
                    directory=self.transitions,
                    client_factory=self.api.factory,
                )
        status = transition.transition_status(
            prepared["prepared_id"], directory=self.transitions
        )
        self.assertEqual(status["status"], "cutover_failed")
        self.assertTrue(status["source_stopped"])
        self.assertTrue(status["source_stop_attempted"])
        self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])

    def test_open_listener_after_registry_removal_blocks_source_restart(self):
        prepared = self.prepare()
        transition.cutover_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.transitions,
            client_factory=self.api.factory,
        )
        self.handler.process_names.clear()
        with patch.object(transition, "_source_listener_closed", return_value=False):
            with self.assertRaisesRegex(
                transition.TransitionConflict, "restart was withheld"
            ):
                transition.rollback_transition(
                    self.manager,
                    self.handler,
                    prepared["prepared_id"],
                    directory=self.transitions,
                    client_factory=self.api.factory,
                )
        self.assertNotIn(("start", "NeutArr Fixture"), self.handler.calls)
        self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])


if __name__ == "__main__":
    unittest.main()
