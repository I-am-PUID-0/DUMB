"""Controller workers tune only an exact registered native process."""

import ast
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import infinidysk_v2_fuse_tuning as tuning
from utils import infinidysk_migration_admission as admission


class Child:
    def __init__(self, pid=12345):
        self.pid, self.returncode = pid, None

    def poll(self):
        return self.returncode


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.child = Child()
        self.handler = SimpleNamespace(
            process_names={"native": self.child}, shutting_down=False, logger=Mock()
        )
        self.service = {
            "enabled": True,
            "runtime_generation": "2",
            "mount_backend": "fuse",
            "process_name": "InfiniDysk",
            "v2_runtime_dir": "/opt/infinidysk-v2",
            "v2_data_dir": "/data/infinidysk-v2",
            "mount_path": "/mnt/debrid/infinidysk",
            "frontend_port": 3000,
            "env": {"DO_NOT_PASS_PRIVATE": "private-fixture"},
        }
        self.manager = SimpleNamespace(
            file_path="/config/dumb_config.json",
            config={"puid": 1000, "pgid": 1000, "infinidysk": self.service},
        )
        self.executor = Mock(return_value={"status": "unchanged"})
        self.coordinator = tuning.FuseTuning(
            self.handler, self.manager, executor=self.executor, root_check=lambda: True
        )
        self.thread = Mock()
        with patch.object(tuning.threading, "Thread", return_value=self.thread):
            self.assertTrue(
                self.coordinator.schedule("native", "InfiniDysk", self.child)
            )
        self.record = self.coordinator.record
        for target, result in (
            ("utils.infinidysk_v2_fuse_tuning._blocked", False),
            ("utils.infinidysk_v2_update.native_update_state", None),
            ("utils.infinidysk_migration_admission._installation_blocked", None),
            (
                "utils.infinidysk_migration_admission.infinidysk_namespace_migration_active",
                False,
            ),
            ("utils.infinidysk_migration_admission.infinidysk_v2_jobs_active", False),
        ):
            active = patch(target, return_value=result)
            active.start()
            self.addCleanup(active.stop)
        active = patch.dict(admission._EXTERNAL_MUTATIONS, {}, clear=True)
        active.start()
        self.addCleanup(active.stop)
        self.addCleanup(self.coordinator.cancel)

    def test_singleflight_and_replacement_cancel_exact_old_generation(self):
        self.thread.start.assert_called_once()
        self.assertFalse(self.coordinator.schedule("native", "InfiniDysk", self.child))
        other = Child(54321)
        self.handler.process_names["native"] = other
        with patch.object(tuning.threading, "Thread", return_value=Mock()):
            self.assertTrue(self.coordinator.schedule("native", "InfiniDysk", other))
        self.assertTrue(self.record["cancel"].is_set())
        self.assertFalse(self.coordinator._current(self.record))
        self.assertIs(self.coordinator.record["process"], other)

    def test_fresh_credential_free_scope_and_no_admission_lock_during_executor(self):
        self.service["frontend_port"] = 3001
        acquired = []

        def execute(specification, cancelled, *, writer=None):
            def observer():
                entered = admission.INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(False)
                acquired.append(entered)
                if entered:
                    admission.INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()

            thread = threading.Thread(target=observer)
            thread.start()
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
            self.assertFalse(admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(False))
            self.assertTrue(admission._EXTERNAL_MUTATIONS)
            self.assertFalse(cancelled())
            self.assertEqual(
                set(specification),
                {
                    "native_pid",
                    "controller_pid",
                    "uid",
                    "gid",
                    "runtime_binary",
                    "data_dir",
                    "mount_path",
                    "port",
                },
            )
            self.assertEqual(specification["port"], 3001)
            self.assertNotIn("private-fixture", json.dumps(specification))
            return {"status": "unchanged"}

        self.coordinator.executor = execute
        self.assertEqual(self.coordinator._attempt(self.record), "unchanged")
        self.assertEqual(acquired, [True])
        self.assertFalse(admission._EXTERNAL_MUTATIONS)
        self.assertTrue(admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(False))
        admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.release()

    def test_contended_locks_return_without_executor_or_reservation(self):
        completed = threading.Event()
        results = []

        def attempt():
            results.append(self.coordinator._attempt(self.record))
            completed.set()

        with admission.INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            worker = threading.Thread(target=attempt)
            worker.start()
            done_while_busy = completed.wait(0.5)
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(done_while_busy)
        self.assertEqual(results, ["deferred"])
        with admission.INFINIDYSK_NATIVE_SETTINGS_LOCK:
            self.assertEqual(self.coordinator._attempt(self.record), "deferred")
        self.executor.assert_not_called()
        self.assertFalse(admission._EXTERNAL_MUTATIONS)

    def test_nonproduction_unprivileged_or_replaced_child_never_executes(self):
        for updates in (
            {"enabled": False},
            {"runtime_generation": "1"},
            {"mount_backend": "rclone"},
            {"process_name": "Different"},
        ):
            original = deepcopy(self.service)
            self.service.update(updates)
            self.assertEqual(self.coordinator._attempt(self.record), "deferred")
            self.service.clear()
            self.service.update(original)
        self.coordinator.root_check = lambda: False
        self.assertEqual(self.coordinator._attempt(self.record), "deferred")
        self.coordinator.root_check = lambda: True
        self.handler.process_names["native"] = Child()
        self.assertEqual(self.coordinator._attempt(self.record), "deferred")
        self.executor.assert_not_called()

    def test_configuration_change_cancels_inflight_scope_without_native_mutation(self):
        def execute(_specification, cancelled, *, writer=None):
            self.assertFalse(cancelled())
            self.service["mount_path"] = "/mnt/debrid/replaced"
            self.assertTrue(cancelled())
            return {"status": "skipped"}

        self.coordinator.executor = execute
        self.assertEqual(self.coordinator._attempt(self.record), "skipped")
        self.assertFalse(admission._EXTERNAL_MUTATIONS)
        self.assertIsNone(self.child.poll())

    def test_operation_and_unfinished_runtime_update_exclusions(self):
        with patch.object(tuning, "_blocked", return_value=True):
            self.assertEqual(self.coordinator._attempt(self.record), "deferred")
        with patch(
            "utils.infinidysk_v2_update.native_update_state",
            return_value={"state": "active", "recovery_required": True},
        ):
            self.assertEqual(self.coordinator._attempt(self.record), "deferred")
        self.executor.assert_not_called()
        self.assertFalse(admission._EXTERNAL_MUTATIONS)

    def test_exception_releases_native_lock_before_reservation_cleanup(self):
        self.executor.side_effect = ValueError("private-fixture-error")
        original = admission.release_infinidysk_external_mutation
        observed = []

        def release(token):
            entered = admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(False)
            observed.append(entered)
            if entered:
                admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.release()
            original(token)

        with patch.object(
            admission, "release_infinidysk_external_mutation", side_effect=release
        ):
            with self.assertRaises(ValueError):
                self.coordinator._attempt(self.record)
        self.assertEqual(observed, [True])
        self.assertFalse(admission._EXTERNAL_MUTATIONS)

    def test_uncertain_helper_termination_retains_lease(self):
        self.coordinator.executor = Mock(
            side_effect=tuning.FuseTuningCleanupError("static")
        )
        try:
            with self.assertRaises(tuning.FuseTuningCleanupError):
                self.coordinator._attempt(self.record)
            self.assertTrue(self.record["unsafe_helper"])
            self.assertTrue(admission._EXTERNAL_MUTATIONS)
            self.assertFalse(admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(False))
        finally:
            admission._EXTERNAL_MUTATIONS.clear()
            admission.INFINIDYSK_NATIVE_SETTINGS_LOCK.release()

    def test_cancel_wakes_daemon_without_join_or_native_signal(self):
        entered = threading.Event()

        def execute(_specification, cancelled, *, writer=None):
            self.assertFalse(getattr(admission._V2_CONTEXT, "owners", ()))
            entered.set()
            deadline = time.monotonic() + 2
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(0.005)
            return {"status": "skipped"}

        self.coordinator.executor = execute
        self.handler._native_fuse_tuning = self.coordinator
        with patch.object(tuning, "_FIRST_DELAY", 0.001):
            worker = threading.Thread(target=self.coordinator._run, args=(self.record,))
            with admission.v2_migration_owner("major"):
                worker.start()
            try:
                self.assertTrue(entered.wait(1))
                tuning.cancel_fuse_tuning(self.handler, "InfiniDysk")
            finally:
                self.coordinator.cancel()
                worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(admission._EXTERNAL_MUTATIONS)
        self.assertIsNone(self.child.poll())
        self.handler.shutting_down = True
        self.assertFalse(self.coordinator._current(self.record))

    def test_stop_reaps_writer_while_api_holds_admission_without_waiting_for_worker(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "helper.py"
            path.write_text(
                "import json,sys,time\njson.load(sys.stdin)\ntime.sleep(60)\n"
            )

            def execute(specification, cancelled, *, writer):
                return tuning.run_helper(
                    specification, cancelled, writer=writer, helper_path=path
                )

            self.coordinator.executor = execute
            failures = []

            def attempt():
                try:
                    self.coordinator._attempt(self.record)
                except tuning.FuseTuningError as error:
                    failures.append(type(error).__name__)

            worker = threading.Thread(target=attempt)
            worker.start()
            process = None
            try:
                deadline = time.monotonic() + 2
                while process is None and time.monotonic() < deadline:
                    with self.record["writer"].lock:
                        process = self.record["writer"].process
                    time.sleep(0.005)
                self.assertIsNotNone(process)
                with admission.INFINIDYSK_MIGRATION_ADMISSION_LOCK:
                    started = time.monotonic()
                    self.assertTrue(self.coordinator.cancel("InfiniDysk"))
                    self.assertLess(time.monotonic() - started, 2)
                    self.assertIsNotNone(process.poll())
                    self.assertIsNone(self.record["writer"].process)
                    self.assertIsNone(self.child.poll())
            finally:
                self.coordinator.cancel()
                worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
            self.assertFalse(admission._EXTERNAL_MUTATIONS)
            self.assertNotIn("FuseTuningCleanupError", failures)

    def test_concurrent_writer_drains_share_one_helper_reap(self):
        writer = tuning._HelperWriter()
        process = writer.launch(
            lambda: subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            ),
            lambda: False,
        )
        self.assertIsNotNone(process)
        ready = threading.Barrier(3)
        results = []

        def drain():
            ready.wait(timeout=2)
            results.append(writer.cancel_and_drain())

        workers = [threading.Thread(target=drain) for _ in range(2)]
        try:
            for worker in workers:
                worker.start()
            ready.wait(timeout=2)
            for worker in workers:
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())
            self.assertEqual([True, True], sorted(results))
            self.assertIsNotNone(process.poll())
            self.assertIsNone(writer.process)
        finally:
            for worker in workers:
                worker.join(timeout=1)
            if process.poll() is None:
                tuning._kill_helper_group(process)
            process.communicate(timeout=2)

    def test_stopped_launch_fence_never_creates_a_new_helper(self):
        writer = tuning._HelperWriter()
        self.assertTrue(writer.cancel_and_drain())
        launch = Mock()
        self.assertIsNone(writer.launch(launch, lambda: False))
        launch.assert_not_called()

    def test_applied_readback_logs_once_without_unchanged_tick_spam(self):
        values = {
            "read_ahead_kb": 5000,
            "max_background": 64,
            "congestion_threshold": 48,
        }
        calls = []

        def attempt(record):
            calls.append(True)
            record["last_result"] = {"status": "applied", "values": values}
            if len(calls) == 3:
                record["cancel"].set()
            return "applied" if len(calls) < 3 else "unchanged"

        with (
            patch.object(tuning, "_FIRST_DELAY", 0),
            patch.object(tuning, "_PERIOD", 0),
            patch.object(self.coordinator, "_attempt", side_effect=attempt),
        ):
            self.coordinator._run(self.record)
        self.handler.logger.info.assert_called_once()
        self.assertEqual(self.handler.logger.info.call_args.args[1:], (5000, 64, 48))

    def test_identity_cancel_cannot_miss_first_schedule_publication(self):
        gap, resume = threading.Event(), threading.Event()
        coordinator = tuning.FuseTuning(
            self.handler, self.manager, executor=self.executor, root_check=lambda: True
        )
        underlying = threading.Lock()

        class GateLock:
            def __enter__(self):
                underlying.acquire()

            def __exit__(self, *_args):
                underlying.release()
                if threading.current_thread().name == "first-schedule":
                    gap.set()
                    if not resume.wait(2):
                        raise RuntimeError("fixture first-schedule barrier expired")

        coordinator.lock = GateLock()
        schedules, cancellations = [], []
        scheduler = threading.Thread(
            target=lambda: schedules.append(
                coordinator.schedule("native", "InfiniDysk", self.child)
            ),
            name="first-schedule",
        )
        stopper = threading.Thread(
            target=lambda: cancellations.append(
                coordinator.cancel("InfiniDysk", expected_process=self.child)
            )
        )
        with patch.object(tuning.threading, "Thread") as constructor:
            scheduler.start()
            try:
                self.assertTrue(gap.wait(1))
                stopper.start()
                stopper.join(timeout=1)
                self.assertFalse(stopper.is_alive())
            finally:
                resume.set()
                scheduler.join(timeout=2)
        self.assertFalse(scheduler.is_alive())
        self.assertEqual(schedules, [True])
        self.assertEqual(cancellations, [True])
        self.assertIsNotNone(coordinator.record)
        self.assertTrue(coordinator.record["cancel"].is_set())
        self.assertFalse(coordinator._current(coordinator.record))
        constructor.assert_called_once()

    def test_identity_cancel_invalidates_replacement_schedule_while_old_writer_drains(
        self,
    ):
        draining, resume_drain = threading.Event(), threading.Event()
        replacement = Child(54321)
        self.handler.process_names["native"] = replacement
        old_record = self.record
        original_drain = old_record["writer"].cancel_and_drain

        def gated_drain():
            if threading.current_thread().name == "replacement-schedule":
                draining.set()
                if not resume_drain.wait(2):
                    return False
                return True
            return original_drain()

        old_record["writer"].cancel_and_drain = gated_drain
        schedules = []
        scheduler = threading.Thread(
            target=lambda: schedules.append(
                self.coordinator.schedule("native", "InfiniDysk", replacement)
            ),
            name="replacement-schedule",
        )
        with patch.object(tuning.threading, "Thread") as constructor:
            scheduler.start()
            try:
                self.assertTrue(draining.wait(1))
                self.assertIs(self.coordinator.pending_schedule["process"], replacement)
                self.assertTrue(
                    self.coordinator.cancel("InfiniDysk", expected_process=replacement)
                )
            finally:
                resume_drain.set()
                scheduler.join(timeout=2)

        self.assertFalse(scheduler.is_alive())
        self.assertEqual(schedules, [False])
        self.assertIsNone(self.coordinator.pending_schedule)
        self.assertIs(self.coordinator.record, old_record)
        self.assertTrue(old_record["cancel"].is_set())
        constructor.assert_not_called()

    def test_shutdown_intent_prevents_new_schedule_record(self):
        self.handler.shutting_down = True
        coordinator = tuning.FuseTuning(
            self.handler, self.manager, executor=self.executor, root_check=lambda: True
        )
        with patch.object(tuning.threading, "Thread") as constructor:
            self.assertFalse(coordinator.schedule("native", "InfiniDysk", self.child))
        self.assertIsNone(coordinator.record)
        constructor.assert_not_called()

    def test_warning_is_static_and_rate_limited(self):
        with patch.object(tuning.time, "monotonic", side_effect=[1, 2, 400]):
            for _ in range(3):
                self.coordinator._warn(self.record)
        self.assertEqual(self.handler.logger.warning.call_count, 2)
        self.assertNotIn("private", str(self.handler.logger.warning.call_args_list))


