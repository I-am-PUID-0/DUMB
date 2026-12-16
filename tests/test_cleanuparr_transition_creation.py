"""Self-contained preparation, read-only choices and owned creation retries."""

import copy
import asyncio
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from tests.test_cleanuparr_connections import NativeApi, ProcessFixture
from utils import cleanuparr_settings as settings
from utils import cleanuparr_transition as transition
from utils import cleanuparr_transition_target as targets
from utils.cleanuparr_runtime import scope_fresh_cleanuparr_instance


class TargetCreationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(patch.stopall)
        self.root = Path(self.temporary.name)
        self.directory = str(self.root / "transitions")
        patch.object(settings, "_DIRECTORY", str(self.root / "private")).start()
        patch.object(targets, "_present", return_value=False).start()
        patch.object(targets, "_port_unclaimed", return_value=True).start()
        patch.object(
            targets, "_runtime_identity", return_value="fixture-runtime"
        ).start()
        patch.object(transition, "_source_listener_closed", return_value=True).start()
        patch.object(
            transition, "_source_group_id", side_effect=lambda process: process.pid
        ).start()
        self.defaults_path = (
            Path(__file__).resolve().parents[1] / "utils/dumb_config.json"
        )
        self.defaults = json.loads(self.defaults_path.read_text())
        self.source_name = "Library Books"
        native = self.root / "neutarr"
        native.mkdir()
        self.native_file = native / "sonarr.json"
        self.native_file.write_text(
            json.dumps(
                {
                    "instances": [
                        {
                            "name": "Source Arr",
                            "api_url": "http://127.0.0.1:8989/sonarr",
                            "api_key": "fixture-arr-key",
                            "enabled": True,
                        }
                    ],
                    "hunt_missing_items": 1,
                    "hunt_upgrade_items": 0,
                    "sleep_duration": 900,
                }
            )
        )
        xml = self.root / "sonarr.xml"
        xml.write_text(
            "<Config><ApiKey>fixture-arr-key</ApiKey><UrlBase>/sonarr</UrlBase></Config>"
        )
        self.source = {
            "enabled": True,
            "process_name": "NeutArr Fixture",
            "core_service": ["decypharr", "sabnzbd"],
            "arr_instance_name": "Library",
            "config_dir": str(native.parent / "source"),
            "env": {"NEUTARR_CONFIG_DIR": str(native)},
        }
        self.config = {
            "neutarr": {"instances": {self.source_name: self.source}},
            "cleanuparr": copy.deepcopy(self.defaults["cleanuparr"]),
            "sonarr": {
                "instances": {
                    "Library": {
                        "enabled": True,
                        "port": 8989,
                        "config_file": str(xml),
                        "use_neutarr": True,
                        "use_cleanuparr": False,
                    }
                }
            },
        }
        self.saves = []
        self.disk = self.root / "controller.json"
        self.disk.write_text(json.dumps(self.config))

        def atomic(data):
            self.saves.append(copy.deepcopy(data))
            self.disk.write_text(json.dumps(data))

        self.manager = SimpleNamespace(
            config=self.config,
            file_path=str(self.disk),
            default_config_path=str(self.defaults_path),
            _atomic_write=atomic,
        )
        self.handler = ProcessFixture()
        self.api = NativeApi()
        self.starts = []
        self.fail_start = False

        def start(name, enable_update):
            self.starts.append((name, enable_update))
            target = self.config["cleanuparr"]["instances"][self.source_name]
            self.assertTrue(self.handler.running)
            self.assertFalse(target["auto_setup"])
            self.assertEqual(target["arr_instances"], [])
            if self.fail_start:
                return None, "Fixture install failed"
            self.handler.process_names[name] = SimpleNamespace(poll=lambda: None)
            return True, None

        self.updater = SimpleNamespace(auto_update=start)

    def preview(self, target=None, mode="create"):
        return transition.preview_transition(
            self.config,
            self.source_name,
            target,
            target_mode=mode,
            directory=self.directory,
            manager=self.manager,
        )

    def prepare(self, plan=None):
        plan = plan or self.preview()
        return transition.prepare_transition(
            self.manager,
            self.handler,
            self.source_name,
            plan["target_instance"],
            plan["source_fingerprint"],
            target_mode="create",
            target_fingerprint=plan["target_fingerprint"],
            directory=self.directory,
            client_factory=self.api.factory,
            updater=self.updater,
        )

    def test_options_resolves_current_process_without_parsing_and_subject_is_stable(
        self,
    ):
        options = transition.transition_options(
            self.config,
            source_process_name="NeutArr Fixture",
            directory=self.directory,
            manager=self.manager,
        )
        self.assertEqual(options["protocol_version"], 2)
        self.assertEqual(options["source_instance"], self.source_name)
        self.assertEqual(options["suggested_target"]["instance"], self.source_name)
        subject = options["sources"][0]["notice_subject"]
        self.assertRegex(subject, r"^cleanuparr:[a-f0-9]{64}$")
        self.source["process_name"] = "Renamed native service"
        renamed = transition.transition_options(
            self.config,
            self.source_name,
            directory=self.directory,
            manager=self.manager,
        )
        self.assertEqual(renamed["sources"][0]["notice_subject"], subject)
        with self.assertRaises(transition.TransitionConflict):
            transition.transition_options(
                self.config,
                source_process_name="NeutArr Library Books",
                directory=self.directory,
                manager=self.manager,
            )

    def test_preview_proposes_missing_same_named_target_without_writes(self):
        before = copy.deepcopy(self.config)
        plan = self.preview()
        self.assertEqual(plan["protocol_version"], 1)
        self.assertEqual(plan["target_instance"], self.source_name)
        self.assertTrue(plan["target_creation"]["would_create"])
        self.assertEqual(
            plan["target_creation"]["core_service"], self.source["core_service"]
        )
        self.assertEqual(plan["target_creation"]["arr_instance_name"], "Library")
        self.assertNotEqual(plan["target_creation"]["port"], 11011)
        self.assertEqual(before, self.config)
        self.assertFalse(self.saves)
        self.assertFalse(self.api.calls)
        self.assertFalse(Path(self.directory).exists())

    def test_options_keeps_valid_source_when_retained_named_target_is_missing(self):
        self.fail_start = True
        with self.assertRaises(settings.CleanuparrSetupError):
            self.prepare()
        receipt_path = targets._receipt_path(self.source_name, self.directory)
        receipt = targets.read_ownership(receipt_path)
        self.assertTrue(receipt["configuration_written"])
        self.assertEqual(receipt["stage"], "provision_failed")
        self.config["cleanuparr"]["instances"].pop(self.source_name)
        self.disk.write_text(json.dumps(self.config))
        config_before, receipt_before = (
            self.disk.read_bytes(),
            receipt_path.read_bytes(),
        )
        source_before, memory_before = self.native_file.read_bytes(), copy.deepcopy(
            self.config
        )
        saves_before = len(self.saves)
        options = transition.transition_options(
            self.config,
            source_process_name="NeutArr Fixture",
            directory=self.directory,
            manager=self.manager,
        )
        self.assertEqual(options["source_instance"], self.source_name)
        self.assertEqual(
            [row["instance"] for row in options["sources"]], [self.source_name]
        )
        self.assertTrue(options["sources"][0]["enabled"])
        self.assertIsNone(options["suggested_target"])
        self.assertEqual(options["target_status"]["status"], "blocked")
        self.assertEqual(options["target_status"]["instance"], self.source_name)
        self.assertEqual(
            options["target_status"]["reason_code"], "target_review_required"
        )
        for action in (self.preview, self.prepare):
            with self.assertRaisesRegex(
                settings.CleanuparrSetupError, "changed or was removed"
            ):
                action()
        self.assertEqual(self.disk.read_bytes(), config_before)
        self.assertEqual(receipt_path.read_bytes(), receipt_before)
        self.assertEqual(self.native_file.read_bytes(), source_before)
        self.assertEqual(self.config, memory_before)
        self.assertEqual(len(self.saves), saves_before)
        self.assertTrue(self.handler.running)

    def test_options_always_reports_ready_or_unselected_target_state(self):
        selected = transition.transition_options(
            self.config, directory=self.directory, manager=self.manager
        )
        self.assertEqual(
            selected["target_status"], {"status": "ready", "instance": self.source_name}
        )
        self.config["neutarr"]["instances"]["Another"] = {
            **copy.deepcopy(self.source),
            "process_name": "Another NeutArr",
        }
        unselected = transition.transition_options(
            self.config, directory=self.directory, manager=self.manager
        )
        self.assertEqual(
            unselected["target_status"], {"status": "unselected", "instance": None}
        )
        self.assertIsNone(unselected["suggested_target"])
        self.assertEqual(len(unselected["sources"]), 2)

    def test_options_blocks_only_target_and_never_publishes_target_exception_text(self):
        with patch.object(
            transition,
            "target_proposal",
            side_effect=settings.CleanuparrSetupError("fixture-native-secret-output"),
        ) as proposal:
            options = transition.transition_options(
                self.config,
                self.source_name,
                directory=self.directory,
                manager=self.manager,
            )
            self.assertEqual(options["target_status"]["status"], "blocked")
            self.assertNotIn("fixture-native-secret-output", json.dumps(options))
            before = proposal.call_count
            for selection in (
                {"source_instance": "Missing"},
                {"source_process_name": "Missing"},
                {
                    "source_instance": "Missing",
                    "source_process_name": "NeutArr Fixture",
                },
            ):
                with self.assertRaises(transition.TransitionConflict):
                    transition.transition_options(
                        self.config,
                        directory=self.directory,
                        manager=self.manager,
                        **selection,
                    )
            self.assertEqual(proposal.call_count, before)

    def test_prepare_creates_installs_and_starts_only_target_then_retries_idempotently(
        self,
    ):
        original = self.native_file.read_bytes()
        prepared = self.prepare()
        self.assertEqual(prepared["status"], "prepared")
        self.assertTrue(self.handler.running)
        self.assertEqual(self.starts, [("Cleanuparr " + self.source_name, False)])
        target = self.config["cleanuparr"]["instances"][self.source_name]
        self.assertEqual(target["core_service"], self.source["core_service"])
        self.assertNotIn("NEUTARR_CONFIG_DIR", target["env"])
        self.assertEqual(target["env"]["DATABASE_PROVIDER"], "sqlite")
        self.assertFalse(target["postgres_enabled"])
        self.assertFalse(self.api.policy["seeker"]["proactiveSearchEnabled"])
        self.assertTrue(self.api.policy["general"]["dryRun"])
        self.assertEqual(self.native_file.read_bytes(), original)
        again = self.prepare(self.preview())
        self.assertEqual(again["prepared_id"], prepared["prepared_id"])
        self.assertEqual(len(self.starts), 1)

    def test_failed_owned_install_is_retained_and_retry_does_not_overwrite_user_options(
        self,
    ):
        self.fail_start = True
        plan = self.preview()
        with self.assertRaises(settings.CleanuparrSetupError):
            self.prepare(plan)
        self.assertTrue(self.handler.running)
        self.assertEqual(
            transition.transition_status(
                source_instance=self.source_name, directory=self.directory
            )["status"],
            "prepare_failed",
        )
        self.fail_start = False
        prepared = self.prepare(plan)
        self.assertEqual(prepared["status"], "prepared")
        self.config["cleanuparr"]["instances"][self.source_name]["auto_update"] = True
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "changed or was removed"
        ):
            self.preview()

    def test_real_same_named_existing_target_requires_explicit_reuse(self):
        existing = copy.deepcopy(self.defaults["cleanuparr"]["instances"]["Default"])
        existing.update(process_name="User Cleanuparr", auto_update=True)
        self.config["cleanuparr"]["instances"][self.source_name] = existing
        before = copy.deepcopy(existing)
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "already uses this name"
        ):
            self.preview()
        plan = self.preview(mode="existing")
        self.assertTrue(plan["target_creation"]["requires_review"])
        self.assertEqual(existing, before)

    def test_disabled_default_is_promoted_only_when_pristine_and_without_native_state(
        self,
    ):
        self.config["neutarr"]["instances"]["Default"] = self.config["neutarr"][
            "instances"
        ].pop(self.source_name)
        self.source_name = "Default"
        plan = self.preview()
        self.assertTrue(plan["target_creation"]["reuses_untouched_template"])
        self.config["cleanuparr"]["instances"]["Default"]["auto_update"] = True
        with self.assertRaises(settings.CleanuparrSetupError):
            self.preview()
        self.config["cleanuparr"]["instances"]["Default"]["auto_update"] = False
        with patch.object(targets, "_present", return_value=True):
            with self.assertRaises(settings.CleanuparrSetupError):
                self.preview()

    def test_path_alias_and_proposal_change_are_refused_before_lifecycle(self):
        other = scope_fresh_cleanuparr_instance(
            self.defaults["cleanuparr"]["instances"]["Default"], "Library_Books"
        )
        other["process_name"] = "Other helper"
        self.config["cleanuparr"]["instances"]["Library_Books"] = other
        with self.assertRaisesRegex(settings.CleanuparrSetupError, "paths overlap"):
            self.preview()
        self.config["cleanuparr"]["instances"].pop("Library_Books")
        plan = self.preview()
        self.config["other"] = {
            "port": plan["target_creation"]["port"],
            "process_name": "Other service",
        }
        self.disk.write_text(json.dumps(self.config))
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "changed after preview"
        ):
            self.prepare(plan)
        self.assertFalse(self.starts)
        self.assertFalse(self.saves)

    def test_created_target_keeps_regular_hooks_idempotent_after_cutover_and_restart(
        self,
    ):
        prepared = self.prepare()
        transition.cutover_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.directory,
            client_factory=self.api.factory,
        )
        target = self.config["cleanuparr"]["instances"][self.source_name]
        self.assertTrue(target["auto_setup"])
        self.assertEqual(target["arr_instance_name"], "Library")
        policies = copy.deepcopy(self.api.policy)
        native = copy.deepcopy(self.api.rows)
        reloaded = copy.deepcopy(self.config)
        ok, error = settings.patch_cleanuparr_config(
            configuration=reloaded, client_factory=self.api.factory
        )
        self.assertTrue(ok, error)
        self.assertEqual(self.api.rows, native)
        self.assertEqual(self.api.policy, policies)
        transition.rollback_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            directory=self.directory,
            client_factory=self.api.factory,
        )
        self.assertTrue(self.handler.running)
        self.assertFalse(target["auto_setup"])
        self.assertFalse(self.api.rows["sonarr"][0]["enabled"])

    def test_reserved_special_ports_and_live_listener_are_not_reused(self):
        self.config["other"] = {
            "process_name": "Other",
            "enabled": False,
            "frontend_port": 11012,
            "backend_port": 11013,
            "jellyfin_port": 11014,
            "audiobookshelf_port": 11015,
        }
        before = copy.deepcopy(self.config)
        with patch.object(
            targets, "_port_unclaimed", side_effect=lambda port: port != 11016
        ):
            plan = self.preview()
        self.assertEqual(plan["target_creation"]["port"], 11017)
        self.assertEqual(self.config, before)

    def test_directory_and_log_containment_is_a_collision(self):
        plan = self.preview()
        self.config["other"] = {
            "process_name": "Other",
            "log_file": plan["target_creation"]["runtime_dir"] + "/sibling.log",
        }
        with self.assertRaisesRegex(settings.CleanuparrSetupError, "paths overlap"):
            self.preview()

    def test_exact_reserved_receipt_resumes_after_config_save_before_flag_update(self):
        plan = self.preview()
        name, candidate, _manifest, _receipt = targets.target_proposal(
            self.config,
            self.source_name,
            self.source_name,
            self.directory,
            manager=self.manager,
            target_mode="create",
        )
        path = targets._receipt_path(name, self.directory, create=True)
        receipt = {
            "source_instance": self.source_name,
            "target_instance": name,
            "target_mode": "create",
            "proposal_identity": plan["target_fingerprint"],
            "proposal_config_identity": targets.fingerprint(candidate),
            "proposal": candidate,
            "configuration_written": False,
            "stage": "reserved",
        }
        settings.write_ownership(path, receipt)
        self.config["cleanuparr"]["instances"][name] = copy.deepcopy(candidate)
        self.disk.write_text(json.dumps(self.config))
        prepared = self.prepare(plan)
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(Path(self.directory).stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_failed_background_preparation_offers_only_valid_manual_retry(self):
        from utils.cleanuparr_transition_jobs import begin_preparation

        self.fail_start = True
        plan = self.preview()
        queued = begin_preparation(
            self.manager,
            self.handler,
            self.updater,
            self.source_name,
            self.source_name,
            plan["source_fingerprint"],
            target_mode="create",
            target_fingerprint=plan["target_fingerprint"],
            directory=self.directory,
            client_factory=self.api.factory,
        )
        deadline = time.monotonic() + 3
        while True:
            status = transition.transition_status(
                queued["prepared_id"],
                directory=self.directory,
                configuration=self.config,
                manager=self.manager,
            )
            if status["status"] not in {"preparing", "queued"}:
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(status["status"], "prepare_failed")
        self.assertTrue(status["can_retry"])
        self.assertEqual(
            status["retry_payload"]["target_fingerprint"], plan["target_fingerprint"]
        )
        self.native_file.write_text(self.native_file.read_text() + " ")
        changed = transition.transition_status(
            queued["prepared_id"],
            directory=self.directory,
            configuration=self.config,
            manager=self.manager,
        )
        self.assertFalse(changed["can_retry"])
        self.assertTrue(changed["fresh_preview_required"])
        self.assertTrue(self.handler.running)

    def test_real_api_source_options_and_queued_creation(self):
        if os.environ.get("DUMB_CLEANUPARR_CREATION_API_CHILD") != "1":
            child = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "unittest",
                    "tests.test_cleanuparr_transition_creation.TargetCreationTests.test_real_api_source_options_and_queued_creation",
                ],
                cwd=self.defaults_path.parents[1],
                env={**os.environ, "DUMB_CLEANUPARR_CREATION_API_CHILD": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            return
        from fastapi import FastAPI
        from api.routers import cleanuparr as router

        patch.object(transition, "_DIRECTORY", self.directory).start()
        patch.object(router, "CONFIG_MANAGER", self.manager).start()
        patch.object(router, "_mutation_guard", nullcontext).start()
        patch.object(targets, "_wait_ready", lambda *_args, **_kwargs: None).start()
        native_auth = settings.authenticated_client
        patch.object(
            transition,
            "authenticated_client",
            lambda *args, **kwargs: native_auth(
                *args, **{**kwargs, "client_factory": self.api.factory}
            ),
        ).start()
        app = FastAPI()
        app.include_router(router.cleanuparr_router, prefix="/process")
        app.dependency_overrides[router.get_optional_current_user] = (
            lambda: "fixture-admin"
        )
        app.dependency_overrides[router.get_process_handler] = lambda: self.handler
        app.dependency_overrides[router.get_updater] = lambda: self.updater

        async def request(method, path, body=None, query=None):
            sent, consumed = [], False

            async def receive():
                nonlocal consumed
                if consumed:
                    return {"type": "http.disconnect"}
                consumed = True
                return {
                    "type": "http.request",
                    "body": json.dumps(body).encode() if body is not None else b"",
                    "more_body": False,
                }

            async def send(message):
                sent.append(message)

            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": urlencode(query or {}).encode(),
                    "root_path": "",
                    "headers": [(b"content-type", b"application/json")],
                    "server": ("fixture", 80),
                    "client": ("127.0.0.1", 1234),
                },
                receive,
                send,
            )
            status = next(
                item["status"] for item in sent if item["type"] == "http.response.start"
            )
            return status, json.loads(
                b"".join(
                    item.get("body", b"")
                    for item in sent
                    if item["type"] == "http.response.body"
                )
            )

        code, options = asyncio.run(
            request(
                "GET",
                "/process/cleanuparr-transition/options",
                query={"source_process_name": "NeutArr Fixture"},
            )
        )
        self.assertEqual(code, 200)
        self.assertEqual(options["protocol_version"], 2)
        self.assertEqual(options["source_instance"], self.source_name)
        self.assertEqual(options["target_status"]["status"], "ready")
        with patch.object(
            transition,
            "target_proposal",
            side_effect=settings.CleanuparrSetupError(
                "fixture target validation refusal"
            ),
        ):
            code, blocked_options = asyncio.run(
                request(
                    "GET",
                    "/process/cleanuparr-transition/options",
                    query={"source_process_name": "NeutArr Fixture"},
                )
            )
            self.assertEqual(code, 200)
            self.assertEqual(blocked_options["source_instance"], self.source_name)
            self.assertEqual(blocked_options["target_status"]["status"], "blocked")
            self.assertEqual(len(blocked_options["sources"]), 1)
            code, _error = asyncio.run(
                request(
                    "GET",
                    "/process/cleanuparr-transition/options",
                    query={"source_process_name": "Unknown NeutArr"},
                )
            )
            self.assertEqual(code, 409)
        selection = {
            "source_instance": options["source_instance"],
            "target_mode": "create",
        }
        code, plan = asyncio.run(
            request("POST", "/process/cleanuparr-transition/preview", selection)
        )
        self.assertEqual(code, 200)
        self.assertTrue(plan["target_creation"]["would_create"])
        from utils.arrangement_state import SetupConflict

        @contextmanager
        def blocked():
            raise SetupConflict(
                "A database migration owns managed setup.", reason_code="database_busy"
            )
            yield

        with patch.object(router, "_mutation_guard", blocked):
            blocked_code, _error = asyncio.run(
                request(
                    "POST",
                    "/process/cleanuparr-transition/prepare",
                    {
                        **selection,
                        "source_fingerprint": plan["source_fingerprint"],
                        "target_fingerprint": plan["target_fingerprint"],
                    },
                )
            )
        self.assertEqual(blocked_code, 409)
        self.assertFalse(Path(self.directory).exists())
        self.assertFalse(self.starts)
        code, queued = asyncio.run(
            request(
                "POST",
                "/process/cleanuparr-transition/prepare",
                {
                    **selection,
                    "source_fingerprint": plan["source_fingerprint"],
                    "target_fingerprint": plan["target_fingerprint"],
                },
            )
        )
        self.assertEqual(code, 200)
        self.assertEqual(queued["status"], "preparing")
        deadline = time.monotonic() + 5
        while True:
            code, progress = asyncio.run(
                request(
                    "GET",
                    "/process/cleanuparr-transition/status",
                    query={"prepared_id": queued["prepared_id"]},
                )
            )
            self.assertEqual(code, 200)
            if progress["status"] != "preparing":
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(progress["status"], "prepared")
        self.assertEqual(progress["target_instance"], self.source_name)
        self.assertTrue(self.handler.running)
        # The terminal snapshot may precede the worker's final receipt cleanup.
        # Reap this task-owned thread before removing its disposable directory.
        from utils import cleanuparr_transition_jobs as preparation_jobs

        with preparation_jobs._LOCK:
            worker = preparation_jobs._WORKERS.get(queued["prepared_id"])
        if worker is not None:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

    def test_unrelated_session_override_is_preserved_without_blocking_creation(
        self,
    ):
        self.config["unrelated"] = {
            "process_name": "Other service",
            "enabled": False,
            "port": 14000,
        }
        self.disk.write_text(json.dumps(self.config))
        source = self.native_file.read_bytes()
        self.config["unrelated"]["enabled"] = True
        plan = self.preview()
        self.prepare(plan)
        self.assertFalse(json.loads(self.disk.read_text())["unrelated"]["enabled"])
        self.assertTrue(self.config["unrelated"]["enabled"])
        self.assertEqual(self.native_file.read_bytes(), source)
        self.assertIn(self.source_name, self.config["cleanuparr"]["instances"])
        self.assertTrue(self.handler.running)

    def test_unrelated_session_override_is_not_persisted_by_cutover(self):
        self.config["unrelated"] = {
            "process_name": "Other service",
            "enabled": False,
            "port": 14000,
        }
        self.disk.write_text(json.dumps(self.config))
        prepared = self.prepare()
        self.config["unrelated"]["enabled"] = True
        transition.cutover_transition(
            self.manager,
            self.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.directory,
            client_factory=self.api.factory,
        )
        self.assertFalse(json.loads(self.disk.read_text())["unrelated"]["enabled"])
        self.assertTrue(self.config["unrelated"]["enabled"])
        self.assertFalse(self.handler.running)

    def test_new_target_pins_sqlite_without_rewriting_reused_native_provider(self):
        with patch.dict(
            os.environ,
            {
                "DATABASE_PROVIDER": "postgres",
                "POSTGRES_HOST": "database.example.invalid",
            },
        ):
            _name, candidate, _manifest, _receipt = targets.target_proposal(
                self.config,
                self.source_name,
                self.source_name,
                self.directory,
                manager=self.manager,
                target_mode="create",
            )
        self.assertFalse(candidate["postgres_enabled"])
        self.assertEqual(candidate["env"]["DATABASE_PROVIDER"], "sqlite")
        reused = copy.deepcopy(self.defaults["cleanuparr"]["instances"]["Default"])
        reused["env"] = {"DATABASE_PROVIDER": "postgres"}
        self.config["cleanuparr"]["instances"][self.source_name] = reused
        _name, candidate, _manifest, _receipt = targets.target_proposal(
            self.config,
            self.source_name,
            self.source_name,
            self.directory,
            manager=self.manager,
            target_mode="existing",
        )
        self.assertEqual(candidate["env"]["DATABASE_PROVIDER"], "postgres")


if __name__ == "__main__":
    unittest.main()
