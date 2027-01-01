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

    def test_partial_scan_keeps_display_evidence_without_fresh_aggregate_proof(self):
        names = ["Example", "Second"]
        for name in names:
            self.configuration[name] = {"enabled": True, "process_name": name}
            self.handler.external_processes[name] = os.getpid()
        self.configuration.pop("example")
        self.handler.set_startup_expected_services(names)
        initial = self.handler.complete_startup({"Example": "Original launch failed"})
        self.assertEqual(initial["current_readiness"]["state"], "ready")
        previous_time = initial["current_readiness"]["checked_at"]

        def health(name, _pid):
            if name == "Example":
                return {
                    "status": "starting",
                    "reason": "Health check not yet confirmed",
                    "details": {"pending": True},
                }
            return {"status": "healthy", "reason": None, "details": {}}

        self.handler.get_process_health.side_effect = health
        self.assertFalse(self.handler._refresh_startup_readiness())
        partial = self.handler._startup_status_view()
        self.assertEqual(partial["current_readiness"]["state"], "unknown")
        self.assertFalse(partial["current_readiness"]["fresh"])
        self.assertFalse(partial["current_readiness"]["scan_complete"])
        self.assertFalse(partial["startup_history_dismissible"])
        self.assertEqual(partial["services"]["Example"]["state"], "pending")
        self.assertEqual(
            partial["services"]["Example"]["retained_display"],
            {"state": "ready", "reason": None, "checked_at": previous_time},
        )
        self.assertEqual(partial["services"]["Second"]["state"], "ready")
        saved = json.loads(Path(self.handler.startup_state_path).read_text())
        self.assertFalse(
            snapshot_is_fresh(
                saved["current_readiness"], self.handler._startup_context(), time.time()
            )
        )
        self.assertFalse(self.handler._refresh_startup_readiness())
        self.assertEqual(
            self.handler._startup_status_view()["services"]["Example"][
                "retained_display"
            ]["checked_at"],
            previous_time,
        )
        self.handler.get_process_health.side_effect = None
        self.assertTrue(self.handler._refresh_startup_readiness())
        final = self.handler._startup_status_view()
        self.assertEqual(final["current_readiness"]["state"], "ready")
        self.assertTrue(final["current_readiness"]["fresh"])
        self.assertNotIn("retained_display", final["services"]["Example"])

    def test_partial_scan_never_retains_display_for_a_replaced_process(self):
        self.handler.complete_startup({"Example": "Original launch failed"})
        self.handler.get_process_health.return_value = {
            "status": "starting",
            "reason": "Health check not yet confirmed",
            "details": {"pending": True},
        }
        with patch("utils.processes.psutil.Process") as process:
            process.return_value.create_time.return_value = 200.0
            self.assertFalse(self.handler._refresh_startup_readiness())
        status = self.handler._startup_status_view()
        self.assertEqual(status["current_readiness"]["state"], "unknown")
        self.assertNotIn("retained_display", status["services"]["Example"])

    def test_short_startup_budget_does_not_wait_for_a_held_probe_or_publish_late_proof(
        self,
    ):
        entered, release = threading.Event(), threading.Event()

        def held(_name, **_kwargs):
            entered.set()
            release.wait(3)
            return {"state": "ready", "reason": None}

        self.handler.get_service_readiness = held
        self.addCleanup(release.set)
        begin = time.monotonic()
        failures = self.handler.wait_for_startup_readiness(
            timeout_seconds=0.1, poll_interval_seconds=0.1, stabilization_seconds=0
        )
        self.assertLess(time.monotonic() - begin, 0.75)
        self.assertTrue(entered.is_set())
        self.assertIn("Example", failures)
        self.assertFalse(
            self.handler._startup_status_view()["current_readiness"]["fresh"]
        )
        self.assertFalse(self.handler._refresh_startup_readiness())
        snapshot = self.handler.startup_current_readiness.copy()
        release.set()
        deadline = time.monotonic() + 2
        while (
            self.handler.startup_refresh_lock.locked() and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        self.assertFalse(self.handler.startup_refresh_lock.locked())
        self.assertEqual(self.handler.startup_current_readiness, snapshot)

    def test_forced_recheck_lock_wait_is_bounded(self):
        self.handler.complete_startup({})
        self.handler.startup_refresh_lock.acquire()
        try:
            with patch(
                "utils.processes.CURRENT_READINESS_MAX_AGE_SECONDS", 0.05, create=True
            ):
                result = self.handler.recheck_startup_readiness(self.handler.startup_id)
                # The worker may exhaust its budget before the caller resumes.
                self.assertIn(result["recheck"]["state"], ("running", "error"))
                deadline = time.monotonic() + 0.5
                while (
                    self.handler._startup_status_view()["recheck"]["state"] == "running"
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                self.assertEqual(
                    self.handler._startup_status_view()["recheck"]["state"], "error"
                )
                self.assertTrue(self.handler.startup_refresh_lock.locked())
        finally:
            self.handler.startup_refresh_lock.release()
            deadline = time.monotonic() + 2
            while (
                self.handler._startup_status_view()["recheck"]["state"] == "running"
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)

    def test_late_ready_service_can_recover_after_missing_stabilization(self):
        handler = self.handler
        handler.set_startup_phase("stabilizing")
        now = [0.0]

        def observe(*_args, **_kwargs):
            return {"state": "starting" if now[0] < 2 else "ready", "reason": None}

        def advance(seconds):
            now[0] += seconds

        clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time, sleep=advance)
        with (
            patch("utils.processes.time", clock),
            patch.object(handler, "get_service_readiness", side_effect=observe),
        ):
            failures = handler.wait_for_startup_readiness(
                timeout_seconds=3, poll_interval_seconds=1, stabilization_seconds=2
            )
        self.assertEqual(now[0], 3)
        self.assertEqual(set(failures), {"Example"})
        status = handler.complete_startup(failures)
        self.assertEqual(status["phase"], "degraded")
        self.assertEqual(status["current_readiness"]["state"], "ready")
        self.assertTrue(status["startup_history_dismissible"])
        saved = json.loads(Path(handler.startup_state_path).read_text())
        self.assertEqual(
            healthcheck.verify_recovered_startup(saved, {"Example": os.getpid()}), []
        )

    def test_retired_silo_probe_does_not_mark_new_instance_healthy(self):
        self.handler._get_silo_context = Mock(return_value=("silo", {"enabled": True}))

        def replaced(_name, _pid):
            self.handler.external_processes["Example"] = os.getpid() + 1
            return {"status": "healthy", "reason": None, "details": {}}

        self.handler.get_process_health.side_effect = replaced
        with (
            patch("utils.silo_lifecycle.read_silo_receipt") as receipt,
            patch("utils.silo_lifecycle.mark_silo_healthy") as mark,
        ):
            result = self.handler.get_service_readiness("Example")
        self.assertEqual(result["state"], "pending")
        receipt.assert_not_called()
        mark.assert_not_called()
        self.assertIsNone(self.handler._get_restart_state("Example")["ready_at"])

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
        invalidate = Mock(wraps=self.handler.service_health_monitor.invalidate)
        self.handler.service_health_monitor.invalidate = invalidate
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
        invalidate.assert_called_once_with(["Example"])
        self.handler.start_process.assert_not_called()
        self.handler.restart_process.assert_not_called()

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

    def test_partial_probe_submission_fails_without_waiting_for_active_probe(self):
        self.configuration["second"] = {"enabled": True, "process_name": "Second"}
        self.handler.external_processes["Second"] = os.getpid()
        self.handler.set_startup_expected_services(["Example", "Second"])
        entered, release = threading.Event(), threading.Event()
        failed, finished = threading.Event(), threading.Event()
        starts, results = [], []
        start = threading.Thread.start

        def probe(*_args, **_kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Expected a released probe")
            return {"state": "ready"}

        def launch(thread):
            if thread.name.startswith("startup-readiness-probe"):
                starts.append(thread)
                if len(starts) == 2:
                    self.assertTrue(entered.wait(2))
                    failed.set()
                    raise RuntimeError("simulated resource limit")
            return start(thread)

        def refresh():
            try:
                results.append(
                    self.handler._refresh_startup_readiness(
                        blocking=True, deadline=time.monotonic() + 1
                    )
                )
            finally:
                finished.set()

        with (
            patch.object(
                self.handler, "get_service_readiness", side_effect=probe
            ) as read,
            patch.object(threading.Thread, "start", new=launch),
        ):
            caller = threading.Thread(target=refresh)
            caller.start()
            try:
                self.assertTrue(failed.wait(3))
                self.assertTrue(finished.wait(2))
                self.assertEqual(results, [False])
                self.assertTrue(self.handler.startup_refresh_lock.locked())
                self.assertFalse(self.handler._refresh_startup_readiness())
            finally:
                release.set()
                caller.join(timeout=3)
                for worker in starts:
                    if worker.ident is not None:
                        worker.join(timeout=3)
        self.assertFalse(caller.is_alive())
        self.assertFalse(any(worker.is_alive() for worker in starts))
        read.assert_called_once()
        self.assertIsNone(self.handler.startup_current_readiness)
        self.assertFalse(self.handler.startup_refresh_lock.locked())
        self.assertTrue(self.handler._refresh_startup_readiness())

    def test_probe_cannot_run_without_a_returned_future(self):
        from concurrent.futures import ThreadPoolExecutor

        running = threading.Event()
        submitted = []
        submit = ThreadPoolExecutor.submit

        def fail_after_enqueue(pool, fn, *args, **kwargs):
            def start():
                running.set()
                return fn(*args, **kwargs)

            submitted.append(submit(pool, start))
            self.assertTrue(running.wait(2))
            raise RuntimeError("simulated failure after queue admission")

        with (
            patch.object(ThreadPoolExecutor, "submit", new=fail_after_enqueue),
            patch.object(self.handler, "get_service_readiness") as read,
        ):
            self.assertFalse(
                self.handler._refresh_startup_readiness(deadline=time.monotonic() + 1)
            )
            submitted[0].result(timeout=2)
            read.assert_not_called()
        self.assertFalse(self.handler.startup_refresh_lock.locked())
        self.assertIsNone(self.handler.startup_current_readiness)
        self.assertTrue(self.handler._refresh_startup_readiness())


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