class ExclusionTests(unittest.TestCase):
    def test_every_operation_predicate_blocks(self):
        names = (
            "infinidysk_external_mutation_active",
            "infinidysk_major_recovery_pending",
            "infinidysk_namespace_migration_active",
            "infinidysk_namespace_recovery_pending",
            "infinidysk_postgres_migration_active",
            "infinidysk_postgres_recovery_pending",
            "infinidysk_v2_jobs_active",
            "infinidysk_v2_recovery_pending",
        )
        active = [patch.object(admission, name, return_value=False) for name in names]
        with patch(
            "utils.arr_postgres_migration.POSTGRES_MIGRATION_MANAGER.has_namespace_conflicting_job",
            return_value=False,
        ) as postgres:
            for item in active:
                item.start()
            try:
                self.assertFalse(tuning._blocked())
                for name in names:
                    with (
                        self.subTest(name=name),
                        patch.object(admission, name, return_value=True),
                    ):
                        self.assertTrue(tuning._blocked())
                postgres.return_value = True
                self.assertTrue(tuning._blocked())
            finally:
                for item in reversed(active):
                    item.stop()

    def test_start_hook_only_schedules_and_ignores_other_services(self):
        handler = SimpleNamespace(logger=Mock())
        service = {
            "enabled": True,
            "runtime_generation": "2",
            "mount_backend": "fuse",
            "process_name": "Native",
        }
        with (
            patch.object(tuning.os, "geteuid", return_value=0),
            patch.object(tuning, "FuseTuning") as constructor,
        ):
            constructor.return_value.schedule.return_value = True
            self.assertFalse(
                tuning.schedule_fuse_tuning(
                    handler, "sonarr", service, Child(), "native", Mock()
                )
            )
            constructor.assert_not_called()
            self.assertTrue(
                tuning.schedule_fuse_tuning(
                    handler, "infinidysk", service, Child(), "native", Mock()
                )
            )
            constructor.return_value.schedule.assert_called_once()
        tuning.cancel_fuse_tuning(handler)
        constructor.return_value.cancel.assert_called_once_with(None)

    def test_stop_refuses_native_signal_when_writer_cannot_be_reaped(self):
        from utils.processes import ProcessHandler

        handler = SimpleNamespace(
            shutting_down=False,
            logger=Mock(),
            _signal_process_group=Mock(),
            process_names={},
            process_registry_lock=threading.RLock(),
            subprocess_loggers={},
            _prefixed_name=Mock(return_value="InfiniDysk"),
        )
        with (
            patch("utils.processes.CONFIG_MANAGER") as config,
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch.object(admission, "infinidysk_v2_jobs_active", return_value=False),
            patch.object(
                admission, "infinidysk_v2_recovery_pending", return_value=False
            ),
            patch.object(tuning, "cancel_fuse_tuning", return_value=False),
        ):
            config.find_key_for_process.return_value = ("infinidysk", None)
            result = ProcessHandler.stop_process(handler, "InfiniDysk")
        self.assertFalse(result[0])
        self.assertIn("not signalled", result[1])
        handler._signal_process_group.assert_not_called()

    def test_failed_writer_drain_refuses_shutdown_before_any_stop_unmount_or_exit(self):
        from utils.processes import ProcessHandler

        handler = SimpleNamespace(
            shutting_down=False,
            logger=Mock(),
            _collect_enabled_processes_by_key=Mock(),
            _write_startup_state=Mock(),
            stop_process=Mock(),
            unmount_all=Mock(),
            shutdown_threads=Mock(),
        )

        def refuse_drain(current):
            self.assertTrue(current.shutting_down)
            return False

        with (
            patch.object(tuning, "cancel_fuse_tuning", side_effect=refuse_drain),
            patch("utils.processes.sys.exit") as exit_process,
        ):
            self.assertFalse(ProcessHandler.shutdown(handler))
        self.assertFalse(handler.shutting_down)
        handler._collect_enabled_processes_by_key.assert_not_called()
        handler._write_startup_state.assert_not_called()
        handler.stop_process.assert_not_called()
        handler.unmount_all.assert_not_called()
        handler.shutdown_threads.assert_not_called()
        exit_process.assert_not_called()

    def test_controller_reaper_does_not_steal_unregistered_helper_children(self):
        from utils.processes import ProcessHandler

        handler = SimpleNamespace(
            processes={111: {"name": "native"}},
            process_registry_lock=threading.RLock(),
            logger=Mock(),
        )
        with patch("utils.processes.os.waitpid", return_value=(0, 0)) as wait:
            ProcessHandler.reap_zombies(handler, None, None)
        wait.assert_called_once_with(111, os.WNOHANG)

    def test_lifecycle_hooks_follow_registration_and_precede_stop(self):
        path = Path(__file__).resolve().parents[1] / "utils/processes.py"
        source = path.read_text()
        methods = {
            n.name: n
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.FunctionDef)
        }
        start = ast.get_source_segment(source, methods["_start_process_admitted"])
        self.assertLess(
            start.index("self.process_names[internal_name] = process"),
            start.index("schedule_fuse_tuning("),
        )
        stop = ast.get_source_segment(source, methods["stop_process"])
        self.assertLess(
            stop.index("cancel_fuse_tuning(self, process_name)"),
            stop.index("intentional_pid = None"),
        )
        self.assertIn(
            "cancel_fuse_tuning(self)",
            ast.get_source_segment(source, methods["shutdown"]),
        )


