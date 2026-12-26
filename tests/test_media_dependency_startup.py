"""Media-dependent starts report a failed prerequisite without waiting ten minutes."""

import ast
import copy
import importlib
from contextlib import contextmanager
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.parse

from utils.auto_update import Update
from utils.core_services import get_core_services
from utils.processes import ProcessHandler
from utils import wait_for_url


def main_functions():
    names = {
        "_run_profilarr_sync_retries",
        "_service_has_enabled_instance",
        "_set_wait_for_urls",
        "_build_plex_wait_entries",
        "_build_media_wait_entries",
        "_apply_waits_to_service",
        "start_configured_process",
    }
    tree = ast.parse(Path("main.py").read_text())
    namespace = {
        "get_core_services": get_core_services,
        "logger": Mock(),
        "cli_battery_is_embedded": lambda *args: False,
        "urllib": urllib,
    }
    module = ast.Module(
        body=[
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names
        ],
        type_ignores=[],
    )
    exec(  # noqa: S102 - checked-in functions only.
        compile(module, "main.py", "exec"), namespace
    )
    return namespace


class MediaDependencyStartupTests(unittest.TestCase):
    def test_profilarr_only_waits_after_incomplete_sync(self):
        scope = main_functions()
        scope["time"] = Mock()
        profilarr_settings = importlib.import_module("utils.profilarr_settings")
        with patch.object(
            profilarr_settings,
            "patch_profilarr_config",
            side_effect=[(True, None), (False, "waiting"), (True, None)],
        ) as sync:
            scope["_run_profilarr_sync_retries"]("profilarr")
            scope["time"].sleep.assert_not_called()
            self.assertEqual(sync.call_count, 1)
            scope["_run_profilarr_sync_retries"]("profilarr")
            scope["time"].sleep.assert_called_once_with(10)
            self.assertEqual(sync.call_count, 3)

    def setUp(self):
        self.config = {
            "puid": 1000,
            "pgid": 1000,
            "silo": {"enabled": True, "process_name": "Silo Server", "port": 8070},
            "plex": {"enabled": False},
            "seerr": {
                "instances": {
                    "Main": {
                        "enabled": True,
                        "process_name": "Seerr Main",
                        "port": 5055,
                        "config_dir": "/reserved-seerr",
                        "command": ["node", "dist/index.js"],
                        "core_service": "silo",
                        "env": {"PORT": "5055"},
                    }
                }
            },
        }
        self.instance = self.config["seerr"]["instances"]["Main"]
        self.manager = SimpleNamespace(
            get=lambda key, default=None: self.config.get(key, default),
            find_key_for_process=lambda name: ("seerr", name.removeprefix("Seerr ")),
            get_instance=lambda name, key: self.config[key]["instances"][name],
        )
        self.handler = object.__new__(ProcessHandler)
        self.handler.logger = Mock()
        self.handler.startup_lock = threading.RLock()
        self.handler.process_registry_lock = threading.RLock()
        self.handler._service_lifecycle_lock = threading.Lock()
        self.handler._service_start_inflight = 0
        self.handler._service_reset_in_progress = False
        self.handler.startup_failures = {
            "Silo Server": "private fixture failure detail"
        }
        self.handler.processes = {}
        self.handler.process_names = {}
        self.handler.external_processes = {}
        self.handler.shutting_down = False
        self.handler._write_startup_state = Mock()
        self.generated = {
            "url": "http://127.0.0.1:8070/api/v1/ready",
            "core_service": "silo",
        }
        self.instance["wait_for_url"] = [self.generated]

    @contextmanager
    def retry_updater(self, admitted, *, blocker=None):
        manager = SimpleNamespace(
            get=self.manager.get,
            find_key_for_process=lambda name: ("silo", None),
            get_instance=lambda instance, key: self.config["silo"],
        )
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = self.handler
        updater._native_provider_update_blocker = Mock(return_value=blocker)
        updater._infinidysk_migration_update_blocker = Mock(return_value=None)
        updater._auto_update_admitted = Mock(side_effect=admitted)
        with (
            patch("utils.auto_update.CONFIG_MANAGER", manager),
            patch("utils.processes.CONFIG_MANAGER", manager),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_namespace_pre_mutation_interrupted",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                return_value="fixture-reservation",
            ) as reserve,
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ) as release,
        ):
            yield updater, reserve, release

    def test_admitted_rebuild_masks_old_failure_only_while_attempt_is_active(self):
        before = dict(self.handler.startup_failures)
        for result in ((False, "fixture build failure"), (object(), None)):

            def admitted(*args):
                self.assertEqual(
                    self.handler._find_process_entry("Silo Server"), (None, None)
                )
                self.assertIsNone(self.handler.failed_url_dependency(self.generated))
                self.assertEqual(self.handler.startup_failures, before)
                return result

            with (
                self.subTest(success=bool(result[0])),
                self.retry_updater(admitted) as (updater, reserve, release),
            ):
                self.assertIn(
                    "failed to start",
                    self.handler.failed_url_dependency(self.generated),
                )
                self.assertEqual(updater.auto_update("Silo Server", False), result)
                self.assertIn(
                    "failed to start",
                    self.handler.failed_url_dependency(self.generated),
                )
                self.assertEqual(self.handler.active_startup_attempts, {})
                self.assertEqual(self.handler.startup_failures, before)
                reserve.assert_called_once()
                release.assert_called_once_with("fixture-reservation")
        self.handler._write_startup_state.assert_not_called()

    def test_admitted_rebuild_exception_releases_scope_and_restores_failure(self):
        before = dict(self.handler.startup_failures)

        def admitted(*args):
            self.assertIsNone(self.handler.failed_url_dependency(self.generated))
            raise RuntimeError("fixture build exception")

        with self.retry_updater(admitted) as (updater, reserve, release):
            with self.assertRaisesRegex(RuntimeError, "fixture build exception"):
                updater.auto_update("Silo Server", False)
            self.assertEqual(self.handler.active_startup_attempts, {})
            self.assertEqual(self.handler.startup_failures, before)
            self.assertIn(
                "failed to start", self.handler.failed_url_dependency(self.generated)
            )
            release.assert_called_once_with("fixture-reservation")

    def test_rejected_admission_never_masks_prior_failure(self):
        with self.retry_updater(
            lambda *args: None, blocker="fixture admission refusal"
        ) as (updater, reserve, release):
            self.assertEqual(
                updater.auto_update("Silo Server", False),
                (None, "fixture admission refusal"),
            )
            updater._auto_update_admitted.assert_not_called()
            reserve.assert_not_called()
            release.assert_not_called()
            self.assertFalse(getattr(self.handler, "active_startup_attempts", {}))
            self.assertIn(
                "failed to start", self.handler.failed_url_dependency(self.generated)
            )

    def test_overlapping_attempts_remain_active_until_both_finish(self):
        entered = [threading.Event(), threading.Event()]
        finish = [threading.Event(), threading.Event()]

        def attempt(index):
            with self.handler.admitted_startup_attempt("Silo Server"):
                entered[index].set()
                finish[index].wait(2)

        workers = [
            threading.Thread(target=attempt, args=(index,)) for index in range(2)
        ]
        with patch("utils.processes.CONFIG_MANAGER", self.manager):
            try:
                for worker in workers:
                    worker.start()
                self.assertTrue(all(event.wait(1) for event in entered))
                self.assertIsNone(self.handler.failed_url_dependency(self.generated))
                finish[0].set()
                workers[0].join(1)
                self.assertFalse(workers[0].is_alive())
                self.assertEqual(
                    self.handler.active_startup_attempts, {"siloserver": 1}
                )
                self.assertIsNone(self.handler.failed_url_dependency(self.generated))
                finish[1].set()
                workers[1].join(1)
                self.assertFalse(workers[1].is_alive())
                self.assertIn(
                    "failed to start",
                    self.handler.failed_url_dependency(self.generated),
                )
            finally:
                for event in finish:
                    event.set()
                for worker in workers:
                    worker.join(2)

    def test_active_retry_does_not_mask_other_service_or_change_custom_target(self):
        self.config["plex"] = {"enabled": True, "process_name": "Plex", "port": 32400}
        self.handler.startup_failures["Plex"] = "fixture Plex failure"
        plex = {"url": "http://127.0.0.1:32400/identity", "core_service": "plex"}
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            self.handler.admitted_startup_attempt("Silo Server"),
        ):
            self.assertIsNone(self.handler.failed_url_dependency(self.generated))
            self.assertIn(
                "Plex failed to start", self.handler.failed_url_dependency(plex)
            )
            self.assertIsNone(
                self.handler.failed_url_dependency({"url": self.generated["url"]})
            )

    def test_generated_media_dependency_uses_silo_port_without_changing_seerr_port(
        self,
    ):
        functions = main_functions()
        waits = functions["_build_media_wait_entries"](self.manager)
        self.assertEqual(waits, [self.generated])
        functions["_apply_waits_to_service"](self.manager, "seerr", waits)
        self.assertEqual(self.instance["wait_for_url"], [self.generated])
        self.assertEqual(self.instance["port"], 5055)
        self.assertEqual(self.instance["env"]["PORT"], "5055")

    def test_main_records_known_launch_failure_without_retaining_exception_details(
        self,
    ):
        functions = main_functions()
        updater = SimpleNamespace(
            auto_update=Mock(return_value=(False, "private fixture failure detail")),
            process_handler=self.handler,
        )
        self.handler.startup_failures.clear()
        self.assertFalse(
            functions["start_configured_process"](self.config["silo"], updater, "silo")
        )
        self.assertIn("Silo Server", self.handler.startup_failures)
        self.assertNotIn(
            "private fixture failure detail",
            self.handler.startup_failures["Silo Server"],
        )

    def test_terminal_failure_refuses_wait_before_http_or_sleep(self):
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch.object(wait_for_url.requests, "request") as request,
            patch.object(wait_for_url.time, "sleep") as sleep,
        ):
            success, error = wait_for_url.wait_for_urls(
                [self.generated],
                "Seerr Main",
                Mock(),
                lambda: False,
                dependency_failure=self.handler.failed_url_dependency,
            )
        self.assertFalse(success)
        self.assertIn("Cannot start Seerr Main", error)
        self.assertIn("Silo Server failed to start", error)
        self.assertNotIn("private fixture failure detail", error)
        request.assert_not_called()
        sleep.assert_not_called()

    def test_main_records_only_the_failed_instance(self):
        functions = main_functions()
        other = {**self.instance, "process_name": "Seerr Other"}
        updater = SimpleNamespace(
            auto_update=Mock(side_effect=[(False, "fixture failure"), (True, None)]),
            process_handler=self.handler,
        )
        self.handler.startup_failures.clear()
        self.assertFalse(
            functions["start_configured_process"](
                {"instances": {"Main": self.instance, "Other": other}}, updater, "seerr"
            )
        )
        self.assertEqual(set(self.handler.startup_failures), {"Seerr Main"})

    def test_process_handler_refuses_dependency_before_spawning_seerr(self):
        self.handler._prefixed_name = lambda value: value
        self.handler._set_restart_disabled = Mock()
        self.handler._reset_healthcheck_state = Mock()
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch("utils.processes.time.sleep"),
            patch("utils.processes.subprocess.Popen") as spawn,
            patch.object(wait_for_url.requests, "request") as request,
        ):
            success, error = self.handler._start_process_admitted(
                "Seerr Main",
                config_dir=self.instance["config_dir"],
                command=self.instance["command"],
                prepared_only=True,
            )
        self.assertFalse(success)
        self.assertIn("Silo Server failed to start", error)
        spawn.assert_not_called()
        request.assert_not_called()

    def test_updater_refuses_affected_instance_but_starts_a_differently_filtered_instance(
        self,
    ):
        self.config["plex"] = {"enabled": True, "process_name": "Plex", "port": 32400}
        other = copy.deepcopy(self.instance)
        other.update(
            process_name="Seerr Other",
            port=5057,
            core_service="plex",
            env={"PORT": "5057"},
        )
        self.config["seerr"]["instances"]["Other"] = other
        functions = main_functions()
        waits = functions["_build_media_wait_entries"](self.manager)
        functions["_apply_waits_to_service"](self.manager, "seerr", waits)
        self.assertEqual(self.instance["wait_for_url"], [self.generated])
        self.assertEqual(
            [urllib.parse.urlsplit(row["url"]).port for row in other["wait_for_url"]],
            [32400],
        )
        updater = object.__new__(Update)
        updater.process_handler = self.handler
        updater.logger = Mock()
        process = object()
        self.handler.start_process = Mock(return_value=(process, None))
        updater._finalize_runtime_snapshot = Mock(return_value=(process, None))
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.time.sleep"),
            patch.object(
                wait_for_url.requests,
                "request",
                return_value=SimpleNamespace(status_code=200),
            ) as request,
        ):
            result, error = updater.start_process(
                "Seerr Main", self.instance, "seerr", "Main"
            )
            self.assertFalse(result)
            self.assertIn("Silo Server failed to start", error)
            self.handler.start_process.assert_not_called()
            request.assert_not_called()
            result, error = updater.start_process(
                "Seerr Other", other, "seerr", "Other"
            )
        self.assertIs(result, process)
        self.assertIsNone(error)
        self.assertEqual(self.handler.start_process.call_args.args[0], "Seerr Other")
        self.assertEqual(request.call_args.args[1], "http://127.0.0.1:32400/identity")
        self.assertEqual(other["env"]["PORT"], "5057")

    def test_live_child_after_migration_deadline_is_not_declared_dead(self):
        process = Mock()
        process.poll.return_value = None
        self.handler.processes[123] = {"name": "Silo Server", "process_obj": process}
        with patch("utils.processes.CONFIG_MANAGER", self.manager):
            self.assertIsNone(self.handler.failed_url_dependency(self.generated))
        process.poll.return_value = 1
        with patch("utils.processes.CONFIG_MANAGER", self.manager):
            self.assertIn(
                "failed to start", self.handler.failed_url_dependency(self.generated)
            )

    def test_healthy_native_silo_readiness_still_starts_seerr(self):
        # Pinned Silo retains GET /api/v1/ready outside the retired v1 API:
        # healthy PostgreSQL returns JSON status=ok; storage-only degradation
        # returns status=degraded with HTTP 200 and does not gate readiness.
        for status in ("ok", "degraded"):
            with self.subTest(status=status):
                self.handler.startup_failures.clear()
                updater = object.__new__(Update)
                updater.process_handler = self.handler
                updater.logger = Mock()
                process = object()
                self.handler.start_process = Mock(return_value=(process, None))
                updater._finalize_runtime_snapshot = Mock(return_value=(process, None))
                response = SimpleNamespace(
                    status_code=200,
                    headers={"content-type": "application/json"},
                    json=lambda: {"status": status},
                )
                with (
                    patch("utils.processes.CONFIG_MANAGER", self.manager),
                    patch("utils.auto_update.CONFIG_MANAGER", self.manager),
                    patch("utils.auto_update.time.sleep"),
                    patch.object(
                        wait_for_url.requests, "request", return_value=response
                    ) as request,
                ):
                    result, error = updater.start_process(
                        "Seerr Main", self.instance, "seerr", "Main"
                    )
                self.assertIs(result, process)
                self.assertIsNone(error)
                self.handler.start_process.assert_called_once()
                self.assertEqual(request.call_args.args, ("GET", self.generated["url"]))
                self.assertEqual(self.instance["env"]["PORT"], "5055")

    def test_live_migration_child_can_recover_readiness_then_start_seerr(self):
        child = Mock()
        child.poll.return_value = None
        self.handler.processes[123] = {"name": "Silo Server", "process_obj": child}
        updater = object.__new__(Update)
        updater.process_handler = self.handler
        updater.logger = Mock()
        process = object()
        self.handler.start_process = Mock(return_value=(process, None))
        updater._finalize_runtime_snapshot = Mock(return_value=(process, None))
        responses = [
            SimpleNamespace(status_code=503, json=lambda: {"status": "error"}),
            SimpleNamespace(status_code=200, json=lambda: {"status": "ok"}),
        ]
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.time.sleep"),
            patch.object(
                wait_for_url.requests, "request", side_effect=responses
            ) as request,
        ):
            result, error = updater.start_process(
                "Seerr Main", self.instance, "seerr", "Main"
            )
        self.assertIs(result, process)
        self.assertIsNone(error)
        self.assertEqual(request.call_count, 2)
        self.assertTrue(
            all(
                call.args == ("GET", self.generated["url"])
                for call in request.call_args_list
            )
        )
        self.handler.start_process.assert_called_once()

    def test_live_external_process_is_not_declared_dead(self):
        self.handler.external_processes["Silo Server"] = 123
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch("utils.processes.psutil.pid_exists", return_value=True),
        ):
            self.assertIsNone(self.handler.failed_url_dependency(self.generated))

    def test_custom_remote_wrong_port_and_unrecorded_waits_keep_http_semantics(self):
        entries = [
            {"url": self.generated["url"]},
            {**self.generated, "url": "https://media.example.test:8070/api/v1/ready"},
            {**self.generated, "url": "http://127.0.0.1:5055/api/v1/ready"},
            {**self.generated, "core_service": "seerr"},
        ]
        with patch("utils.processes.CONFIG_MANAGER", self.manager):
            for entry in entries:
                with self.subTest(entry=entry):
                    self.assertIsNone(self.handler.failed_url_dependency(entry))
            self.handler.startup_failures.clear()
            self.assertIsNone(self.handler.failed_url_dependency(self.generated))
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch.object(
                wait_for_url.requests,
                "request",
                return_value=SimpleNamespace(status_code=200),
            ) as request,
        ):
            self.assertEqual(
                wait_for_url.wait_for_urls(
                    entries,
                    "Seerr",
                    Mock(),
                    lambda: False,
                    dependency_failure=self.handler.failed_url_dependency,
                ),
                (True, None),
            )
        self.assertEqual(request.call_count, len(entries))

    def test_failure_appearing_during_wait_is_observed_before_another_http_probe(self):
        self.handler.startup_failures.clear()

        def fail_after_probe(_seconds):
            self.handler.startup_failures["Silo Server"] = "terminal failure"

        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch.object(wait_for_url.time, "sleep", side_effect=fail_after_probe),
            patch.object(
                wait_for_url.requests,
                "request",
                return_value=SimpleNamespace(status_code=503),
            ) as request,
        ):
            success, error = wait_for_url.wait_for_urls(
                [self.generated],
                "Seerr",
                Mock(),
                lambda: False,
                dependency_failure=self.handler.failed_url_dependency,
            )
        self.assertFalse(success)
        self.assertIn("Silo Server failed to start", error)
        request.assert_called_once()

    def test_unavailable_failure_metadata_does_not_leak_exception_or_skip_http(self):
        logger = Mock()
        with patch.object(
            wait_for_url.requests,
            "request",
            return_value=SimpleNamespace(status_code=200),
        ) as request:
            result = wait_for_url.wait_for_urls(
                [self.generated],
                "Seerr",
                logger,
                lambda: False,
                dependency_failure=Mock(
                    side_effect=RuntimeError("private fixture failure detail")
                ),
            )
        self.assertEqual(result, (True, None))
        self.assertNotIn("private fixture failure detail", repr(logger.mock_calls))
        request.assert_called_once()
