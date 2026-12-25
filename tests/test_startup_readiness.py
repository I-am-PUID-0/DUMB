import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import healthcheck
from utils.processes import ProcessHandler
from utils.service_health import ServiceHealthMonitor
from utils.startup_readiness import (
    STARTUP_READINESS_FAILURE_KEY,
    STARTUP_READINESS_UNVERIFIED_REASON,
    current_readiness_state,
    snapshot_is_fresh,
    startup_failure_fingerprint,
)


class CurrentStartupReadinessTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.configuration = {"example": {"enabled": True, "process_name": "Example"}}

        def find(name):
            return next(
                (
                    (key, None)
                    for key, row in self.configuration.items()
                    if row["process_name"] == name
                ),
                (None, None),
            )

        self.enterContext(
            patch(
                "utils.processes.CONFIG_MANAGER",
                SimpleNamespace(
                    config=self.configuration,
                    get=lambda key, default=None: self.configuration.get(key, default),
                    find_key_for_process=find,
                    get_instance=lambda _instance, key: self.configuration.get(key),
                ),
            )
        )
        self.handler = object.__new__(ProcessHandler)
        with patch.object(ProcessHandler, "_write_startup_state"):
            self.handler.init_attributes(Mock())
        self.handler.startup_state_path = str(Path(self.scratch.name) / "startup.json")
        self.handler.set_startup_expected_services(["Example"])
        self.handler.external_processes["Example"] = os.getpid()
        self.handler.get_process_health = Mock(
            return_value={
                "status": "healthy",
                "reason": None,
                "details": {"probe": "fixture"},
            }
        )

    def test_recovered_snapshot_preserves_boot_outcome_and_history(self):
        status = self.handler.complete_startup({"Example": "Original launch failed"})
        self.assertEqual(status["phase"], "degraded")
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertTrue(status["current_readiness"]["fresh"])
        self.assertTrue(status["startup_history_dismissible"])
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertEqual(saved["failures"], {"Example": "Original launch failed"})
        self.assertEqual(saved["phase"], "degraded")
        self.assertEqual(saved["current_readiness"]["startup_id"], saved["startup_id"])
        self.assertEqual(
            saved["current_readiness"]["services"]["Example"]["pid"], os.getpid()
        )

    def test_published_native_evidence_controls_real_health_consumer(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        for native_status, exit_code in (("healthy", 0), ("unhealthy", 1)):
            with self.subTest(native_status=native_status):
                self.handler.get_process_health.return_value["status"] = native_status
                self.handler.get_startup_status()
                saved = json.loads(Path(self.handler.startup_state_path).read_text())
                with (
                    patch.object(healthcheck, "load_startup_state", return_value=saved),
                    patch.object(
                        healthcheck,
                        "load_running_processes",
                        return_value={"Example": os.getpid()},
                    ),
                    patch.object(healthcheck, "_get_process_config", return_value=None),
                    patch("builtins.print"),
                    self.assertRaises(SystemExit) as result,
                ):
                    healthcheck.main()
                self.assertEqual(result.exception.code, exit_code)
                self.assertEqual(
                    saved["failures"], {"Example": "Original launch failed"}
                )

    def test_pid_reuse_during_native_probe_cannot_publish_ready_proof(self):
        with patch("utils.processes.psutil.Process") as process:
            process.return_value.create_time.side_effect = [100.0, 200.0]
            status = self.handler.complete_startup(
                {"Example": "Original launch failed"}
            )
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertFalse(status["startup_history_dismissible"])

    def test_multiple_native_probes_progress_concurrently(self):
        names = ["Example", "Second", "Third"]
        for name in names:
            self.configuration[name] = {"enabled": True, "process_name": name}
        self.configuration.pop("example")
        self.handler.set_startup_expected_services(names)
        for name in names:
            self.handler.external_processes[name] = os.getpid()
        rendezvous = threading.Barrier(len(names), timeout=3)
        original = self.handler.get_service_readiness

        def probe(name):
            rendezvous.wait()
            return original(name)

        self.handler.get_service_readiness = probe
        status = self.handler.complete_startup({"Example": "Original launch failed"})
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertTrue(status["current_readiness"]["fresh"])

    def test_overlong_collection_is_not_relabelled_as_fresh_at_completion(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        started = time.time()
        with patch("utils.processes.time.time", return_value=started):
            self.handler._refresh_startup_readiness()
        with patch("utils.processes.time.time", return_value=started + 31):
            status = self.handler._startup_status_view()
        self.assertEqual(self.handler.startup_current_readiness["checked_at"], started)
        self.assertIsNone(status["current_readiness"]["checked_at"])
        self.assertFalse(status["current_readiness"]["fresh"])
        self.assertFalse(status["startup_history_dismissible"])

    def test_mixed_pending_scan_preserves_same_process_proof_and_failure(self):
        self.configuration["other"] = {"enabled": True, "process_name": "Other"}
        self.handler.set_startup_expected_services(["Example", "Other"])
        self.handler.external_processes["Other"] = os.getpid()
        self.handler.complete_startup({"Example": "Original launch failed"})
        previous_identity = copy.deepcopy(
            self.handler.startup_current_readiness["services"]["Example"]
        )
        previous_details = copy.deepcopy(
            self.handler.startup_current_services["Example"]
        )
        self.handler.get_service_readiness = Mock(
            side_effect=lambda name: (
                {
                    "state": "starting",
                    "reason": "Application health probe is still running.",
                    "health_details": {"probe": "application", "pending": True},
                }
                if name == "Example"
                else {"state": "failed", "reason": "Confirmed probe failure."}
            )
        )

        self.assertTrue(self.handler._refresh_startup_readiness())
        status = self.handler._startup_status_view()
        current = self.handler.startup_current_readiness
        self.assertTrue(status["current_readiness"]["fresh"])
        self.assertEqual(status["current_readiness"]["state"], "degraded")
        self.assertEqual(current["services"]["Example"], previous_identity)
        self.assertTrue(status["services"]["Example"]["health_details"]["pending"])
        self.assertEqual(
            status["services"]["Example"]["state"], previous_details["state"]
        )
        self.assertEqual(status["services"]["Other"]["state"], "failed")
        self.assertFalse(status["startup_history_dismissible"])
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertEqual(saved["current_readiness"]["state"], "degraded")
        self.assertEqual(
            saved["current_readiness"]["services"]["Example"], previous_identity
        )
        self.assertEqual(
            saved["current_readiness"]["services"]["Other"]["state"], "failed"
        )

    def test_pending_probe_preserves_fresh_same_process_startup_proof(self):
        self.handler.complete_startup({})
        previous_identity = copy.deepcopy(
            self.handler.startup_current_readiness["services"]["Example"]
        )
        self.handler.get_service_readiness = Mock(
            return_value={
                "state": "starting",
                "reason": "Application health probe is still running.",
                "health_details": {"probe": "application", "pending": True},
            }
        )

        self.assertTrue(self.handler._refresh_startup_readiness())
        status = self.handler._startup_status_view()

        self.assertTrue(status["current_readiness"]["fresh"])
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertEqual(
            self.handler.startup_current_readiness["services"]["Example"],
            previous_identity,
        )
        self.assertTrue(status["services"]["Example"]["health_details"]["pending"])

    def test_status_view_expires_only_stale_retained_service_row(self):
        self.configuration["other"] = {"enabled": True, "process_name": "Other"}
        self.handler.set_startup_expected_services(["Example", "Other"])
        self.handler.external_processes["Other"] = os.getpid()
        started = time.time()
        with patch("utils.processes.time.time", return_value=started):
            self.handler.complete_startup({"Example": "Original launch failed"})

        self.handler.get_service_readiness = Mock(
            side_effect=lambda name: (
                {
                    "state": "starting",
                    "reason": "Application health probe is still running.",
                    "health_details": {"probe": "application", "pending": True},
                }
                if name == "Example"
                else {
                    "state": "ready",
                    "reason": None,
                    "health_details": {"probe": "application"},
                }
            )
        )
        with patch("utils.processes.time.time", return_value=started + 29):
            self.assertTrue(self.handler._refresh_startup_readiness())
        with patch("utils.processes.time.time", return_value=started + 31):
            status = self.handler._startup_status_view()

        self.assertFalse(status["current_readiness"]["fresh"])
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertEqual(status["services"]["Example"]["state"], "pending")
        self.assertEqual(status["services"]["Other"]["state"], "ready")
        self.assertFalse(status["startup_history_dismissible"])

    def test_status_view_keeps_fresh_service_when_aggregate_timestamp_expires(self):
        started = time.time()
        with patch("utils.processes.time.time", return_value=started):
            self.handler.complete_startup({})

        current = self.handler.startup_current_readiness
        current["checked_at"] = started - 31
        with patch("utils.processes.time.time", return_value=started + 1):
            status = self.handler._startup_status_view()

        self.assertFalse(status["current_readiness"]["fresh"])
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertEqual(status["services"]["Example"]["state"], "ready")
        self.assertFalse(status["startup_history_dismissible"])

    def test_startup_stabilization_waits_for_retained_pending_probe(self):
        pending = {
            "failures": {},
            "services": {
                "Example": {
                    "state": "ready",
                    "reason": "Application health probe is still running.",
                    "health_details": {"probe": "application", "pending": True},
                }
            },
            "current_readiness": {"state": "unknown", "fresh": True},
        }
        ready = {
            "failures": {},
            "services": {
                "Example": {
                    "state": "ready",
                    "reason": None,
                    "health_details": {"probe": "application", "pending": False},
                }
            },
            "current_readiness": {"state": "ready", "fresh": True},
        }
        self.handler.get_startup_status = Mock(side_effect=[pending, pending, ready])

        with patch("utils.processes.time.sleep"):
            result = self.handler.wait_for_startup_readiness(
                timeout_seconds=1,
                poll_interval_seconds=0.1,
                stabilization_seconds=0,
            )

        self.assertEqual(result, {})
        self.assertEqual(self.handler.get_startup_status.call_count, 3)

    def test_startup_stabilization_restarts_after_pending_probe(self):
        ready = {
            "failures": {},
            "services": {
                "Example": {
                    "state": "ready",
                    "reason": None,
                    "health_details": {"probe": "application", "pending": False},
                }
            },
            "current_readiness": {"state": "ready", "fresh": True},
        }
        pending = {
            "failures": {},
            "services": {
                "Example": {
                    "state": "ready",
                    "reason": "Application health probe is still running.",
                    "health_details": {"probe": "application", "pending": True},
                }
            },
            "current_readiness": {"state": "unknown", "fresh": True},
        }
        self.handler.get_startup_status = Mock(
            side_effect=[ready, pending, pending, ready, ready, ready]
        )
        clock = [100.0]

        def advance(seconds):
            clock[0] += seconds

        with (
            patch("utils.processes.time.monotonic", side_effect=lambda: clock[0]),
            patch("utils.processes.time.sleep", side_effect=advance),
        ):
            result = self.handler.wait_for_startup_readiness(
                timeout_seconds=20,
                poll_interval_seconds=1,
                stabilization_seconds=2,
            )

        self.assertEqual(result, {})
        self.assertEqual(self.handler.get_startup_status.call_count, 6)

    def test_startup_stabilization_waits_for_unknown_aggregate_readiness(self):
        unknown = {
            "failures": {},
            "services": {
                "Example": {
                    "state": "ready",
                    "reason": None,
                    "health_details": {"probe": "application", "pending": False},
                }
            },
            "current_readiness": {"state": "unknown", "fresh": True},
        }
        ready = {
            "failures": {},
            "services": {
                "Example": {
                    "state": "ready",
                    "reason": None,
                    "health_details": {"probe": "application", "pending": False},
                }
            },
            "current_readiness": {"state": "ready", "fresh": True},
        }
        self.handler.get_startup_status = Mock(
            side_effect=[ready, unknown, ready, ready]
        )
        clock = [100.0]

        def advance(seconds):
            clock[0] += seconds

        with (
            patch("utils.processes.time.monotonic", side_effect=lambda: clock[0]),
            patch("utils.processes.time.sleep", side_effect=advance),
        ):
            result = self.handler.wait_for_startup_readiness(
                timeout_seconds=20,
                poll_interval_seconds=1,
                stabilization_seconds=1,
            )

        self.assertEqual(result, {})
        self.assertEqual(self.handler.get_startup_status.call_count, 4)

    def test_pending_without_prior_proof_is_not_fresh_and_keeps_other_failure_visible(
        self,
    ):
        self.configuration["other"] = {"enabled": True, "process_name": "Other"}
        self.handler.set_startup_expected_services(["Example", "Other"])
        self.handler.external_processes["Other"] = os.getpid()
        self.handler.complete_startup({"Example": "Original launch failed"})
        self.handler.startup_current_readiness = None
        self.handler.startup_current_services = {}
        self.handler.get_service_readiness = Mock(
            side_effect=lambda name: (
                {
                    "state": "starting",
                    "reason": "Application health probe is still running.",
                    "health_details": {"probe": "application", "pending": True},
                }
                if name == "Example"
                else {"state": "failed", "reason": "Confirmed probe failure."}
            )
        )

        self.assertTrue(self.handler._refresh_startup_readiness())
        status = self.handler._startup_status_view()
        current = self.handler.startup_current_readiness
        self.assertFalse(status["current_readiness"]["fresh"])
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertNotIn("Example", current["services"])
        self.assertIn("Other", current["services"])
        self.assertTrue(status["services"]["Example"]["health_details"]["pending"])
        self.assertEqual(status["services"]["Other"]["state"], "failed")
        self.assertFalse(status["startup_history_dismissible"])

    def test_pending_after_same_pid_reuse_does_not_keep_old_proof(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        previous_identity = self.handler.startup_current_readiness["services"][
            "Example"
        ]
        self.handler.get_service_readiness = Mock(
            return_value={
                "state": "starting",
                "reason": "Application health probe is still running.",
                "health_details": {"probe": "application", "pending": True},
            }
        )
        with patch("utils.processes.psutil.Process") as process:
            process.return_value.create_time.return_value = (
                previous_identity["process_created_at"] + 100
            )
            self.assertTrue(self.handler._refresh_startup_readiness())

        status = self.handler._startup_status_view()
        self.assertFalse(status["current_readiness"]["fresh"])
        self.assertNotIn("Example", self.handler.startup_current_readiness["services"])
        self.assertTrue(status["services"]["Example"]["health_details"]["pending"])
        self.assertFalse(status["startup_history_dismissible"])

    def test_reentrant_new_lifecycle_snapshot_wins_over_outer_file_write(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        original_fsync = os.fsync
        reentered = False

        def fsync(fd):
            nonlocal reentered
            original_fsync(fd)
            if not reentered:
                reentered = True
                self.handler.set_startup_phase("shutting_down")

        with patch("utils.processes.os.fsync", side_effect=fsync):
            self.handler._write_startup_state()
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertEqual(saved["phase"], "shutting_down")
        self.assertIsNone(saved["current_readiness"])
        self.assertEqual(list(Path(self.scratch.name).glob(".startup-*")), [])

    def test_new_failure_and_recovery_get_a_new_presentation_identity(self):
        first = self.handler.complete_startup({"Example": "Original launch failed"})
        self.handler.get_process_health.return_value["status"] = "unhealthy"
        failed = self.handler.get_startup_status()
        self.assertFalse(failed["startup_history_dismissible"])
        self.handler.get_process_health.return_value["status"] = "healthy"
        recovered = self.handler.get_startup_status()
        self.assertTrue(recovered["startup_history_dismissible"])
        self.assertNotEqual(
            first["startup_history_subject"], recovered["startup_history_subject"]
        )
        self.assertEqual(first["failures"], recovered["failures"])

    def test_repeated_same_failure_invalidates_the_old_proof_and_subject(self):
        first = self.handler.complete_startup({"Example": "Original launch failed"})
        self.handler.record_startup_failure("Example", "Original launch failed")
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertIsNone(saved["current_readiness"])
        second = self.handler.get_startup_status()
        self.assertNotEqual(
            first["startup_history_subject"], second["startup_history_subject"]
        )

    def test_unknown_controller_failure_is_not_recovered_by_ready_services(self):
        status = self.handler.complete_startup({"DUMB": "Orchestration failed"})
        self.assertEqual(status["current_readiness"]["state"], "degraded")
        self.assertFalse(status["startup_history_dismissible"])

    def test_late_probe_does_not_overwrite_a_new_recovery_hold(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        entered, release = threading.Event(), threading.Event()
        original = self.handler.get_service_readiness

        def probe(name):
            entered.set()
            release.wait(3)
            return original(name)

        result = []
        self.handler.get_service_readiness = probe
        worker = threading.Thread(
            target=lambda: result.append(self.handler._refresh_startup_readiness())
        )
        worker.start()
        self.addCleanup(lambda: (release.set(), worker.join(4)))
        self.assertTrue(entered.wait(2))
        self.handler.set_recovery_required({"Installation recovery": "Preserve data"})
        release.set()
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [False])
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertEqual(saved["phase"], "recovery_required")
        self.assertFalse(
            self.handler._startup_status_view()["startup_history_dismissible"]
        )

    def test_recheck_is_nonblocking_coalesced_and_uses_fresh_probes_only(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        entered, release = threading.Event(), threading.Event()
        original = self.handler._refresh_startup_readiness
        self.handler.get_process_health.reset_mock()
        self.handler.start_process = Mock(
            side_effect=AssertionError("No service starts")
        )
        self.handler.restart_process = Mock(
            side_effect=AssertionError("No service restarts")
        )

        def refresh(**kwargs):
            entered.set()
            release.wait(3)
            return original(**kwargs)

        self.handler._refresh_startup_readiness = refresh
        self.addCleanup(release.set)
        result = self.handler.recheck_startup_readiness(self.handler.startup_id)
        self.assertEqual(result["recheck"]["state"], "running")
        self.assertTrue(entered.wait(2))
        second = self.handler.recheck_startup_readiness(self.handler.startup_id)
        self.assertEqual(result["recheck"]["id"], second["recheck"]["id"])
        release.set()
        deadline = time.monotonic() + 4
        while (
            self.handler._startup_status_view()["recheck"]["state"] == "running"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        done = self.handler._startup_status_view()
        self.assertEqual(done["recheck"]["state"], "complete")
        self.handler.get_process_health.assert_called_once_with(
            "Example", os.getpid(), force_probe=True
        )
        self.handler.start_process.assert_not_called()
        self.handler.restart_process.assert_not_called()

    def test_pending_fresh_recheck_is_reported_as_retryable_not_startup_change(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        previous = copy.deepcopy(self.handler.startup_current_readiness)
        self.handler.get_service_readiness = Mock(
            return_value={
                "state": "starting",
                "reason": "Application health probe is still running.",
                "health_details": {"probe": "application", "pending": True},
            }
        )

        result = self.handler.recheck_startup_readiness(self.handler.startup_id)
        deadline = time.monotonic() + 4
        while (
            self.handler._startup_status_view()["recheck"]["state"] == "running"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

        status = self.handler._startup_status_view()
        self.assertEqual(status["recheck"]["state"], "error")
        self.assertIn("still running", status["recheck"]["error"])
        self.assertNotIn("Startup changed", status["recheck"]["error"])
        self.assertNotEqual(self.handler.startup_current_readiness, previous)
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertTrue(status["services"]["Example"]["health_details"]["pending"])

    def test_stale_startup_or_recovery_hold_cannot_start_a_recheck(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        with self.assertRaises(ValueError):
            self.handler.recheck_startup_readiness("0" * 64)
        self.handler.set_recovery_required({"Installation recovery": "Preserve data"})
        with self.assertRaises(ValueError):
            self.handler.recheck_startup_readiness(self.handler.startup_id)

    def test_recheck_worker_start_failure_remains_retryable(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        with patch(
            "utils.processes.threading.Thread.start",
            side_effect=RuntimeError("fixture exhaustion"),
        ):
            failed = self.handler.recheck_startup_readiness(self.handler.startup_id)
        self.assertEqual(failed["recheck"]["state"], "error")
        self.assertIsNotNone(failed["recheck"]["completed_at"])
        retried = self.handler.recheck_startup_readiness(self.handler.startup_id)
        self.assertNotEqual(failed["recheck"]["id"], retried["recheck"]["id"])
        deadline = time.monotonic() + 4
        while (
            self.handler._startup_status_view()["recheck"]["state"] == "running"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        self.assertEqual(
            self.handler._startup_status_view()["recheck"]["state"], "complete"
        )

    def test_native_cache_identity_includes_creation_time(self):
        # Exercise the real get_process_health adapter, not the fixture override.
        monitor = Mock()
        monitor.check.return_value = {"status": "healthy", "reason": None}
        self.handler.service_health_monitor = monitor
        with (
            patch.object(
                self.handler,
                "_get_process_context",
                return_value=("example", {"enabled": True}),
            ),
            patch.object(self.handler, "_collect_config_ports", return_value=[]),
        ):
            ProcessHandler.get_process_health(self.handler, "Example", os.getpid())
        identity = monitor.check.call_args.kwargs["process_identity"]
        self.assertEqual(identity[0], os.getpid())
        self.assertGreater(identity[1], 0)

    def test_forced_process_health_requests_a_fresh_application_probe(self):
        monitor = Mock()
        monitor.check.return_value = {"status": "healthy", "reason": None}
        self.handler.service_health_monitor = monitor
        with (
            patch.object(
                self.handler,
                "_get_process_context",
                return_value=("example", {"enabled": True}),
            ),
            patch.object(self.handler, "_collect_config_ports", return_value=[]),
        ):
            ProcessHandler.get_process_health(
                self.handler, "Example", os.getpid(), force_probe=True
            )
        self.assertTrue(monitor.check.call_args.kwargs["force"])

    def test_shared_probe_timeout_does_not_mark_non_silo_application_healthy(self):
        monitor = Mock()
        monitor.check.side_effect = TimeoutError("probe still in flight")
        self.handler.service_health_monitor = monitor
        with (
            patch.object(
                self.handler,
                "_get_process_context",
                return_value=("example", {"enabled": True}),
            ),
            patch.object(self.handler, "_collect_config_ports", return_value=[]),
        ):
            result = ProcessHandler.get_process_health(
                self.handler, "Example", os.getpid()
            )
        self.assertEqual(result["status"], "degraded")
        self.assertFalse(result["healthy"])
        self.assertIn("timed out", result["reason"])
        with patch.object(
            self.handler,
            "get_process_health",
            return_value=result,
        ):
            self.assertEqual(
                ProcessHandler._check_process_health(
                    self.handler, "Example", os.getpid()
                ),
                (False, result["reason"], False),
            )

    def test_service_readiness_rejects_explicitly_unhealthy_degraded_result(self):
        cases = (
            ({"status": "degraded", "healthy": False}, "starting"),
            ({"status": "degraded", "healthy": True}, "ready"),
        )
        for health, expected_state in cases:
            with self.subTest(health=health):
                with (
                    patch.object(
                        self.handler,
                        "_find_process_entry",
                        return_value=(os.getpid(), None),
                    ),
                    patch.object(
                        self.handler,
                        "get_process_health",
                        return_value={**health, "reason": "fixture", "details": {}},
                    ),
                ):
                    result = self.handler.get_service_readiness("Example")
                self.assertEqual(result["state"], expected_state)

    def test_service_readiness_discards_result_when_process_changes_during_probe(self):
        original = Mock()
        original.poll.return_value = None
        replacement = Mock()
        replacement.poll.return_value = None
        self.handler.get_process_health = Mock(
            return_value={"status": "healthy", "reason": None, "details": {}}
        )
        with patch.object(
            self.handler,
            "_find_process_entry",
            side_effect=[(1234, original), (1234, replacement)],
        ):
            result = self.handler.get_service_readiness("Example")

        self.assertEqual(result["state"], "starting")
        self.assertTrue(result["health_details"]["pending"])

    def test_background_checks_refresh_the_file_without_a_browser_request(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        self.handler.get_process_health.return_value["status"] = "unhealthy"
        self.handler.startup_monitor_stop = Mock()
        self.handler.startup_monitor_stop.wait.side_effect = [False, True]
        self.handler.start_startup_readiness_monitor()
        self.handler.startup_monitor_thread.join(4)
        self.assertFalse(self.handler.startup_monitor_thread.is_alive())
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertEqual(saved["phase"], "degraded")
        self.assertEqual(saved["failures"], {"Example": "Original launch failed"})
        self.assertEqual(saved["current_readiness"]["state"], "degraded")

    def test_freshness_binds_phase_expected_services_and_history(self):
        status = self.handler.complete_startup({"Example": "Original launch failed"})
        context = self.handler._startup_context()
        snapshot = status["current_readiness"]
        self.assertTrue(snapshot_is_fresh(snapshot, context, time.time()))
        incomplete = copy.deepcopy(snapshot)
        incomplete["services"].pop("Example")
        self.assertFalse(snapshot_is_fresh(incomplete, context, time.time()))
        stale_service = copy.deepcopy(snapshot)
        stale_service["services"]["Example"]["checked_at"] = time.time() - 31
        self.assertFalse(snapshot_is_fresh(stale_service, context, time.time()))
        for field, value in (
            ("phase", "recovery_required"),
            ("startup_id", "0" * 64),
            ("expected_services", ["Other"]),
            ("failures", {"DUMB": "Unknown"}),
        ):
            changed = copy.deepcopy(context)
            changed[field] = value
            self.assertFalse(snapshot_is_fresh(snapshot, changed, time.time()))
        self.assertEqual(
            snapshot["history_sha256"], startup_failure_fingerprint(context["failures"])
        )
        self.assertEqual(
            current_readiness_state("recovery_required", [], {}, {}),
            "recovery_required",
        )

    def test_aggregate_readiness_failure_clears_after_verified_recovery(self):
        services = {
            "Example": {
                "state": "ready",
                "pid": os.getpid(),
                "process_created_at": 100.0,
            }
        }
        self.assertEqual(
            current_readiness_state(
                "degraded",
                ["Example"],
                {STARTUP_READINESS_FAILURE_KEY: STARTUP_READINESS_UNVERIFIED_REASON},
                services,
            ),
            "ready",
        )
        self.assertEqual(
            current_readiness_state(
                "degraded",
                ["Example"],
                {STARTUP_READINESS_FAILURE_KEY: "Startup orchestration failed."},
                services,
            ),
            "degraded",
        )

    def test_aggregate_readiness_failure_is_dismissible_after_fresh_scan(self):
        failures = {STARTUP_READINESS_FAILURE_KEY: STARTUP_READINESS_UNVERIFIED_REASON}

        status = self.handler.complete_startup(failures)

        self.assertEqual(status["phase"], "degraded")
        self.assertEqual(status["failures"], failures)
        self.assertTrue(status["current_readiness"]["fresh"])
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertTrue(status["startup_history_dismissible"])


class ForcedHealthProbeCacheTests(unittest.TestCase):
    def test_reused_pid_with_different_creation_time_does_not_reuse_native_cache(self):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=60)
        with (
            patch.object(
                monitor,
                "_resolve_probe",
                return_value={"kind": "http", "cache_identity": "fixture"},
            ),
            patch.object(
                monitor,
                "_probe_http",
                side_effect=[{"status": "healthy"}, {"status": "starting"}],
            ) as probe,
        ):
            self.assertEqual(
                monitor.check("example", "Example", {}, (123, 100.0))["status"],
                "healthy",
            )
            self.assertEqual(
                monitor.check("example", "Example", {}, (123, 200.0))["status"],
                "starting",
            )
            self.assertEqual(probe.call_count, 2)

    def test_invalidation_forces_a_new_result_and_discards_old_inflight_cache_write(
        self,
    ):
        monitor = ServiceHealthMonitor()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def probe(*_args):
            index = len(calls)
            calls.append(index)
            if index == 0:
                entered.set()
                release.wait(3)
                return {"status": "unhealthy"}
            return {"status": "healthy"}

        worker = threading.Thread(
            target=lambda: monitor.check("example", "Example", {}, 123)
        )
        with (
            patch.object(
                monitor,
                "_resolve_probe",
                return_value={"kind": "http", "cache_identity": "fixture"},
            ),
            patch.object(monitor, "_probe_http", side_effect=probe),
        ):
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                monitor.invalidate(["Example"])
                self.assertEqual(
                    monitor.check("example", "Example", {}, 123)["status"], "healthy"
                )
                release.set()
                worker.join(4)
                self.assertFalse(worker.is_alive())
                self.assertEqual(
                    monitor.check("example", "Example", {}, 123)["status"], "healthy"
                )
                self.assertEqual(len(calls), 2)
            finally:
                release.set()
                worker.join(4)
