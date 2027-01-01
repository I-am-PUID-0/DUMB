import io
import os
import signal
import subprocess
import sys
import json
import psutil
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from utils.processes import (
    ProcessHandler,
    _atomic_write_running_processes_file,
    _immediate_exit_summary,
    _process_identity,
)


class ProcessNotificationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ProcessHandler, "_write_startup_state"))

    def test_running_process_status_file_is_atomically_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "running_processes.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"Old service": 1234}, handle)

            _atomic_write_running_processes_file(path, {"New service": 5678})

            with open(path, "r", encoding="utf-8") as handle:
                self.assertEqual({"New service": 5678}, json.load(handle))
            self.assertEqual(["running_processes.json"], os.listdir(directory))

    def test_running_process_status_write_failure_preserves_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "running_processes.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"Known service": 1234}, handle)

            with patch("utils.processes.os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    _atomic_write_running_processes_file(path, {"New service": 5678})

            with open(path, "r", encoding="utf-8") as handle:
                self.assertEqual({"Known service": 1234}, json.load(handle))
            self.assertEqual(["running_processes.json"], os.listdir(directory))

    def test_process_identity_loads_account_groups_before_spawn(self):
        with (
            patch("utils.processes.os.getgroups", return_value=[0, 88]),
            patch("utils.processes.os.geteuid", return_value=0),
            patch("utils.processes.pwd.getpwuid", return_value=Mock(pw_name="service")),
            patch(
                "utils.processes.os.getgrouplist", return_value=[1000, 109, 44, 109]
            ) as groups,
        ):
            identity = _process_identity(1000, 1000)
        groups.assert_called_once_with("service", 1000)
        self.assertEqual(
            {"user": 1000, "group": 1000, "extra_groups": [44, 88, 109, 1000]}, identity
        )

    def test_numeric_identity_without_passwd_does_not_inherit_root_groups(self):
        with (
            patch("utils.processes.os.getgroups", return_value=[0]),
            patch("utils.processes.os.geteuid", return_value=0),
            patch("utils.processes.pwd.getpwuid", side_effect=KeyError),
        ):
            self.assertEqual(
                {"user": 1234, "group": 5678, "extra_groups": [5678]},
                _process_identity(1234, 5678),
            )

    def test_unprivileged_identity_does_not_attempt_setgroups(self):
        with patch("utils.processes.os.geteuid", return_value=1000):
            self.assertEqual(
                {"user": 1000, "group": 1000}, _process_identity(1000, 1000)
            )

    @unittest.skipUnless(
        os.geteuid() == 0, "requires isolated root credential switching"
    )
    def test_spawned_service_reads_group_protected_file(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            path = os.path.join(directory, "device-access-fixture")
            with open(path, "w") as handle:
                handle.write("accessible")
            os.chown(path, 0, 23456)
            os.chmod(path, 0o640)
            with (
                patch(
                    "utils.processes.pwd.getpwuid", return_value=Mock(pw_name="service")
                ),
                patch("utils.processes.os.getgrouplist", return_value=[1000, 23456]),
                patch("utils.processes.os.getgroups", return_value=[0]),
            ):
                identity = _process_identity(1000, 1000)
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import json, os, sys; print(json.dumps([os.getuid(), os.getgid(), os.getgroups(), open(sys.argv[1]).read()]))",
                    path,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
                **identity,
            )
        uid, gid, groups, content = json.loads(result.stdout)
        self.assertEqual((1000, 1000, "accessible"), (uid, gid, content))
        self.assertIn(23456, groups)
        self.assertNotIn(0, groups)

    def test_start_process_releases_admission_lock_before_dependency_waits(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        contender_result = []

        def admitted(*_args, **_kwargs):
            from utils.infinidysk_migration_admission import (
                INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            )

            def contend_for_lock():
                acquired = INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(timeout=0.5)
                contender_result.append(acquired)
                if acquired:
                    INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()

            contender = threading.Thread(target=contend_for_lock)
            contender.start()
            contender.join(timeout=1)
            return True, None

        handler._start_process_admitted = Mock(side_effect=admitted)
        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("plex", None),
            ),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
        ):
            result = handler.start_process("Plex Media Server")

        self.assertEqual((True, None), result)
        self.assertEqual([True], contender_result)

    def test_service_reset_guard_rejects_running_sibling_processes(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        sibling = Mock()
        sibling.poll.return_value = None
        handler.process_names["Radarr"] = sibling
        handler.processes[sibling.pid] = {
            "name": "Radarr",
            "internal_name": "Radarr",
        }

        with patch("utils.processes.CONFIG_MANAGER.get", return_value=1000):
            with self.assertRaisesRegex(RuntimeError, "share PUID 1000: Radarr"):
                with handler.service_reset_guard("Sonarr"):
                    self.fail("service cleanup must reject a running sibling")

        self.assertFalse(handler._service_reset_in_progress)

    def test_service_reset_guard_allows_the_selected_process_to_be_stopped(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        selected = Mock()
        selected.poll.return_value = None
        handler.process_names["setup:Sonarr"] = selected
        handler.processes[selected.pid] = {
            "name": "Sonarr",
            "internal_name": "setup:Sonarr",
        }

        with handler.service_reset_guard("Sonarr"):
            self.assertTrue(handler._service_reset_in_progress)

        self.assertFalse(handler._service_reset_in_progress)

    def test_service_reset_guard_ignores_controller_pid_in_external_processes(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.external_processes["DUMB API"] = os.getpid()

        with patch("utils.processes.CONFIG_MANAGER.get", return_value=1000):
            with patch("utils.processes.psutil.Process") as process_lookup:
                with handler.service_reset_guard("Sonarr"):
                    self.assertTrue(handler._service_reset_in_progress)

        process_lookup.assert_not_called()

    def test_service_reset_guard_ignores_external_process_with_different_uid(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.external_processes["external helper"] = 4242
        external_process = Mock()
        external_process.uids.return_value.effective = 2345

        with (
            patch("utils.processes.CONFIG_MANAGER.get", return_value=1000),
            patch(
                "utils.processes.psutil.Process", return_value=external_process
            ) as process_lookup,
        ):
            with handler.service_reset_guard("Sonarr"):
                self.assertTrue(handler._service_reset_in_progress)

        process_lookup.assert_called_once_with(4242)

    def test_service_reset_guard_blocks_new_process_starts_until_cleanup_finishes(
        self,
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler._start_process_with_admission = Mock(return_value=(True, None))

        with handler.service_reset_guard("Sonarr"):
            result = handler.start_process("Radarr")

        self.assertFalse(result[0])
        self.assertIn("process starts are temporarily blocked", result[1])
        handler._start_process_with_admission.assert_not_called()
        self.assertFalse(handler._service_reset_in_progress)

    def test_configuration_reset_guard_blocks_starts_without_stopping_siblings(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        sibling = Mock()
        sibling.poll.return_value = None
        handler.process_names["Radarr"] = sibling
        handler.processes[sibling.pid] = {
            "name": "Radarr",
            "internal_name": "Radarr",
        }
        handler._start_process_with_admission = Mock(return_value=(True, None))

        with patch("utils.processes.CONFIG_MANAGER.get") as get_config:
            with handler.service_reset_guard("Sonarr", require_siblings_stopped=False):
                result = handler.start_process("Sonarr")

        self.assertFalse(result[0])
        self.assertIn("process starts are temporarily blocked", result[1])
        handler._start_process_with_admission.assert_not_called()
        get_config.assert_not_called()
        self.assertFalse(handler._service_reset_in_progress)

    def test_service_reset_guard_rejects_inflight_process_start(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        start_entered = threading.Event()
        release_start = threading.Event()

        def delayed_start(*_args, **_kwargs):
            start_entered.set()
            self.assertTrue(release_start.wait(2))
            return True, None

        handler._start_process_with_admission = Mock(side_effect=delayed_start)
        starter = threading.Thread(target=handler.start_process, args=("Radarr",))
        starter.start()
        try:
            self.assertTrue(start_entered.wait(1))
            with self.assertRaisesRegex(RuntimeError, "still starting"):
                with handler.service_reset_guard("Sonarr"):
                    self.fail("service cleanup must reject an in-flight start")
        finally:
            release_start.set()
            starter.join(timeout=2)

        self.assertFalse(starter.is_alive())
        self.assertEqual(0, handler._service_start_inflight)

    def test_service_reset_guard_rejects_external_process_with_same_uid(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.external_processes["external helper"] = 4242
        external_process = Mock()
        external_process.uids.return_value.effective = 1000

        with (
            patch("utils.processes.CONFIG_MANAGER.get", return_value=1000),
            patch("utils.processes.psutil.Process", return_value=external_process),
        ):
            with self.assertRaisesRegex(RuntimeError, "external helper"):
                with handler.service_reset_guard("Sonarr"):
                    self.fail("same-UID external process must block cleanup")

    def test_service_reset_guard_ignores_missing_external_pids(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.external_processes["external helper"] = 4242

        with (
            patch("utils.processes.CONFIG_MANAGER.get", return_value=1000),
            patch(
                "utils.processes.psutil.Process",
                side_effect=psutil.NoSuchProcess(4242),
            ),
        ):
            with handler.service_reset_guard("Sonarr"):
                self.assertTrue(handler._service_reset_in_progress)

    def test_service_reset_guard_fails_closed_when_external_uid_is_unknown(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.external_processes["external helper"] = 4242

        with (
            patch("utils.processes.CONFIG_MANAGER.get", return_value=1000),
            patch(
                "utils.processes.psutil.Process",
                side_effect=psutil.AccessDenied(4242),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "external helper"):
                with handler.service_reset_guard("Sonarr"):
                    self.fail("unknown external identity must block cleanup")

    def test_immediate_exit_summary_prefers_fatal_line_over_earlier_warning(self):
        summary = _immediate_exit_summary(
            "Fatal: SQLite database is locked\n",
            "SECURE_COOKIES is unset; session cookies will be sent over HTTP.\n",
        )

        self.assertEqual("Fatal: SQLite database is locked", summary)

    def test_immediate_exit_summary_ignores_secure_cookie_advisory(self):
        summary = _immediate_exit_summary(
            "",
            "SECURE_COOKIES is unset; session cookies will be sent over HTTP.\n",
        )

        self.assertIsNone(summary)

    def test_immediate_exit_summary_skips_embedded_source_code_frames(self):
        summary = _immediate_exit_summary(
            "",
            "\n".join(
                (
                    "Error running migrations: 300 | fieldType = reader.string(1);",
                    'PostgresError: database "pulsarr" does not exist',
                    'severity: "FATAL"',
                )
            ),
        )

        self.assertEqual('PostgresError: database "pulsarr" does not exist', summary)

    def _handler_with_process(
        self, pid=1234, process_name="Example", managed_service=True
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock()
        process.pid = pid
        process.returncode = -15
        handler.processes[pid] = {
            "name": process_name,
            "internal_name": process_name,
            "description": process_name,
            "process_obj": process,
            "managed_service": managed_service,
        }
        handler.process_names[process_name] = process
        handler.startup_complete_event.set()
        handler._maybe_schedule_restart = Mock()
        return handler

    def test_sigchld_does_not_wait_for_registry_and_worker_reaps_real_child(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(child.wait)
        handler.processes[child.pid] = {
            "name": "Fixture",
            "internal_name": "Fixture",
            "process_obj": child,
            "managed_service": False,
        }
        handler.process_names["Fixture"] = child
        child_logger = Mock()
        handler.subprocess_loggers["Fixture"] = child_logger
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        handler._start_child_reaper()
        self.addCleanup(handler._stop_child_reaper)
        # The callback runs on the main thread, so acquire the RLock elsewhere.
        held, release_owner = threading.Event(), threading.Event()

        def hold_registry():
            with handler._process_registry_lock:
                held.set()
                release_owner.wait(5)

        owner = threading.Thread(target=hold_registry, daemon=True)
        owner.start()
        try:
            self.assertTrue(held.wait(2))
            started = time.monotonic()
            handler.reap_zombies(signal.SIGCHLD, None)
            self.assertLess(time.monotonic() - started, 0.1)
            self.assertIn(child.pid, handler.processes)
            started = time.monotonic()
            handler._stop_child_reaper()
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            release_owner.set()
            owner.join(timeout=3)
        self.assertFalse(owner.is_alive())
        deadline = time.monotonic() + 2
        while (
            child.pid in handler.processes
            or not child_logger.stop_monitoring_stderr.called
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertNotIn(child.pid, handler.processes)
        self.assertNotIn("Fixture", handler.process_names)
        self.assertNotIn("Fixture", handler.subprocess_loggers)
        child_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
        child_logger.stop_monitoring_stderr.assert_called_once_with(timeout=0)
        self.assertEqual(child.returncode, 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)

    def _real_exit_fixture(self, *, code=7):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        handler._get_auto_restart_config = Mock(return_value={"enabled": False})
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        child = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({code})"])
        self.addCleanup(child.wait)
        name = "Fixture"
        info = {
            "name": name,
            "internal_name": name,
            "process_obj": child,
            "managed_service": True,
        }
        handler.processes[child.pid] = info
        handler.process_names[name] = child
        child_logger = Mock()
        handler.subprocess_loggers[name] = child_logger
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        return handler, child, name, info, child_logger

    @patch("utils.installation_backup.installation_backup_blocker", return_value=None)
    def test_real_child_exit_both_observation_orders_without_restart(self, _):
        for order in ("observer-first", "reaper-first"):
            with self.subTest(order=order):
                handler, child, name, _, child_logger = self._real_exit_fixture()
                if order == "observer-first":
                    self.assertEqual(child.poll(), 7)
                with patch("utils.processes.notify_event") as notification:
                    handler._reap_tracked_children()
                    handler._reap_tracked_children()
                self.assertEqual(child.returncode, 7)
                self.assertNotIn(child.pid, handler.processes)
                self.assertNotIn(name, handler.process_names)
                self.assertNotIn(name, handler.subprocess_loggers)
                child_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
                child_logger.stop_monitoring_stderr.assert_called_once_with(timeout=0)
                notification.assert_called_once()
                self.assertEqual(
                    notification.call_args.args[0], "service.stopped.unexpectedly"
                )
                self.assertEqual(
                    notification.call_args.kwargs["metadata"], {"exit_code": 7}
                )
                self.assertFalse(handler._get_restart_state(name)["pending"])
                self.assertEqual(
                    handler._get_restart_state(name)["restart_attempts"], 0
                )

    @patch("utils.processes.notify_event")
    def test_real_child_observed_during_intentional_stop_or_replacement(
        self, notification
    ):
        handler, child, name, _, child_logger = self._real_exit_fixture()
        handler._intentional_stop_pids.add(child.pid)
        self.assertEqual(child.poll(), 7)
        handler._reap_tracked_children()
        handler._reap_tracked_children()
        self.assertNotIn(child.pid, handler.processes)
        self.assertNotIn(name, handler.process_names)
        child_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
        notification.assert_not_called()

        handler, child, name, info, child_logger = self._real_exit_fixture()
        self.assertEqual(child.poll(), 7)
        replacement = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )
        self.addCleanup(replacement.wait)
        self.addCleanup(
            lambda: replacement.kill() if replacement.poll() is None else None
        )
        replacement_info = dict(info, process_obj=replacement)
        replacement_logger = Mock()
        with handler._process_registry_lock:
            handler.processes[replacement.pid] = replacement_info
            handler.process_names[name] = replacement
            handler.subprocess_loggers[name] = replacement_logger
        handler._reap_tracked_children()
        handler._reap_tracked_children()
        self.assertNotIn(child.pid, handler.processes)
        self.assertIs(handler.processes[replacement.pid], replacement_info)
        self.assertIs(handler.process_names[name], replacement)
        self.assertIs(handler.subprocess_loggers[name], replacement_logger)
        replacement_logger.stop_logging_stdout.assert_not_called()
        notification.assert_not_called()

    @patch("utils.installation_backup.installation_backup_blocker", return_value=None)
    @patch("utils.processes.notify_event")
    def test_reaper_defers_missing_wait_result_until_concurrent_poll_records_it(
        self, notification, _
    ):
        handler, child, name, _, child_logger = self._real_exit_fixture()
        reaped = threading.Event()
        release = threading.Event()
        missing = threading.Event()
        real_waitpid = os.waitpid
        real_waitid = os.waitid
        real_handle_exitstatus = child._handle_exitstatus
        observer = threading.Thread(target=child.poll)

        def held_exitstatus(status):
            # Popen has collected the OS result but has not recorded returncode.
            if threading.current_thread() is observer:
                reaped.set()
                if not release.wait(5):
                    raise RuntimeError("held observer not released")
            return real_handle_exitstatus(status)

        def observed_waitpid(pid, options):
            try:
                return real_waitpid(pid, options)
            except ChildProcessError:
                if pid == child.pid:
                    missing.set()
                raise

        def observed_waitid(idtype, ident, options):
            try:
                return real_waitid(idtype, ident, options)
            except ChildProcessError:
                if ident == child.pid:
                    missing.set()
                raise

        notice_sent = threading.Event()
        notification.side_effect = lambda *args, **kwargs: notice_sent.set()
        inconclusive_done = threading.Event()
        original_reap = handler._reap_tracked_children

        def observe_pass():
            retry = original_reap()
            if retry:
                inconclusive_done.set()
            return retry

        self.enterContext(
            patch.object(handler, "_reap_tracked_children", side_effect=observe_pass)
        )
        handler._start_child_reaper()
        self.addCleanup(handler._stop_child_reaper)
        with (
            patch.object(child, "_handle_exitstatus", side_effect=held_exitstatus),
            patch("utils.processes.os.waitpid", side_effect=observed_waitpid),
            patch("utils.processes.os.waitid", side_effect=observed_waitid),
        ):
            observer.start()
            try:
                self.assertTrue(reaped.wait(2))
                self.assertIsNone(child.returncode)
                handler.reap_zombies(signal.SIGCHLD, None)
                self.assertTrue(missing.wait(2))
                self.assertTrue(inconclusive_done.wait(timeout=3))
                self.assertIn(child.pid, handler.processes)
                notification.assert_not_called()
            finally:
                release.set()
                observer.join(timeout=3)
            deadline = time.monotonic() + 4
            while (
                child.pid in handler.processes
                or not child_logger.stop_logging_stdout.called
            ) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(child.returncode, 7)
            self.assertNotIn(child.pid, handler.processes)
            self.assertNotIn(name, handler.process_names)
            child_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
            self.assertTrue(notice_sent.wait(timeout=3))
            notification.assert_called_once()
            self.assertEqual(
                notification.call_args.kwargs["metadata"], {"exit_code": 7}
            )
            self.assertFalse(handler._get_restart_state(name)["pending"])

    def test_failed_log_reader_start_reaps_unregistered_child(self):
        for fail_on in (1, 2):
            with self.subTest(fail_on=fail_on):
                handler = object.__new__(ProcessHandler)
                handler.init_attributes(Mock())
                child = Mock(pid=7100, returncode=None)
                child.poll.return_value = None
                handler._check_immediate_exit_and_log = Mock(return_value=(True, None))
                starts = [None] * (fail_on - 1) + [RuntimeError("reader launch failed")]
                with (
                    patch(
                        "utils.processes.CONFIG_MANAGER.find_key_for_process",
                        return_value=(None, None),
                    ),
                    patch("utils.processes.CONFIG_MANAGER.get", return_value={}),
                    patch("utils.processes.subprocess.Popen", return_value=child),
                    patch("utils.processes.notify_event") as notify,
                    patch.object(handler, "_signal_process_group") as signal_group,
                    patch.object(
                        threading.Thread, "start", side_effect=starts
                    ) as launch,
                ):
                    success, error = handler.start_process(
                        "go_build", "/tmp", ["go", "build", "."]
                    )
                self.assertFalse(success)
                self.assertIn("reader launch failed", error)
                self.assertEqual(launch.call_count, fail_on)
                signal_group.assert_called_once_with(child, signal.SIGTERM)
                child.wait.assert_called_once_with(timeout=5)
                self.assertNotIn(child.pid, handler.processes)
                self.assertNotIn("go_build", handler.process_names)
                self.assertNotIn("go_build", handler.subprocess_loggers)
                notify.assert_called_once()

    def test_stop_log_readers_skips_unstarted_threads(self):
        from utils.logger import SubprocessLogger

        logger = SubprocessLogger(Mock(), "Example")
        logger.stdout_thread = threading.Thread()
        logger.stderr_thread = threading.Thread()
        logger.stop_logging_stdout(timeout=1)
        logger.stop_monitoring_stderr(timeout=1)
        self.assertTrue(logger.stop_event.is_set())

    def test_replacement_restart_keeps_its_own_queue_entry(self):
        handler = object.__new__(ProcessHandler)
        with patch.object(handler, "_write_startup_state"):
            handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        name = "Example"
        old, new = Mock(pid=101), Mock(pid=102)
        handler.process_names[name] = old
        handler._get_auto_restart_config = Mock(
            return_value={
                "enabled": True,
                "services": [{"process_name": name, "enabled": True}],
                "backoff_seconds": [0],
            }
        )
        handler._get_silo_context = Mock(return_value=(None, None))
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        old_entered, new_entered = threading.Event(), threading.Event()
        release_old, release_new = threading.Event(), threading.Event()
        workers = []
        queue = handler._restart_queue
        run = queue.run
        collision = threading.Event()

        def check_slot(slot, *args):
            workers.append(threading.current_thread())
            # Fail without stranding a worker if the previous slot is reused.
            with queue._changed:
                if slot in queue._waiting:
                    collision.set()
                    new_entered.set()
                    return
            return run(slot, *args)

        def observe(_name, pid, *, fresh):
            if pid == old.pid:
                old_entered.set()
                released = release_old.wait(5)
            else:
                new_entered.set()
                released = release_new.wait(5)
            if not fresh or not released:
                raise AssertionError("Expected a released fresh probe")
            return {"status": "unhealthy", "reason": "fixture", "details": {}}

        def stop(service, *, expected_process, **_kwargs):
            self.assertIs(expected_process, new)
            self.assertIs(handler.process_names.pop(service), new)
            return True, None

        handler.get_process_health = Mock(side_effect=observe)
        handler._evaluate_observation = Mock(return_value=True)
        handler.stop_process = Mock(side_effect=stop)
        handler.start_process = Mock(return_value=(True, None))
        with (
            patch("utils.processes.notify_event"),
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            ),
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch.object(queue, "run", side_effect=check_slot),
        ):
            try:
                handler._maybe_schedule_restart(name, "old", expected=old)
                self.assertTrue(old_entered.wait(3))
                handler._set_restart_disabled(name, True)
                handler.process_names[name] = new
                handler._set_restart_disabled(name, False)
                handler._maybe_schedule_restart(name, "new", expected=new)
                self.assertTrue(new_entered.wait(3))
                self.assertFalse(collision.is_set())
                release_old.set()
                workers[0].join(timeout=3)
                self.assertFalse(workers[0].is_alive())
                self.assertTrue(handler._get_restart_state(name)["pending"])
                handler.stop_process.assert_not_called()
            finally:
                release_old.set()
                release_new.set()
                for worker in workers:
                    worker.join(timeout=3)
        self.assertEqual(len(workers), 2)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        handler.stop_process.assert_called_once_with(
            name, disable_restart=False, expected_process=new
        )
        handler.start_process.assert_called_once_with(name)
        state = handler._get_restart_state(name)
        self.assertEqual(state["restart_attempts"], 1)
        self.assertEqual(len(state["recent_attempts"]), 1)
        self.assertFalse(state["pending"])
        self.assertFalse(queue._waiting)
        self.assertFalse(queue._preparing)

    @patch("utils.processes.notify_event")
    def test_retired_pid_entry_cannot_remove_its_replacement(self, notify_event):
        handler = self._handler_with_process()
        original = handler.processes[1234]
        replacement = dict(original, process_obj=Mock(pid=1234))
        handler.processes[1234] = replacement
        handler.process_names["Example"] = replacement["process_obj"]
        handler._retire_child(1234, expected_info=original)
        self.assertIs(handler.processes[1234], replacement)
        self.assertIs(handler.process_names["Example"], replacement["process_obj"])
        handler._maybe_schedule_restart.assert_not_called()
        notify_event.assert_not_called()

    def test_wait_for_retired_process_preserves_replacement(self):
        handler = self._handler_with_process()
        old = handler.process_names["Example"]
        new = Mock(pid=1234)
        new_logger = Mock()
        replacement = dict(handler.processes[1234], process_obj=new)
        handler._update_running_processes_file = Mock()
        old.stdout = old.stderr = None

        def replace_while_waiting():
            with handler._process_registry_lock:
                handler.processes[1234] = replacement
                handler.process_names["Example"] = new
                handler.subprocess_loggers["Example"] = new_logger

        old.wait.side_effect = replace_while_waiting
        handler.wait("Example")
        self.assertIs(handler.process_names["Example"], new)
        self.assertIs(handler.processes[1234], replacement)
        self.assertIs(handler.subprocess_loggers["Example"], new_logger)
        new_logger.stop_logging_stdout.assert_not_called()

    def test_stop_logger_cleanup_cannot_remove_new_registration(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        handler._signal_process_group = Mock(return_value=1234)
        handler._process_group_alive = Mock(return_value=False)
        handler._update_running_processes_file = Mock()
        old_logger = Mock()
        new_logger = Mock()
        new = Mock(pid=1234)
        replacement = dict(handler.processes[1234], process_obj=new)
        handler.subprocess_loggers["Example"] = old_logger

        def replace_while_closing():
            with handler._process_registry_lock:
                handler.processes[1234] = replacement
                handler.process_names["Example"] = new
                handler.subprocess_loggers["Example"] = new_logger

        old_logger.stop_logging_stdout.side_effect = replace_while_closing
        self.assertIs(handler.stop_process("Example"), True)
        self.assertIs(handler.process_names["Example"], new)
        self.assertIs(handler.processes[1234], replacement)
        self.assertIs(handler.subprocess_loggers["Example"], new_logger)
        new_logger.stop_monitoring_stderr.assert_not_called()

    def test_shutdown_stops_real_child_while_registry_is_contended(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        self.addCleanup(child.wait)
        self.addCleanup(lambda: child.kill() if child.poll() is None else None)
        handler.processes[child.pid] = {
            "name": "Fixture",
            "internal_name": "Fixture",
            "process_obj": child,
            "managed_service": False,
        }
        handler.process_names["Fixture"] = child
        handler._collect_enabled_processes_by_key = Mock(return_value={})
        handler._update_running_processes_file = Mock()
        handler.shutdown_threads = Mock()
        handler.unmount_all = Mock()
        handler._start_child_reaper()
        self.addCleanup(handler._stop_child_reaper)
        real_sleep = time.sleep
        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            ),
            patch("utils.processes.CONFIG_MANAGER.get", return_value={}),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
            ),
            patch("utils.processes.sys.exit") as finish,
            patch("utils.processes.uvicorn.Server.should_exit", create=True),
            patch(
                "utils.processes.time.sleep",
                side_effect=lambda delay: real_sleep(delay) if delay != 5 else None,
            ),
            handler._process_registry_lock,
        ):
            handler.reap_zombies(signal.SIGCHLD, None)
            start = time.monotonic()
            handler.shutdown(signal.SIGTERM, None)
            self.assertLess(time.monotonic() - start, 3.0)
            finish.assert_called_once_with(0)
            self.assertIsNotNone(child.poll())
            self.assertFalse(handler._process_group_alive(child.pid))
            self.assertNotIn(child.pid, handler.processes)
            self.assertNotIn("Fixture", handler.process_names)
            handler.unmount_all.assert_called_once()

    @patch("utils.processes.notify_event")
    def test_intentional_stop_is_not_reported_as_unexpected(self, notify_event):
        handler = self._handler_with_process()
        handler._intentional_stop_pids.add(1234)

        handler.reap_zombies(None, None)

        notify_event.assert_not_called()
        handler._maybe_schedule_restart.assert_not_called()
        self.assertNotIn(1234, handler._intentional_stop_pids)

    @patch("utils.processes.notify_event")
    def test_unplanned_exit_still_reports_and_considers_restart(self, notify_event):
        handler = self._handler_with_process()

        handler.reap_zombies(None, None)

        notify_event.assert_called_once()
        self.assertEqual(notify_event.call_args.args[0], "service.stopped.unexpectedly")
        handler._maybe_schedule_restart.assert_called_once()

    @patch("utils.processes.notify_event")
    def test_transient_setup_process_exit_is_not_reported(self, notify_event):
        handler = self._handler_with_process(
            process_name="dotnet_publish", managed_service=False
        )
        handler.processes[1234]["process_obj"].returncode = 0

        handler.reap_zombies(None, None)

        notify_event.assert_not_called()
        handler._maybe_schedule_restart.assert_not_called()

    @patch("utils.processes.notify_event")
    def test_reaper_does_not_harvest_untracked_helper_children(self, notify_event):
        handler = self._handler_with_process()

        handler.processes[1234]["process_obj"].returncode = None
        with patch("utils.processes.os.waitid", return_value=None) as waitid:
            handler.reap_zombies(None, None)

        waitid.assert_called_once_with(
            os.P_PID, 1234, os.WEXITED | os.WNOHANG | os.WNOWAIT
        )
        notify_event.assert_not_called()
        self.assertIn(1234, handler.processes)

    def test_managed_shutdown_signals_the_complete_process_group(self):
        process = Mock(pid=1234)

        with (
            patch("utils.processes.os.getpgid", return_value=1234),
            patch("utils.processes.os.getpgrp", return_value=4321),
            patch("utils.processes.os.killpg") as killpg,
        ):
            process_group = ProcessHandler._signal_process_group(
                process, signal.SIGTERM
            )

        self.assertEqual(1234, process_group)
        killpg.assert_called_once_with(1234, signal.SIGTERM)
        process.terminate.assert_not_called()

    def test_managed_shutdown_falls_back_when_group_signalling_is_unavailable(self):
        process = Mock(pid=1234)

        with patch("utils.processes.os.getpgid", side_effect=PermissionError):
            process_group = ProcessHandler._signal_process_group(
                process, signal.SIGTERM
            )

        self.assertIsNone(process_group)
        process.terminate.assert_called_once_with()

    def test_stop_forces_remaining_group_after_launcher_exits(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        handler._signal_process_group = Mock(side_effect=[1234, 1234])
        handler._process_group_alive = Mock(side_effect=[True, True, False, False])
        handler._update_running_processes_file = Mock()

        self.assertIs(handler.stop_process("Example"), True)

        handler._signal_process_group.assert_has_calls(
            [
                call(process, signal.SIGTERM),
                call(process, signal.SIGKILL, process_group=1234),
            ]
        )
        self.assertNotIn("Example", handler.process_names)

    def test_stop_reports_process_group_that_survives_forced_shutdown(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        handler._signal_process_group = Mock(side_effect=[1234, 1234])
        handler._process_group_alive = Mock(side_effect=[True, True, True, True])
        handler._update_running_processes_file = Mock()

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning",
                return_value=True,
            ),
            patch("utils.processes.time.monotonic", side_effect=[0, 6, 20, 30]),
            patch("utils.processes.time.sleep"),
        ):
            result = handler.stop_process("Example")

        self.assertEqual(
            result,
            (False, "The process group remained active after forced shutdown."),
        )
        self.assertIn("Example", handler.process_names)
        handler._update_running_processes_file.assert_not_called()

    def test_stop_converts_internal_exception_into_explicit_failure(self):
        handler = self._handler_with_process()
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning",
                return_value=True,
            ),
            patch.object(
                handler, "_get_shutdown_policy", side_effect=RuntimeError("fixture")
            ),
        ):
            result = handler.stop_process("Example")

        self.assertEqual(
            result, (False, "Service shutdown failed; inspect backend logs.")
        )

    def test_bazarr_shutdown_uses_one_grace_window(self):
        handler = self._handler_with_process()
        with patch(
            "utils.processes.CONFIG_MANAGER.find_key_for_process",
            return_value=("bazarr", None),
        ):
            policy = handler._get_shutdown_policy("Bazarr")

        self.assertEqual({"max_attempts": 1, "wait_timeout": 10}, policy)

    def test_surviving_group_is_not_unregistered(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        handler._signal_process_group = Mock(return_value=1234)
        handler._process_group_alive = Mock(return_value=True)
        handler._get_shutdown_policy = Mock(return_value={"max_attempts": 0})
        with (
            patch("utils.processes.time.monotonic", side_effect=[0, 10]),
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("example", None),
            ),
        ):
            result = handler.stop_process("Example")
        self.assertFalse(result[0])
        self.assertIn("group", result[1])
        self.assertIs(handler.process_names["Example"], process)

    def test_postgres_shutdown_uses_fast_shutdown_signal(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        handler._signal_process_group = Mock(return_value=1234)
        handler._process_group_alive = Mock(return_value=False)
        handler._update_running_processes_file = Mock()

        with patch(
            "utils.processes.CONFIG_MANAGER.find_key_for_process",
            return_value=("postgres", None),
        ):
            handler.stop_process("Example")

        handler._signal_process_group.assert_called_once_with(process, signal.SIGINT)

    @patch("utils.processes.notify_event")
    def test_immediate_helper_failure_preserves_stderr_before_logging(
        self, notify_event
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock(
            pid=1234,
            returncode=1,
            stdout=io.StringIO(""),
            stderr=io.StringIO("fatal error: fuse.h: No such file or directory\n"),
        )
        process.poll.return_value = 1

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            ),
            patch("utils.processes.CONFIG_MANAGER.get", return_value={}),
            patch("utils.processes.subprocess.Popen", return_value=process),
            patch("utils.processes.SubprocessLogger") as subprocess_logger,
        ):
            success, error = handler.start_process(
                "go_build", "/tmp", ["go", "build", "."]
            )

        self.assertFalse(success)
        self.assertEqual(
            "go_build failed to stay running (exit code 1): "
            "fatal error: fuse.h: No such file or directory",
            error,
        )
        self.assertEqual(
            "fatal error: fuse.h: No such file or directory", handler.stderr
        )
        subprocess_logger.assert_not_called()
        notify_event.assert_called_once()

    @patch("utils.processes.notify_event")
    def test_installer_build_helpers_retain_controller_identity(self, notify_event):
        def config_get(key, default=None):
            if key in {"puid", "pgid"}:
                return 1000
            if key == "rclone":
                return {}
            return default

        for process_name in (
            "pnpm_build_server",
            "maintainerr_yarn_install",
            "maintainerr_yarn_build",
            "maintainerr_yarn_focus",
            "maintainerr_yarn_rebuild_canvas",
        ):
            with self.subTest(process_name=process_name):
                handler = object.__new__(ProcessHandler)
                handler.init_attributes(Mock())
                handler._update_running_processes_file = Mock()
                process = Mock(
                    pid=1234,
                    returncode=0,
                    stdout=io.StringIO(""),
                    stderr=io.StringIO(""),
                )
                process.poll.return_value = 0

                with (
                    patch(
                        "utils.processes.CONFIG_MANAGER.find_key_for_process",
                        return_value=(None, None),
                    ),
                    patch("utils.processes.CONFIG_MANAGER.get", side_effect=config_get),
                    patch(
                        "utils.processes.subprocess.Popen", return_value=process
                    ) as popen,
                    patch("utils.processes.SubprocessLogger"),
                ):
                    success, error = handler.start_process(
                        process_name,
                        "/tmp",
                        ["node", "yarn.cjs", "install"],
                    )

                self.assertTrue(success, error)
                self.assertNotIn("user", popen.call_args.kwargs)
                self.assertNotIn("extra_groups", popen.call_args.kwargs)

        notify_event.assert_not_called()

    @patch("utils.processes.notify_event")
    def test_managed_service_clean_immediate_exit_is_start_failure(self, notify_event):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.setup_tracker.add("Example")
        process = Mock(
            pid=1234,
            returncode=0,
            stdout=io.StringIO("recovered panic: database permission denied\n"),
            stderr=io.StringIO(""),
        )
        process.poll.return_value = 0
        config = {
            "config_dir": "/tmp",
            "command": ["example"],
            "env": {},
        }

        def config_get(key, default=None):
            if key in {"puid", "pgid"}:
                return 1000
            return default if default is not None else {}

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("example", None),
            ),
            patch(
                "utils.processes.CONFIG_MANAGER.get_instance",
                return_value=config,
            ),
            patch("utils.processes.CONFIG_MANAGER.get", side_effect=config_get),
            patch("utils.processes.subprocess.Popen", return_value=process),
            patch("utils.processes.SubprocessLogger") as subprocess_logger,
        ):
            success, error = handler.start_process("Example", "/tmp", ["example"])

        self.assertFalse(success)
        self.assertEqual(
            "Example failed to stay running (exit code 0): "
            "recovered panic: database permission denied",
            error,
        )
        self.assertEqual("recovered panic: database permission denied", handler.stdout)
        self.assertTrue(
            any(
                "database permission denied" in str(call)
                for call in handler.logger.error.call_args_list
            )
        )
        self.assertNotIn("Example", handler.process_names)
        subprocess_logger.assert_not_called()
        notify_event.assert_called_once()

    def test_postgres_infinidysk_launch_revalidates_runtime_after_setup_tracker(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.setup_tracker.add("InfiniDysk")
        config = {
            "process_name": "InfiniDysk",
            "config_dir": "/infinidysk",
            "repo_owner": "infinidysk",
            "repo_name": "infinidysk",
            "postgres_enabled": True,
            "command": ["/infinidysk/app/NzbWebDAV"],
            "env": {"DATABASE_PROVIDER": "postgres"},
        }

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("infinidysk", None),
            ),
            patch("utils.processes.CONFIG_MANAGER.get_instance", return_value=config),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_source_selection",
                return_value=(True, None),
            ) as validate_source,
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_installed_version",
                return_value=(False, "installed runtime is below v1.2.0"),
            ) as validate_runtime,
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_fresh_install",
                return_value=(True, None),
            ) as validate_binding,
            patch("utils.processes.subprocess.Popen") as popen,
        ):
            success, error = handler._start_process_admitted("InfiniDysk")

        self.assertFalse(success)
        self.assertIn("below v1.2.0", error)
        validate_source.assert_called_once()
        validate_runtime.assert_called_once_with("/infinidysk")
        validate_binding.assert_not_called()
        popen.assert_not_called()

    def test_postgres_infinidysk_launch_refuses_missing_cutover_binding_with_custom_config_path(
        self,
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.setup_tracker.add("InfiniDysk")
        config = {
            "process_name": "InfiniDysk",
            "config_dir": "/infinidysk",
            "repo_owner": "infinidysk",
            "repo_name": "infinidysk",
            "postgres_enabled": True,
            "command": ["/infinidysk/app/NzbWebDAV"],
            "env": {
                "CONFIG_PATH": "/custom/infinidysk-state",
                "DATABASE_PROVIDER": "postgres",
            },
        }

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("infinidysk", None),
            ),
            patch("utils.processes.CONFIG_MANAGER.get_instance", return_value=config),
            patch(
                "utils.processes.CONFIG_MANAGER.get",
                return_value={"host": "127.0.0.1"},
            ),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_source_selection",
                return_value=(True, None),
            ),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_installed_version",
                return_value=(True, None),
            ),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_fresh_install",
                return_value=(False, "guarded cutover authorization is missing"),
            ) as validate_binding,
            patch("utils.processes.subprocess.Popen") as popen,
        ):
            success, error = handler._start_process_admitted("InfiniDysk")

        self.assertFalse(success)
        self.assertIn("authorization is missing", error)
        validate_binding.assert_called_once()
        self.assertEqual(validate_binding.call_args.args[0], "/custom/infinidysk-state")
        popen.assert_not_called()

    def test_postgres_infinidysk_launch_validates_explicit_command_and_working_directory(
        self,
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.setup_tracker.add("InfiniDysk")
        config = {
            "process_name": "InfiniDysk",
            "config_dir": "/infinidysk",
            "repo_owner": "infinidysk",
            "repo_name": "infinidysk",
            "postgres_enabled": True,
            "command": ["/infinidysk/app/NzbWebDAV"],
            "env": {
                "CONFIG_PATH": "/infinidysk",
                "DATABASE_PROVIDER": "postgres",
            },
        }

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("infinidysk", None),
            ),
            patch("utils.processes.CONFIG_MANAGER.get_instance", return_value=config),
            patch(
                "utils.processes.CONFIG_MANAGER.get",
                return_value={"host": "127.0.0.1"},
            ),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_source_selection",
                return_value=(True, None),
            ),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_installed_version",
                return_value=(True, None),
            ),
            patch(
                "utils.service_postgres.validate_infinidysk_postgres_fresh_install",
                return_value=(False, "launch configuration does not match"),
            ) as validate_binding,
            patch("utils.processes.subprocess.Popen") as popen,
        ):
            success, error = handler._start_process_admitted(
                "InfiniDysk",
                config_dir="/stale/infinidysk",
                command=["/stale/infinidysk/NzbWebDAV"],
                env=config["env"],
            )

        self.assertFalse(success)
        self.assertIn("does not match", error)
        validated_service = validate_binding.call_args.kwargs["service"]
        self.assertEqual(validated_service["command"], ["/stale/infinidysk/NzbWebDAV"])
        self.assertEqual(validated_service["config_dir"], "/stale/infinidysk")
        popen.assert_not_called()

    def test_clean_immediate_helper_exit_remains_successful(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock(
            returncode=0,
            stdout=io.StringIO(""),
            stderr=io.StringIO(""),
        )
        process.poll.return_value = 0

        success, error = handler._check_immediate_exit_and_log(
            process,
            "build_helper",
            timeout_seconds=0.1,
            interval_seconds=0.01,
        )

        self.assertTrue(success)
        self.assertIsNone(error)

    def test_startup_readiness_reports_pending_then_ready(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        with tempfile.TemporaryDirectory() as temp_dir:
            handler.startup_state_path = f"{temp_dir}/startup.json"
            handler.set_startup_expected_services(["Example"])
            self.assertEqual(
                handler.get_startup_status()["services"]["Example"]["state"],
                "pending",
            )

            process = Mock()
            process.poll.return_value = None
            handler.processes[1234] = {
                "name": "Example",
                "process_obj": process,
                "start_time": 1,
            }
            handler.get_process_health = Mock(
                return_value={
                    "status": "healthy",
                    "healthy": True,
                    "reason": None,
                    "details": {"probe": "application"},
                }
            )

            self.assertEqual(
                handler.get_startup_status()["services"]["Example"]["state"],
                "ready",
            )

    def test_starting_application_health_does_not_complete_startup_readiness(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock()
        process.poll.return_value = None
        handler.processes[1234] = {
            "name": "InfiniDysk",
            "process_obj": process,
            "start_time": 1,
        }
        handler.get_process_health = Mock(
            return_value={
                "status": "starting",
                "healthy": True,
                "reason": "InfiniDysk reports migrating",
                "details": {
                    "probe": "InfiniDysk backend health",
                    "http_status": 503,
                },
            }
        )

        readiness = handler.get_service_readiness("InfiniDysk")

        self.assertEqual(readiness["state"], "starting")
        self.assertEqual(readiness["health_status"], "starting")
        self.assertIn("migrating", readiness["reason"])

    def test_starting_health_does_not_count_as_auto_restart_failure(self):
        handler = object.__new__(ProcessHandler)
        handler.get_process_health = Mock(
            return_value={
                "status": "starting",
                "healthy": True,
                "reason": "InfiniDysk reports migrating",
                "details": {"probe": "InfiniDysk backend health"},
            }
        )

        handler.init_attributes(Mock())
        child = Mock()
        handler.process_names["InfiniDysk"] = child
        with patch(
            "utils.processes.CONFIG_MANAGER.find_key_for_process",
            return_value=("infinidysk", None),
        ):
            self.assertFalse(
                handler._evaluate_observation(
                    "InfiniDysk",
                    child,
                    {},
                    handler.get_process_health("InfiniDysk", 1234),
                )
            )
        self.assertEqual(handler._get_restart_state("InfiniDysk")["unhealthy_count"], 0)

    @patch("utils.processes.notify_event")
    @patch("utils.silo_lifecycle.mark_silo_healthy")
    def test_auto_restart_starting_silo_health_is_neutral_until_ready(
        self, mark_silo_healthy, notify_event
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        config = {"config_dir": "/config/silo"}
        child = Mock()
        handler.process_names["Silo"] = child
        handler._get_silo_context = Mock(return_value=("silo", config))
        handler.get_process_health = Mock(
            return_value={
                "status": "starting",
                "healthy": True,
                "reason": "Silo reports migrating",
                "details": {"probe": "Silo native readiness"},
            }
        )
        state = handler._get_restart_state("Silo")
        state["awaiting_recovery"] = True

        with patch(
            "utils.processes.CONFIG_MANAGER.find_key_for_process",
            return_value=("silo", None),
        ):
            should_restart = handler._evaluate_observation(
                "Silo",
                child,
                {"unhealthy_threshold": 3},
                handler.get_process_health("Silo", 1234),
            )

        self.assertFalse(should_restart)
        self.assertTrue(state["awaiting_recovery"])
        self.assertEqual(state["restart_successes"], 0)
        self.assertEqual(state["unhealthy_count"], 0)
        self.assertEqual(state["readiness_state"], "starting")
        self.assertIsNone(state["ready_at"])
        mark_silo_healthy.assert_not_called()
        notify_event.assert_not_called()

        handler.get_process_health.return_value = {
            "status": "healthy",
            "healthy": True,
            "reason": None,
            "details": {"probe": "Silo native readiness"},
        }
        with patch(
            "utils.processes.CONFIG_MANAGER.find_key_for_process",
            return_value=("silo", None),
        ):
            should_restart = handler._evaluate_observation(
                "Silo",
                child,
                {"unhealthy_threshold": 3},
                handler.get_process_health("Silo", 1234),
            )

        self.assertFalse(should_restart)
        self.assertFalse(state["awaiting_recovery"])
        self.assertEqual(state["restart_successes"], 1)
        self.assertEqual(state["readiness_state"], "ready")
        self.assertIsNotNone(state["ready_at"])
        mark_silo_healthy.assert_called_once_with(config)
        notify_event.assert_called_once()
        self.assertEqual(
            notify_event.call_args.args[0], "service.auto_restart.succeeded"
        )

    @patch("utils.silo_lifecycle.mark_silo_healthy")
    def test_retired_silo_monitor_observation_cannot_mark_replacement(self, mark):
        handler = self._handler_with_process(process_name="Silo")
        old = handler.process_names["Silo"]
        state = handler._get_restart_state("Silo")
        state["awaiting_recovery"] = True

        def replaced_during_context_lookup(_):
            handler.process_names["Silo"] = Mock(pid=5678)
            return "silo", {"config_dir": "/config/synthetic-silo"}

        handler._get_silo_context = Mock(side_effect=replaced_during_context_lookup)
        self.assertFalse(
            handler._evaluate_observation(
                "Silo", old, {}, {"status": "healthy", "reason": None}
            )
        )
        mark.assert_not_called()
        self.assertTrue(state["awaiting_recovery"])
        self.assertIsNone(state["ready_at"])

    def test_retired_pressure_observation_cannot_record_replacement_failure(self):
        handler = self._handler_with_process()
        old = handler.process_names["Example"]
        state = handler._get_restart_state("Example")

        def replace_in_io_check(_):
            handler.process_names["Example"] = Mock(pid=5678)
            return False

        handler._blocked_in_io = Mock(side_effect=replace_in_io_check)
        self.assertFalse(
            handler._evaluate_observation(
                "Example",
                old,
                {"unhealthy_threshold": 1},
                {"status": "unhealthy", "reason": "old instance"},
            )
        )
        self.assertEqual(state["unhealthy_count"], 0)
        self.assertEqual(state["readiness_state"], "pending")

    def test_retired_silo_restart_admission_cannot_mark_replacement(self):
        handler = self._handler_with_process(process_name="Silo")
        old = handler.process_names["Silo"]
        handler._maybe_schedule_restart = (
            ProcessHandler._maybe_schedule_restart.__get__(handler)
        )
        handler.is_startup_complete = Mock(return_value=True)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_service_restart_policy = Mock(return_value={"enabled": True})
        handler.mark_silo_startup_failure = Mock()

        def replace_in_context(_):
            handler.process_names["Silo"] = Mock(pid=5678)
            return "silo", {"config_dir": "/config/synthetic-silo"}

        handler._get_silo_context = Mock(side_effect=replace_in_context)
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.silo_lifecycle.assert_silo_launch_allowed") as allowed,
            patch("utils.processes.threading.Thread") as worker,
        ):
            handler._maybe_schedule_restart("Silo", "retired", expected=old)

        allowed.assert_not_called()
        handler.mark_silo_startup_failure.assert_not_called()
        worker.assert_not_called()
        self.assertFalse(handler._get_restart_state("Silo")["pending"])

    def test_retired_healthcheck_cannot_advance_replacement_timestamp(self):
        handler = self._handler_with_process()
        old = handler.process_names["Example"]
        state = handler._get_restart_state("Example")
        handler.process_names["Example"] = Mock(pid=5678)
        handler._set_last_healthcheck_time("Example", expected=old)
        self.assertIsNone(state["last_healthcheck_time"])
        handler._set_last_healthcheck_time(
            "Example", expected=handler.process_names["Example"]
        )
        self.assertIsNotNone(state["last_healthcheck_time"])

    @patch("utils.processes.notify_event")
    def test_auto_restart_success_waits_for_verified_health(self, notify_event):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        state = handler._get_restart_state("Example")
        state["awaiting_recovery"] = True

        should_restart = handler._record_healthcheck_result(
            "Example", True, None, {"unhealthy_threshold": 3}
        )

        self.assertFalse(should_restart)
        self.assertEqual(state["restart_successes"], 1)
        self.assertFalse(state["awaiting_recovery"])
        notify_event.assert_called_once()
        self.assertEqual(
            notify_event.call_args.args[0], "service.auto_restart.succeeded"
        )

    def _restart_reservation_handler(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        handler._get_service_restart_policy = Mock(
            return_value={"enabled": True, "backoff_seconds": [0]}
        )
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, None))
        handler._restart_if_needed = Mock()
        return handler

    def test_cancelled_worker_cannot_clear_a_new_restart_reservation(self):
        handler = self._restart_reservation_handler()
        targets = []

        def thread(**kwargs):
            targets.append(kwargs["target"])
            return Mock()

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=False,
            ),
            patch("utils.processes.threading.Thread", side_effect=thread),
        ):
            handler._maybe_schedule_restart("Example", "first")
            state = handler._get_restart_state("Example")
            self.assertTrue(state["pending"])
            first = state.get("pending_reservation")
            handler._set_restart_disabled("Example", True)
            self.assertFalse(state["pending"])
            self.assertIsNotNone(first)
            handler._set_restart_disabled("Example", False)
            handler._maybe_schedule_restart("Example", "second")
            second = state["pending_reservation"]
            self.assertIsNot(first, second)
            self.assertEqual(len(targets), 2)
            targets[0]()
            handler._restart_if_needed.assert_not_called()
            self.assertTrue(state["pending"])
            self.assertIs(state["pending_reservation"], second)
            targets[1]()
            handler._restart_if_needed.assert_called_once()
            self.assertFalse(state["pending"])
            self.assertNotIn("pending_reservation", state)

    def test_thread_creation_error_releases_only_the_reserved_restart(self):
        handler = self._restart_reservation_handler()
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=False,
            ),
            patch(
                "utils.processes.threading.Thread", side_effect=ValueError("fixture")
            ),
            self.assertRaises(ValueError),
        ):
            handler._maybe_schedule_restart("Example", "unhealthy")
        state = handler._get_restart_state("Example")
        self.assertFalse(state["pending"])
        self.assertIsNone(state["next_restart_time"])
        self.assertIsNone(state["recovery"])
        self.assertNotIn("pending_reservation", state)
        handler._restart_if_needed.assert_not_called()

    def test_auto_restart_does_not_schedule_during_stack_startup(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler._get_service_restart_policy = Mock(return_value={"enabled": True})

        handler._maybe_schedule_restart("Example", "not ready")

        handler._get_service_restart_policy.assert_not_called()

    def test_migrations_block_auto_restart_for_owned_services(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        cases = (
            (True, False, ("sonarr", "TV"), "Sonarr TV", True),
            (False, True, ("infinidysk", None), "InfiniDysk", True),
            (False, True, ("sonarr", "TV"), "Sonarr TV", False),
        )
        for (
            namespace_active,
            postgres_active,
            resolved,
            process_name,
            expected,
        ) in cases:
            with (
                self.subTest(
                    namespace_active=namespace_active,
                    postgres_active=postgres_active,
                    process_name=process_name,
                ),
                patch(
                    "utils.infinidysk_migration_admission.infinidysk_namespace_migration_active",
                    return_value=namespace_active,
                ),
                patch(
                    "utils.infinidysk_migration_admission.infinidysk_postgres_migration_active",
                    return_value=postgres_active,
                ),
                patch(
                    "utils.processes.CONFIG_MANAGER.find_key_for_process",
                    return_value=resolved,
                ),
            ):
                self.assertEqual(
                    expected,
                    handler._migration_blocks_auto_restart(process_name),
                )

    def test_pending_auto_restart_rechecks_migration_before_spawning(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        handler._is_restart_disabled = Mock(return_value=False)
        handler._get_service_restart_policy = Mock(
            return_value={
                "enabled": True,
                "max_restarts": 3,
                "window_seconds": 300,
                "backoff_seconds": [0],
            }
        )
        handler._migration_blocks_auto_restart = Mock(side_effect=[False, True])
        handler.start_process = Mock(return_value=(True, None))

        class ImmediateThread:
            def __init__(self, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with patch("utils.processes.threading.Thread", ImmediateThread):
            handler._maybe_schedule_restart("InfiniDysk", "unexpected exit")

        handler.start_process.assert_not_called()
        state = handler._get_restart_state("InfiniDysk")
        self.assertFalse(state["pending"])
        self.assertIsNone(state["next_restart_time"])

    @patch("utils.processes.notify_event")
    def test_auto_restart_does_not_launch_when_old_process_refuses_to_stop(
        self, notify_event
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.process_names["Example"] = Mock()
        handler.get_process_health = Mock(
            return_value={"status": "unhealthy", "reason": "not responding"}
        )
        handler._blocked_in_io = Mock(return_value=False)
        handler.startup_complete_event.set()
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_service_restart_policy = Mock(
            return_value={
                "enabled": True,
                "max_restarts": 3,
                "window_seconds": 300,
                "backoff_seconds": [0],
            }
        )
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler.stop_process = Mock(
            return_value=(False, "The process group remained active.")
        )
        handler.start_process = Mock(return_value=(True, None))

        class ImmediateThread:
            def __init__(self, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with patch("utils.processes.threading.Thread", ImmediateThread):
            handler._maybe_schedule_restart(
                "Example", "unhealthy", expected=handler.process_names["Example"]
            )

        handler.start_process.assert_not_called()
        state = handler._get_restart_state("Example")
        self.assertFalse(state["pending"])
        self.assertIsNone(state["next_restart_time"])
        self.assertEqual(state["restart_attempts"], 1)
        self.assertEqual(state["restart_failures"], 1)
        self.assertIn("process group remained active", state["last_failure_reason"])
        notify_event.assert_called_once()
        self.assertEqual(notify_event.call_args.args[0], "service.auto_restart.failed")

    def test_auto_restart_uses_service_specific_grace_period(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock()
        process.poll.return_value = None
        handler.process_names["Example"] = process
        handler.startup_complete_event.set()
        handler.wait_for_startup_complete = Mock(return_value=True)
        handler._get_auto_restart_config = Mock(
            return_value={"enabled": True, "grace_period_seconds": 30}
        )
        handler._get_service_restart_policy = Mock(
            return_value={
                "enabled": True,
                "restart_on_unhealthy": True,
                "grace_period_seconds": 300,
            }
        )
        handler._is_restart_disabled = Mock(return_value=False)
        observed_grace_periods = []

        def stop_after_observing(_process_name, grace_period, _monitor_started_at):
            observed_grace_periods.append(grace_period)
            handler.shutting_down = True
            return False

        handler._is_ready_for_healthcheck = stop_after_observing

        handler.start_auto_restart_monitor()
        handler.auto_restart_thread.join(timeout=1)

        self.assertEqual(observed_grace_periods, [300])

    def test_auto_restart_monitor_continues_after_health_check_exception(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        for process_name, pid in (("Broken", 111), ("Healthy", 222)):
            process = Mock()
            process.pid = pid
            process.poll.return_value = None
            handler.process_names[process_name] = process
        handler.startup_complete_event.set()
        handler.wait_for_startup_complete = Mock(return_value=True)
        handler._get_auto_restart_config = Mock(
            return_value={"enabled": True, "grace_period_seconds": 0}
        )
        handler._get_service_restart_policy = Mock(
            return_value={
                "enabled": True,
                "restart_on_unhealthy": True,
                "grace_period_seconds": 0,
            }
        )
        handler._is_restart_disabled = Mock(return_value=False)
        handler._is_ready_for_healthcheck = Mock(return_value=True)
        handler._is_healthcheck_due = Mock(return_value=True)
        handler.get_process_health = Mock(
            side_effect=[
                RuntimeError("private probe detail"),
                {"status": "healthy", "reason": None},
            ]
        )
        handler._record_healthcheck_result = Mock(return_value=False)
        handler._set_last_healthcheck_time = Mock()
        handler._maybe_schedule_restart = Mock()

        def stop_after_pass(_seconds):
            handler.shutting_down = True

        with patch("utils.processes.time.sleep", side_effect=stop_after_pass):
            handler.start_auto_restart_monitor()
            handler.auto_restart_thread.join(timeout=1)

        self.assertFalse(handler.auto_restart_thread.is_alive())
        self.assertEqual(
            handler.get_process_health.call_args_list,
            [call("Broken", 111), call("Healthy", 222)],
        )
        handler._record_healthcheck_result.assert_called_once_with(
            "Healthy",
            True,
            None,
            handler._get_service_restart_policy.return_value,
            expected=handler.process_names["Healthy"],
            generation=0,
        )
        self.assertEqual(handler._set_last_healthcheck_time.call_count, 2)
        handler._maybe_schedule_restart.assert_not_called()
        latest_error = handler.logger.error.call_args
        self.assertIn("Auto-restart monitor failed", latest_error.args[0])
        rendered_error = latest_error.args[0] % latest_error.args[1:]
        self.assertNotIn("private probe detail", rendered_error)

    def test_expected_service_monitoring_stays_paused_when_startup_is_degraded(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_phase = "degraded"
        handler.startup_complete_event.set()
        handler.startup_expected_services = {"Example Service"}

        with patch(
            "utils.processes.CONFIG_MANAGER",
            Mock(
                config={"example": {"enabled": True, "process_name": "Example Service"}}
            ),
        ):
            self.assertFalse(handler.is_service_ready_for_monitoring("exampleservice"))
            self.assertTrue(handler.is_service_ready_for_monitoring("Unrelated"))


if __name__ == "__main__":
    unittest.main()