class HelperBoundaryTests(unittest.TestCase):
    def test_only_bounded_typed_status_and_numeric_values_are_accepted(self):
        self.assertEqual(
            tuning._result(b'{"status":"unchanged"}'), {"status": "unchanged"}
        )
        for raw in (
            b"x" * 4097,
            b"null",
            b'{"status":[]}',
            b'{"status":"error"}',
            b'{"status":"applied","secret":"private"}',
            b'{"status":"applied","values":{"x":true}}',
            b'{"status":"applied","values":{"x":NaN}}',
        ):
            with self.subTest(raw=raw[:60]), self.assertRaises(tuning.FuseTuningError):
                tuning._result(raw)

    def test_applied_requires_three_allowlisted_integer_readbacks_and_skipped_reason_is_discarded(
        self,
    ):
        result = {
            "status": "applied",
            "values": {
                "read_ahead_kb": 5000,
                "max_background": 64,
                "congestion_threshold": 48,
            },
        }
        self.assertEqual(tuning._result(json.dumps(result).encode()), result)
        self.assertEqual(
            tuning._result(b'{"status":"skipped","reason":"private-fixture"}'),
            {"status": "skipped"},
        )
        for numbers in (
            {"read_ahead_kb": 5000},
            {"read_ahead_kb": 5000.0, "max_background": 64, "congestion_threshold": 48},
        ):
            result["values"] = numbers
            with self.assertRaises(tuning.FuseTuningError):
                tuning._result(json.dumps(result).encode())

    def helper(self, body):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "helper.py"
        path.write_text(body)
        return path, Path(temporary.name)

    def test_real_helper_has_isolated_python_sanitized_environment_and_success_reap(
        self,
    ):
        path, _root = self.helper("""import json, os, sys
spec=json.load(sys.stdin)
assert sys.flags.isolated and sys.argv[1:] == ['--apply']
assert set(spec) == {'native_pid'}
assert 'FUSE_PRIVATE_FIXTURE' not in os.environ
print(json.dumps({'status':'unchanged'}))
""")
        with patch.dict(os.environ, {"FUSE_PRIVATE_FIXTURE": "private"}):
            result = tuning.run_helper(
                {"native_pid": os.getpid()}, lambda: False, helper_path=path
            )
        self.assertEqual(result, {"status": "unchanged"})

    def test_cancel_kills_only_helper_group_and_terminates_reader(self):
        path, root = self.helper("""import json, subprocess, sys, time
from pathlib import Path
spec=json.load(sys.stdin)
child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
Path(spec['data_dir'],'reader.pid').write_text(str(child.pid))
time.sleep(60)
""")
        cancelled = threading.Event()
        results, helpers, killed = [], [], []
        popen, killpg = subprocess.Popen, os.killpg

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            helpers.append(process)
            return process

        def kill(group, sig):
            killed.append((group, sig))
            return killpg(group, sig)

        def execute():
            results.append(
                tuning.run_helper(
                    {"native_pid": os.getpid(), "data_dir": str(root)},
                    cancelled.is_set,
                    helper_path=path,
                )
            )

        with (
            patch.object(tuning.subprocess, "Popen", side_effect=launch),
            patch.object(tuning.os, "killpg", side_effect=kill),
        ):
            worker = threading.Thread(target=execute)
            worker.start()
            try:
                deadline = time.monotonic() + 2
                while (
                    not (root / "reader.pid").exists() and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                self.assertTrue((root / "reader.pid").exists())
            finally:
                cancelled.set()
                worker.join(timeout=3)
                for helper in helpers:
                    if helper.poll() is None:
                        try:
                            killpg(helper.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            # run_helper may already have removed the process
                            # group between poll() and this best-effort cleanup.
                            pass
                        helper.communicate(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results, [{"status": "skipped"}])
        self.assertEqual(killed, [(helpers[0].pid, signal.SIGKILL)])
        self.assertIsNotNone(helpers[0].poll())
        proc = Path("/proc") / (root / "reader.pid").read_text().strip() / "stat"
        try:
            state = proc.read_text().rsplit(") ", 1)[1].split()[0]
        except FileNotFoundError:
            pass  # The terminated reader may already have been reaped.
        else:
            self.assertEqual(state, "Z")

    def test_cancel_reader_inspection_handles_reaping_but_rejects_live_state(self):
        exists, read_text = Path.exists, Path.read_text
        for state in (None, "R"):
            with self.subTest(state=state):
                inspected = []

                def reader_stat(path):
                    return (
                        len(path.parts) == 4
                        and path.parts[:2] == ("/", "proc")
                        and path.name == "stat"
                    )

                def present(path):
                    return True if reader_stat(path) else exists(path)

                def inspect(path, *args, **kwargs):
                    if reader_stat(path):
                        inspected.append(path)
                        if state is None:
                            raise FileNotFoundError(path)
                        return f"1 (reader) {state}"
                    return read_text(path, *args, **kwargs)

                with (
                    patch.object(Path, "exists", present),
                    patch.object(Path, "read_text", inspect),
                ):
                    if state is None:
                        self.test_cancel_kills_only_helper_group_and_terminates_reader()
                    else:
                        with self.assertRaisesRegex(AssertionError, "'R' != 'Z'"):
                            self.test_cancel_kills_only_helper_group_and_terminates_reader()
                self.assertEqual(len(inspected), 1)

    def test_completed_helper_never_signals_stale_group_before_finish(self):
        for already_reaped in (False, True):
            with self.subTest(already_reaped=already_reaped):
                process = subprocess.Popen(
                    [sys.executable, "-c", "pass"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                try:
                    if already_reaped:
                        process.communicate(timeout=2)
                    else:
                        deadline = time.monotonic() + 2
                        proc = Path("/proc") / str(process.pid) / "stat"
                        while time.monotonic() < deadline:
                            if proc.read_text().rsplit(") ", 1)[1].split()[0] == "Z":
                                break
                            time.sleep(0.005)
                        self.assertEqual(
                            proc.read_text().rsplit(") ", 1)[1].split()[0], "Z"
                        )
                    writer = tuning._HelperWriter()
                    writer.process = process
                    with patch.object(tuning.os, "killpg") as kill:
                        self.assertTrue(writer.cancel_and_drain())
                    kill.assert_not_called()
                    self.assertIsNone(writer.process)
                finally:
                    process.communicate(timeout=2)

    def test_group_signal_is_serialized_against_concurrent_popen_reaping(self):
        process = SimpleNamespace(
            pid=123456, returncode=None, _waitpid_lock=threading.Lock()
        )
        observations = []

        def signal_group(group, _signal):
            entered = process._waitpid_lock.acquire(False)
            observations.append((group, entered))
            if entered:
                process._waitpid_lock.release()

        with (
            patch.object(tuning.os, "waitpid", return_value=(0, 0)),
            patch.object(tuning.os, "killpg", side_effect=signal_group),
        ):
            self.assertTrue(tuning._kill_helper_group(process))
        self.assertEqual(observations, [(123456, False)])
        self.assertTrue(process._waitpid_lock.acquire(False))
        process._waitpid_lock.release()

    def test_timeout_reaps_helper_without_signalling_native(self):
        path, _root = self.helper(
            "import json, sys, time\njson.load(sys.stdin)\ntime.sleep(60)\n"
        )
        killed, killpg = [], os.killpg

        def kill(group, sig):
            killed.append((group, sig))
            return killpg(group, sig)

        with patch.object(tuning.os, "killpg", side_effect=kill):
            result = tuning.run_helper(
                {"native_pid": os.getpid()},
                lambda: False,
                helper_path=path,
                timeout=0.1,
            )
        self.assertEqual(result, {"status": "skipped"})
        self.assertEqual(len(killed), 1)
        self.assertNotEqual(killed[0][0], os.getpid())
