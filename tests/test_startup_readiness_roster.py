"""Current lifecycle selection must not overwrite immutable boot evidence."""

import copy
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils.processes import ProcessHandler
from utils.startup_readiness import readiness_roster, readiness_service_catalog


class CurrentReadinessRosterTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="dumb-readiness-roster-")
        self.addCleanup(scratch.cleanup)
        self.configuration = {
            "example": {"enabled": True, "process_name": "Source"},
            "replacement": {"enabled": False, "process_name": "Replacement"},
        }

        def find(name):
            for key, entry in self.configuration.items():
                if entry.get("process_name") == name:
                    return key, None
            return None, None

        manager = SimpleNamespace(
            config=self.configuration,
            get=lambda key, default=None: self.configuration.get(key, default),
            find_key_for_process=find,
            get_instance=lambda _instance, key: self.configuration.get(key),
        )
        self.enterContext(patch("utils.processes.CONFIG_MANAGER", manager))
        self.handler = object.__new__(ProcessHandler)
        with patch.object(ProcessHandler, "_write_startup_state"):
            self.handler.init_attributes(Mock())
        self.handler.startup_state_path = str(Path(scratch.name) / "startup.json")
        self.handler.set_startup_expected_services(["Source"])
        self.handler.external_processes["Source"] = os.getpid()
        self.handler.get_process_health = Mock(
            return_value={"status": "healthy", "reason": None}
        )

    def replace(self, *, remove=False):
        if remove:
            self.configuration.pop("example")
        else:
            self.configuration["example"]["enabled"] = False
        self.configuration["replacement"]["enabled"] = True
        self.handler.external_processes.pop("Source", None)
        self.handler.external_processes["Replacement"] = os.getpid()

    def test_cutover_updates_current_roster_but_retains_boot_selection(self):
        self.handler.complete_startup()
        self.replace()
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Replacement"])
        self.assertEqual(status["boot_expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertEqual(status["inactive_services"]["Source"]["state"], "disabled")
        self.assertEqual(set(status["services"]), {"Replacement"})
        self.assertEqual(self.handler.startup_expected_services, {"Source"})
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertEqual(saved["boot_expected_services"], ["Source"])
        self.assertEqual(saved["expected_services"], ["Replacement"])

    def test_removed_service_is_not_reported_as_a_missing_current_process(self):
        self.handler.complete_startup()
        self.replace(remove=True)
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Replacement"])
        self.assertEqual(status["inactive_services"]["Source"]["state"], "removed")
        self.assertEqual(status["current_readiness"]["state"], "ready")

    def test_renamed_service_requires_its_new_identity(self):
        self.handler.complete_startup()
        self.configuration["example"]["process_name"] = "Renamed"
        self.handler.external_processes.pop("Source")
        self.handler.external_processes["Renamed"] = os.getpid()
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Renamed"])
        self.assertEqual(status["boot_expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "ready")

    def test_new_enabled_service_without_a_process_is_not_ignored(self):
        self.handler.complete_startup()
        self.configuration["replacement"]["enabled"] = True
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Replacement", "Source"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")
        self.assertEqual(status["services"]["Replacement"]["state"], "pending")

    def test_disabled_boot_failure_stays_history_without_blocking_replacement(self):
        failure = {"Source": "Original launch failed"}
        self.handler.complete_startup(failure)
        self.replace()
        status = self.handler.get_startup_status()
        self.assertEqual(status["phase"], "degraded")
        self.assertEqual(status["failures"], failure)
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertTrue(status["startup_history_dismissible"])

    def test_unbound_controller_failure_is_not_retired_with_a_service(self):
        self.handler.complete_startup({"DUMB": "Controller failure"})
        self.replace()
        status = self.handler.get_startup_status()
        self.assertEqual(status["current_readiness"]["state"], "degraded")
        self.assertFalse(status["startup_history_dismissible"])

    def test_verified_all_disabled_selection_can_be_empty(self):
        self.handler.complete_startup()
        self.configuration["example"]["enabled"] = False
        self.handler.external_processes.clear()
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], [])
        self.assertTrue(status["roster_verified"])
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertTrue(status["current_readiness"]["fresh"])

    def test_crashed_enabled_service_is_not_reclassified_as_intentionally_stopped(self):
        self.handler.complete_startup()
        self.handler.external_processes.clear()
        self.handler._set_restart_disabled("Source", True)
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")

    def test_recovery_hold_ignores_current_disabled_selection(self):
        self.handler.complete_startup()
        self.configuration["example"]["enabled"] = False
        self.handler.set_recovery_required({"Installation recovery": "Preserve state"})
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "recovery_required")
        self.assertFalse(status["startup_history_dismissible"])

    def test_config_change_during_probe_cannot_publish_the_old_roster(self):
        self.handler.complete_startup()
        previous = copy.deepcopy(self.handler.startup_current_readiness)
        probe = self.handler.get_service_readiness

        def change(name):
            self.replace()
            return probe(name)

        self.handler.get_service_readiness = change
        self.assertFalse(self.handler._refresh_startup_readiness())
        self.assertEqual(self.handler.startup_current_readiness, previous)
        self.assertFalse(
            self.handler._startup_status_view()["current_readiness"]["fresh"]
        )

    def test_shipped_full_defaults_have_a_valid_current_process_catalog(self):
        path = Path(__file__).resolve().parents[1] / "utils/dumb_config.json"
        catalog = readiness_service_catalog(json.loads(path.read_text()))
        self.assertTrue(readiness_roster([], catalog)["roster_verified"])

    def test_unrelated_nested_settings_do_not_create_processes_or_ambiguity(self):
        self.configuration["settings"] = {
            "enabled": True,
            "nested": {"process_name": "Source", "enabled": True},
        }
        self.handler.complete_startup()
        self.assertEqual(
            self.handler.get_startup_status()["expected_services"], ["Source"]
        )

    def test_unavailable_or_empty_configuration_does_not_claim_empty_success(self):
        self.handler.complete_startup()
        self.configuration.clear()
        status = self.handler.get_startup_status()
        self.assertFalse(status["roster_verified"])
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertFalse(status["current_readiness"]["fresh"])

    def verified_stop(self):
        self.handler.external_processes.pop("Source", None)
        process = Mock(pid=12345)
        process.poll.return_value = 0
        self.handler._process_group_alive = Mock(return_value=False)
        self.handler._record_readiness_stopped(
            "Source",
            process,
            process.pid,
            self.handler._readiness_configuration_identity("Source"),
            self.handler._readiness_stop_generation("Source"),
        )
        return process

    def test_verified_intentional_stop_is_inactive_without_changing_enabled(self):
        self.handler.complete_startup()
        self.verified_stop()
        status = self.handler.get_startup_status()
        self.assertTrue(self.configuration["example"]["enabled"])
        self.assertEqual(status["expected_services"], [])
        self.assertEqual(status["inactive_services"]["Source"]["state"], "stopped")
        self.assertEqual(status["current_readiness"]["state"], "ready")

    def test_stop_with_surviving_process_or_group_never_creates_inactive_intent(self):
        self.handler.complete_startup()
        self.handler.external_processes.clear()
        for child_alive, group_alive in ((True, False), (False, True)):
            with self.subTest(child_alive=child_alive, group_alive=group_alive):
                process = Mock(pid=12345)
                process.poll.return_value = None if child_alive else 0
                self.handler._process_group_alive = Mock(return_value=group_alive)
                self.handler._record_readiness_stopped(
                    "Source",
                    process,
                    process.pid,
                    self.handler._readiness_configuration_identity("Source"),
                    self.handler._readiness_stop_generation("Source"),
                )
                status = self.handler.get_startup_status()
                self.assertEqual(status["expected_services"], ["Source"])
                self.assertEqual(status["current_readiness"]["state"], "degraded")

    def test_failed_admitted_setup_clears_old_stop_intent_before_spawn(self):
        self.handler.complete_startup()
        self.verified_stop()
        with self.assertRaisesRegex(RuntimeError, "fixture setup failed"):
            with self.handler.admitted_startup_attempt("Source"):
                self.assertEqual(
                    self.handler.get_startup_status()["expected_services"], ["Source"]
                )
                raise RuntimeError("fixture setup failed")
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")

    def test_temporary_stop_inside_restart_or_update_admission_is_not_inactive(self):
        self.handler.complete_startup()
        with self.handler.admitted_startup_attempt("Source"):
            self.verified_stop()
            self.assertEqual(
                self.handler.get_startup_status()["expected_services"], ["Source"]
            )
        self.assertEqual(
            self.handler.get_startup_status()["expected_services"], ["Source"]
        )

    def test_direct_start_clears_stop_intent_before_any_setup_can_fail(self):
        self.handler.complete_startup()
        self.verified_stop()
        with (
            patch.object(
                self.handler,
                "_reset_healthcheck_state",
                side_effect=RuntimeError("before setup"),
            ),
            self.assertRaisesRegex(RuntimeError, "before setup"),
        ):
            self.handler._start_process_admitted("Source")
        self.assertEqual(
            self.handler.get_startup_status()["expected_services"], ["Source"]
        )

    def test_scoped_configuration_change_invalidates_old_stop_intent(self):
        self.handler.complete_startup()
        self.verified_stop()
        self.configuration["example"]["port"] = 12345
        self.assertEqual(
            self.handler.get_startup_status()["expected_services"], ["Source"]
        )

    def test_reenabled_or_observed_running_service_is_required_again(self):
        self.handler.complete_startup()
        self.verified_stop()
        self.configuration["example"]["enabled"] = False
        self.handler.get_startup_status()
        self.configuration["example"]["enabled"] = True
        self.assertEqual(
            self.handler.get_startup_status()["expected_services"], ["Source"]
        )
        self.verified_stop()
        self.handler.external_processes["Source"] = os.getpid()
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "ready")

    def test_stop_intent_change_during_probe_rejects_the_old_observation(self):
        self.handler.complete_startup()
        previous = copy.deepcopy(self.handler.startup_current_readiness)
        probe = self.handler.get_service_readiness

        def change(name):
            self.verified_stop()
            return probe(name)

        self.handler.get_service_readiness = change
        self.assertFalse(self.handler._refresh_startup_readiness())
        self.assertEqual(self.handler.startup_current_readiness, previous)
        self.assertFalse(
            self.handler._startup_status_view()["current_readiness"]["fresh"]
        )

    def test_real_stop_path_records_intent_only_after_verified_managed_group_closure(
        self,
    ):
        self.handler.complete_startup()
        self.handler.external_processes.clear()
        process = Mock(pid=12345)
        process.poll.return_value = 0
        self.handler.process_names["Source"] = process
        self.handler.processes[process.pid] = {
            "name": "Source",
            "internal_name": "Source",
            "process_obj": process,
        }
        self.handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        self.handler._signal_process_group = Mock(return_value=process.pid)
        self.handler._process_group_alive = Mock(return_value=False)
        self.handler._update_running_processes_file = Mock()
        with patch(
            "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
        ):
            self.assertIsNone(
                self.handler.stop_process("Source", readiness_intent=True)
            )
        status = self.handler.get_startup_status()
        self.assertEqual(status["inactive_services"]["Source"]["state"], "stopped")
        self.assertEqual(status["current_readiness"]["state"], "ready")

    def test_managed_embedded_and_suppressed_components_are_not_required_twice(self):
        self.configuration.update(
            {
                "cli_battery": {"enabled": True, "process_name": "Battery"},
                "rclone": {
                    "instances": {"Mount": {"enabled": True, "process_name": "Mount"}}
                },
            }
        )
        with (
            patch("utils.processes.cli_battery_is_embedded", return_value=True),
            patch("utils.processes.suppress_rclone", return_value=True),
        ):
            status = self.handler.complete_startup()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["inactive_services"]["Battery"]["state"], "managed")
        self.assertEqual(status["inactive_services"]["Mount"]["state"], "managed")

    def test_ambiguous_or_invalid_enabled_catalog_stays_unknown(self):
        self.handler.complete_startup()
        for row in (
            {"enabled": True, "process_name": "So urce"},
            {"enabled": "false", "process_name": "Other"},
        ):
            with self.subTest(row=row):
                self.configuration["invalid"] = row
                status = self.handler.get_startup_status()
                self.assertFalse(status["roster_verified"])
                self.assertEqual(status["current_readiness"]["state"], "unknown")

    def test_newer_failed_start_during_physical_stop_invalidates_the_begin_token(self):
        self.handler.complete_startup()
        self.handler.external_processes.clear()
        process = Mock(pid=12345)
        process.poll.return_value = 0
        self.handler.process_names["Source"] = process
        self.handler.processes[process.pid] = {
            "name": "Source",
            "internal_name": "Source",
            "process_obj": process,
        }
        self.handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        self.handler._process_group_alive = Mock(return_value=False)
        self.handler._update_running_processes_file = Mock()

        def resume(*_args, **_kwargs):
            with self.assertRaisesRegex(RuntimeError, "new setup failed"):
                with self.handler.admitted_startup_attempt("Source"):
                    raise RuntimeError("new setup failed")
            return process.pid

        self.handler._signal_process_group = Mock(side_effect=resume)
        with patch(
            "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
        ):
            self.handler.stop_process("Source", readiness_intent=True)
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")

    def test_internal_failed_optimizer_restart_is_not_a_manual_stop(self):
        from utils.rclone_optimizer import RcloneOptimizerError, RcloneOptimizerManager

        self.handler.complete_startup()
        self.handler.external_processes.clear()
        process = Mock(pid=12345)
        process.poll.return_value = 0
        self.handler.process_names["Source"] = process
        self.handler.processes[process.pid] = {
            "name": "Source",
            "internal_name": "Source",
            "process_obj": process,
        }
        self.handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        self.handler._signal_process_group = Mock(return_value=process.pid)
        self.handler._process_group_alive = Mock(return_value=False)
        self.handler._update_running_processes_file = Mock()
        self.handler.start_process = Mock(
            side_effect=AssertionError("Failed mount must not start")
        )
        optimizer = object.__new__(RcloneOptimizerManager)
        optimizer.process_handler = self.handler
        optimizer._mount_path = Mock(return_value=Path("/synthetic/mount"))
        optimizer._unmount = Mock(return_value=False)
        with (
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
            ),
            self.assertRaisesRegex(RcloneOptimizerError, "could not detach"),
        ):
            optimizer._restart_production_mount("Source", {})
        self.handler.start_process.assert_not_called()
        status = self.handler.get_startup_status()
        self.assertEqual(status["expected_services"], ["Source"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")

    def test_delayed_old_stop_cannot_hide_a_newer_failed_start(self):
        self.handler.complete_startup()
        self.handler.external_processes.clear()
        identity = self.handler._readiness_configuration_identity
        self.handler._process_group_alive = Mock(return_value=False)
        process = Mock(pid=12345)
        process.poll.return_value = 0
        for mode in ("direct", "admitted"):
            with self.subTest(mode=mode):
                captured = identity("Source")
                generation = self.handler._readiness_stop_generation("Source")
                entered, release = threading.Event(), threading.Event()

                def pause(name):
                    result = identity(name)
                    entered.set()
                    release.wait(3)
                    return result

                with patch.object(
                    self.handler, "_readiness_configuration_identity", side_effect=pause
                ):
                    worker = threading.Thread(
                        target=self.handler._record_readiness_stopped,
                        args=("Source", process, process.pid, captured, generation),
                    )
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        if mode == "direct":
                            with (
                                patch.object(
                                    self.handler,
                                    "_reset_healthcheck_state",
                                    side_effect=RuntimeError("setup failed"),
                                ),
                                self.assertRaisesRegex(RuntimeError, "setup failed"),
                            ):
                                self.handler._start_process_admitted("Source")
                        else:
                            with self.assertRaisesRegex(RuntimeError, "setup failed"):
                                with self.handler.admitted_startup_attempt("Source"):
                                    raise RuntimeError("setup failed")
                    finally:
                        release.set()
                        worker.join(4)
                self.assertFalse(worker.is_alive())
                status = self.handler.get_startup_status()
                self.assertEqual(status["expected_services"], ["Source"])
                self.assertEqual(status["current_readiness"]["state"], "degraded")


if __name__ == "__main__":
    unittest.main()
