import io
import os
import signal
import subprocess
import sys
import json
import psutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

from utils.processes import (
    ProcessHandler,
    _atomic_write_running_processes_file,
    _immediate_exit_summary,
    _process_identity,
)


class ProcessNotificationTests(unittest.TestCase):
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

    @patch("utils.processes.notify_event")
    def test_intentional_stop_is_not_reported_as_unexpected(self, notify_event):
        handler = self._handler_with_process()
        handler._intentional_stop_pids.add(1234)

        with patch("utils.processes.os.waitpid", return_value=(1234, 0)):
            handler.reap_zombies(None, None)

        notify_event.assert_not_called()
        handler._maybe_schedule_restart.assert_not_called()
        self.assertNotIn(1234, handler._intentional_stop_pids)

    @patch("utils.processes.notify_event")
    def test_unplanned_exit_still_reports_and_considers_restart(self, notify_event):
        handler = self._handler_with_process()
        scheduler_called = threading.Event()
        reaper_finished = threading.Event()
        scheduler_threads = []

        def schedule_restart(*_args, **_kwargs):
            scheduler_threads.append(threading.get_ident())
            with handler.auto_restart_lock:
                scheduler_called.set()

        handler._maybe_schedule_restart = Mock(side_effect=schedule_restart)
        handler.auto_restart_lock.acquire()

        def reap():
            try:
                with patch("utils.processes.os.waitpid", return_value=(1234, 0)):
                    handler.reap_zombies(None, None)
            finally:
                reaper_finished.set()

        reaper = threading.Thread(target=reap)
        reaper.start()
        try:
            self.assertTrue(reaper_finished.wait(timeout=1))
        finally:
            handler.auto_restart_lock.release()
        reaper.join(timeout=2)

        self.assertFalse(reaper.is_alive())
        notify_event.assert_called_once()
        self.assertEqual(notify_event.call_args.args[0], "service.stopped.unexpectedly")
        self.assertTrue(scheduler_called.wait(timeout=2))
        self.assertNotEqual(scheduler_threads, [reaper.ident])
        handler._maybe_schedule_restart.assert_called_once()

    @patch("utils.processes.notify_event")
    def test_sigchld_callback_does_not_block_on_registry_during_shutdown(
        self, notify_event
    ):
        handler = self._handler_with_process()
        handler.shutting_down = True
        handler.auto_restart_lock.acquire()
        registry_held = threading.Event()
        callback_returned = threading.Event()
        child_reaped = threading.Event()
        waitpid_calls = []

        def monitor_result():
            with handler.process_registry_lock:
                registry_held.set()
                if handler.auto_restart_lock.acquire(timeout=2):
                    handler.auto_restart_lock.release()

        def waitpid(pid, _options):
            waitpid_calls.append(pid)
            child_reaped.set()
            return pid, 0

        monitor = threading.Thread(target=monitor_result)
        handler._start_reaper_worker()
        try:
            with patch("utils.processes.os.waitpid", side_effect=waitpid):
                monitor.start()
                self.assertTrue(registry_held.wait(timeout=1))

                callback = threading.Thread(
                    target=lambda: (
                        handler._request_reap(None, None),
                        callback_returned.set(),
                    )
                )
                callback.start()
                self.assertTrue(
                    callback_returned.wait(timeout=0.25),
                    "SIGCHLD callback blocked while the registry lock was held",
                )

                handler.auto_restart_lock.release()
                monitor.join(timeout=1)
                callback.join(timeout=1)
                self.assertFalse(monitor.is_alive())
                self.assertFalse(callback.is_alive())
                self.assertTrue(child_reaped.wait(timeout=1))
                self.assertEqual(waitpid_calls, [1234])
                self.assertNotIn(1234, handler.processes)
                notify_event.assert_not_called()
        finally:
            if handler.auto_restart_lock.locked():
                handler.auto_restart_lock.release()
            if monitor.is_alive():
                monitor.join(timeout=1)
            handler._reaper_requests.put(handler._reaper_shutdown_token)
            if handler._reaper_thread is not None:
                handler._reaper_thread.join(timeout=1)

    @patch("utils.processes.notify_event")
    def test_unexpected_exit_reaps_and_stops_process_logger(self, notify_event):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        subprocess_logger = Mock()
        handler.subprocess_loggers[process] = subprocess_logger

        with patch("utils.processes.os.waitpid", return_value=(1234, 0)):
            handler.reap_zombies(None, None)

        self.assertNotIn(process, handler.subprocess_loggers)
        subprocess_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
        subprocess_logger.stop_monitoring_stderr.assert_called_once_with(timeout=0)
        notify_event.assert_called_once()

    @patch("utils.processes.notify_event")
    def test_reaper_does_not_remove_reused_pid_replacement(self, notify_event):
        handler = self._handler_with_process()
        replacement = Mock(pid=1234)
        replacement_info = {
            "name": "Example",
            "internal_name": "Example",
            "description": "replacement",
            "process_obj": replacement,
            "managed_service": True,
        }

        def replace_entry_during_wait(pid, _options):
            with handler.process_registry_lock:
                handler.processes[pid] = replacement_info
                handler.process_names["Example"] = replacement
                handler.subprocess_loggers[replacement] = Mock(
                    name="replacement logger"
                )
            return pid, 0

        with patch("utils.processes.os.waitpid", side_effect=replace_entry_during_wait):
            handler.reap_zombies(None, None)

        self.assertIs(handler.processes[1234], replacement_info)
        self.assertIs(handler.process_names["Example"], replacement)
        notify_event.assert_not_called()

    @patch("utils.processes.notify_event")
    def test_transient_setup_process_exit_is_not_reported(self, notify_event):
        handler = self._handler_with_process(
            process_name="dotnet_publish", managed_service=False
        )
        handler.processes[1234]["process_obj"].returncode = 0

        with patch("utils.processes.os.waitpid", return_value=(1234, 0)):
            handler.reap_zombies(None, None)

        notify_event.assert_not_called()
        handler._maybe_schedule_restart.assert_not_called()

    @patch("utils.processes.notify_event")
    def test_reaper_does_not_harvest_untracked_helper_children(self, notify_event):
        handler = self._handler_with_process()

        with patch("utils.processes.os.waitpid", return_value=(0, 0)) as waitpid:
            handler.reap_zombies(None, None)

        waitpid.assert_called_once_with(1234, os.WNOHANG)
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

    def test_stop_cleans_logger_when_reaper_removed_process_registration(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        subprocess_logger = Mock()
        handler.subprocess_loggers[process] = subprocess_logger
        process.poll.side_effect = [None, 0, 0]
        process.wait.side_effect = lambda **_kwargs: handler.reap_zombies(None, None)
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 1}
        )
        handler._signal_process_group = Mock(return_value=1234)
        handler._process_group_alive = Mock(return_value=False)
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
            patch("utils.processes.os.waitpid", return_value=(1234, 0)),
        ):
            self.assertIs(handler.stop_process("Example"), True)

        subprocess_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
        subprocess_logger.stop_monitoring_stderr.assert_called_once_with(timeout=0)
        self.assertNotIn(process, handler.subprocess_loggers)

    def test_stop_preserves_replacement_logger_when_reaper_removes_old_process(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        original_logger = Mock()
        replacement_process = Mock(pid=process.pid)
        replacement_logger = Mock()
        handler.subprocess_loggers[process] = original_logger
        process.poll.side_effect = [None, 0, 0]

        def reap_old_process(**_kwargs):
            handler.reap_zombies(None, None)
            handler.process_names["Example"] = replacement_process
            handler.processes[5678] = {
                "name": "Example",
                "internal_name": "Example",
                "description": "Example replacement",
                "process_obj": replacement_process,
                "managed_service": True,
            }
            handler.subprocess_loggers[replacement_process] = replacement_logger

        process.wait.side_effect = reap_old_process
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 1}
        )
        handler._signal_process_group = Mock(return_value=1234)
        handler._process_group_alive = Mock(return_value=False)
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
            patch("utils.processes.os.waitpid", return_value=(1234, 0)),
        ):
            self.assertIs(handler.stop_process("Example"), True)

        self.assertIs(handler.process_names["Example"], replacement_process)
        self.assertIs(
            handler.subprocess_loggers[replacement_process], replacement_logger
        )
        original_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
        original_logger.stop_monitoring_stderr.assert_called_once_with(timeout=0)
        replacement_logger.stop_logging_stdout.assert_not_called()
        replacement_logger.stop_monitoring_stderr.assert_not_called()

    def test_stop_cleans_logger_when_reaper_removed_process_before_shutdown(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        original_logger = Mock()
        handler.subprocess_loggers[process] = original_logger

        def reap_before_shutdown(*_args, **_kwargs):
            handler.process_names.pop("Example", None)
            return True

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning",
                side_effect=reap_before_shutdown,
            ),
        ):
            self.assertIs(handler.stop_process("Example"), True)

        original_logger.stop_logging_stdout.assert_called_once_with(timeout=0)
        original_logger.stop_monitoring_stderr.assert_called_once_with(timeout=0)
        self.assertNotIn(process, handler.subprocess_loggers)

    def test_wait_preserves_reused_pid_replacement_logger(self):
        handler = self._handler_with_process()
        old_process = handler.process_names["Example"]
        old_logger = Mock(name="old process logger")
        handler.subprocess_loggers[old_process] = old_logger
        replacement = Mock(pid=old_process.pid)
        replacement_logger = Mock(name="replacement process logger")
        replacement.wait.return_value = None
        replacement.stdout = None
        replacement.stderr = None
        handler._update_running_processes_file = Mock()

        def replace_while_waiting():
            with handler.process_registry_lock:
                handler.process_names["Example"] = replacement
                handler.processes[replacement.pid] = {
                    "name": "Example",
                    "internal_name": "Example",
                    "description": "Example replacement",
                    "process_obj": replacement,
                    "managed_service": False,
                }
                handler.subprocess_loggers[replacement] = replacement_logger

        old_process.wait.side_effect = replace_while_waiting
        old_process.stdout = None
        old_process.stderr = None

        handler.wait("Example")

        self.assertIs(handler.process_names["Example"], replacement)
        self.assertIs(handler.processes[replacement.pid]["process_obj"], replacement)
        self.assertIs(handler.subprocess_loggers[replacement], replacement_logger)
        old_logger.stop_logging_stdout.assert_called_once_with()
        old_logger.stop_monitoring_stderr.assert_called_once_with()
        replacement_logger.stop_logging_stdout.assert_not_called()
        replacement_logger.stop_monitoring_stderr.assert_not_called()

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

    def test_verified_stop_kills_original_group_after_launcher_is_reaped(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        process.poll.return_value = 0
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        handler._signal_process_group = Mock(side_effect=[1234, 1234])
        handler._process_group_alive = Mock(side_effect=[True, False])
        handler._update_running_processes_file = Mock()

        group_checks = []

        def launcher_reaped(_process_group):
            group_checks.append(True)
            if len(group_checks) == 1:
                with handler.process_registry_lock:
                    handler.process_names.pop("Example", None)
                    handler.processes.pop(process.pid, None)
            return len(group_checks) <= 2

        handler._process_group_alive.side_effect = launcher_reaped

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
            patch("utils.processes.time.monotonic", side_effect=[0, 1, 2]),
            patch("utils.processes.time.sleep"),
        ):
            result = handler.stop_process(
                "Example",
                disable_restart=False,
                expected_process=process,
                verify_expected_process=True,
            )

        self.assertIs(result, True)
        handler._signal_process_group.assert_has_calls(
            [
                call(process, signal.SIGTERM),
                call(process, signal.SIGKILL, process_group=1234),
            ]
        )
        self.assertNotIn("Example", handler.process_names)

    def test_verified_stop_refuses_to_signal_registered_replacement_group(self):
        handler = self._handler_with_process()
        process = handler.process_names["Example"]
        replacement = Mock(pid=5678)
        process.poll.return_value = 0
        handler._get_shutdown_policy = Mock(
            return_value={"max_attempts": 1, "wait_timeout": 0}
        )
        handler._signal_process_group = Mock(return_value=1234)
        handler._update_running_processes_file = Mock()

        def replacement_registered(_process_group):
            with handler.process_registry_lock:
                handler.process_names["Example"] = replacement
            return True

        handler._process_group_alive = Mock(side_effect=replacement_registered)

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
            patch("utils.processes.time.monotonic", side_effect=[0, 1]),
            patch("utils.processes.time.sleep"),
        ):
            result = handler.stop_process(
                "Example",
                disable_restart=False,
                expected_process=process,
                verify_expected_process=True,
            )

        self.assertEqual(
            result,
            (False, "The managed service process changed before forced shutdown."),
        )
        handler._signal_process_group.assert_called_once_with(process, signal.SIGTERM)
        self.assertIs(handler.process_names["Example"], replacement)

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

        healthy, reason, pending_probe = handler._check_process_health(
            "InfiniDysk", 1234
        )

        self.assertIsNone(healthy)
        self.assertFalse(pending_probe)
        self.assertIn("migrating", reason)

    @patch("utils.processes.notify_event")
    @patch("utils.silo_lifecycle.mark_silo_healthy")
    def test_auto_restart_starting_silo_health_is_neutral_until_ready(
        self, mark_silo_healthy, notify_event
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        config = {"config_dir": "/config/silo"}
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

        health_status, reason, pending_probe = handler._check_process_health(
            "Silo", 1234
        )
        self.assertFalse(pending_probe)
        should_restart = handler._record_healthcheck_result(
            "Silo", health_status, reason, {"unhealthy_threshold": 3}
        )

        self.assertIsNone(health_status)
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
        health_status, reason, pending_probe = handler._check_process_health(
            "Silo", 1234
        )
        self.assertFalse(pending_probe)
        should_restart = handler._record_healthcheck_result(
            "Silo", health_status, reason, {"unhealthy_threshold": 3}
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

    def test_stale_health_sample_cannot_mutate_replacement_restart_state(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        old_process = Mock()
        replacement = Mock()
        handler.process_names["Example"] = replacement
        state = handler._get_restart_state("Example")
        state["unhealthy_count"] = 2
        policy = {"unhealthy_threshold": 3}

        current, should_restart = handler._record_healthcheck_result_for_process(
            "Example", old_process, False, "old process probe failed", policy
        )

        self.assertFalse(current)
        self.assertFalse(should_restart)
        self.assertEqual(state["unhealthy_count"], 2)
        self.assertIsNone(state["last_healthcheck_time"])

    def test_old_silo_exit_waits_for_successor_start_admission(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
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
        handler._get_silo_context = Mock(return_value=("silo", {}))
        old_process = Mock()
        successor = Mock()
        handler.process_names["Silo"] = old_process
        handler.mark_silo_startup_failure = Mock()
        start_entered = threading.Event()
        finish_start = threading.Event()

        def start_successor(*_args, **_kwargs):
            start_entered.set()
            self.assertTrue(finish_start.wait(timeout=2))
            with handler.process_registry_lock:
                handler.process_names["Silo"] = successor
            return True, None

        handler._start_process_with_admission = Mock(side_effect=start_successor)
        start_thread = threading.Thread(target=handler.start_process, args=("Silo",))
        restart_done = threading.Event()

        def schedule_old_exit():
            try:
                handler._maybe_schedule_restart(
                    "Silo", "old child exited", expected_process=old_process
                )
            finally:
                restart_done.set()

        restart_thread = threading.Thread(target=schedule_old_exit)
        with patch(
            "utils.silo_lifecycle.assert_silo_launch_allowed",
            side_effect=ValueError("successor receipt is starting"),
        ) as assert_launch:
            start_thread.start()
            self.assertTrue(start_entered.wait(timeout=2))
            restart_thread.start()
            self.assertFalse(restart_done.wait(timeout=0.05))
            finish_start.set()
            start_thread.join(timeout=2)
            restart_thread.join(timeout=2)

        self.assertFalse(start_thread.is_alive())
        self.assertFalse(restart_thread.is_alive())
        assert_launch.assert_not_called()
        handler.mark_silo_startup_failure.assert_not_called()
        self.assertNotIn("Silo", handler._service_start_attempts)

    def test_silo_start_after_restart_preflight_is_serialized(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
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
        handler._get_silo_context = Mock(return_value=("silo", {}))
        old_process = Mock()
        successor = Mock()
        handler.process_names["Silo"] = old_process
        handler._get_restart_state("Silo")["ready_at"] = 1.0
        handler.mark_silo_startup_failure = Mock()
        callback_at_lock = threading.Event()
        release_callback = threading.Event()
        start_entered = threading.Event()
        finish_start = threading.Event()
        real_lock_for = handler._restart_transition_lock_for

        def pause_old_callback_before_transition_lock(name):
            if threading.current_thread().name == "old-silo-exit":
                callback_at_lock.set()
                self.assertTrue(release_callback.wait(timeout=2))
            return real_lock_for(name)

        handler._restart_transition_lock_for = pause_old_callback_before_transition_lock

        def start_successor(*_args, **_kwargs):
            start_entered.set()
            self.assertTrue(finish_start.wait(timeout=2))
            with handler.process_registry_lock:
                handler.process_names["Silo"] = successor
            return True, None

        handler._start_process_with_admission = Mock(side_effect=start_successor)
        callback = threading.Thread(
            target=handler._maybe_schedule_restart,
            name="old-silo-exit",
            args=("Silo", "old child exited"),
            kwargs={"expected_process": old_process},
        )
        start_thread = threading.Thread(target=handler.start_process, args=("Silo",))
        callback.start()
        self.assertTrue(callback_at_lock.wait(timeout=2))
        start_thread.start()
        self.assertTrue(start_entered.wait(timeout=2))
        release_callback.set()
        finish_start.set()
        callback.join(timeout=2)
        start_thread.join(timeout=2)

        self.assertFalse(callback.is_alive())
        self.assertFalse(start_thread.is_alive())
        self.assertIs(handler.process_names["Silo"], successor)
        handler.mark_silo_startup_failure.assert_not_called()
        self.assertFalse(handler._get_restart_state("Silo")["pending"])

    def test_managed_starts_for_same_service_do_not_overlap(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        first_entered = threading.Event()
        release_first = threading.Event()
        second_entered = threading.Event()
        active = 0
        maximum_active = 0
        active_lock = threading.Lock()
        call_count = 0

        def admitted_start(*_args, **_kwargs):
            nonlocal active, maximum_active, call_count
            with active_lock:
                call_count += 1
                call_number = call_count
                active += 1
                maximum_active = max(maximum_active, active)
            if call_number == 1:
                first_entered.set()
                self.assertTrue(release_first.wait(timeout=2))
            else:
                second_entered.set()
            with active_lock:
                active -= 1
            return True, None

        handler._start_process_with_admission = Mock(side_effect=admitted_start)
        first = threading.Thread(target=handler.start_process, args=("Silo",))
        second = threading.Thread(target=handler.start_process, args=("Silo",))
        first.start()
        self.assertTrue(first_entered.wait(timeout=2))
        second.start()
        self.assertFalse(second_entered.wait(timeout=0.05))
        release_first.set()
        first.join(timeout=2)
        second.join(timeout=2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertTrue(second_entered.is_set())
        self.assertEqual(maximum_active, 1)

    def test_failed_service_start_releases_silo_exit_waiter(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler._start_process_with_admission = Mock(
            side_effect=RuntimeError("setup failed before receipt")
        )

        with self.assertRaisesRegex(RuntimeError, "setup failed before receipt"):
            handler.start_process("Silo")

        self.assertNotIn("Silo", handler._service_start_attempts)
        self.assertTrue(handler._service_start_attempt_condition.acquire(timeout=0.1))
        handler._service_start_attempt_condition.release()

    def test_restart_scheduler_does_not_drop_successor_process_request(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        first_process = Mock()
        successor = Mock()
        handler.process_names["Example"] = first_process
        first_entered = threading.Event()
        release_first = threading.Event()
        successor_scheduled = threading.Event()
        first_finished = threading.Event()

        def schedule(_name, _reason, *, expected_process, **_kwargs):
            if expected_process is first_process:
                first_entered.set()
                self.assertTrue(release_first.wait(timeout=2))
                first_finished.set()
            elif expected_process is successor:
                successor_scheduled.set()

        handler._maybe_schedule_restart = Mock(side_effect=schedule)
        handler._schedule_restart_from_monitor(
            "Example", "first failure", expected_process=first_process
        )
        self.assertTrue(first_entered.wait(timeout=2))
        with handler.process_registry_lock:
            handler.process_names["Example"] = successor
        handler._schedule_restart_from_monitor(
            "Example", "successor failure", expected_process=successor
        )
        self.assertFalse(successor_scheduled.is_set())
        release_first.set()
        self.assertTrue(first_finished.wait(timeout=2))
        self.assertTrue(successor_scheduled.wait(timeout=2))
        scheduled = [
            call.kwargs["expected_process"]
            for call in handler._maybe_schedule_restart.call_args_list
        ]
        self.assertCountEqual(scheduled, [first_process, successor])

    def test_reaper_restart_decision_runs_inline_if_thread_creation_fails(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock()
        handler._maybe_schedule_restart = Mock()

        with patch(
            "utils.processes.threading.Thread.start",
            side_effect=RuntimeError("thread limit"),
        ):
            handler._schedule_restart_from_reaper("Example", "unexpected exit", process)

        handler._maybe_schedule_restart.assert_called_once_with(
            "Example", "unexpected exit", expected_process=process
        )

    def test_monitor_restart_decision_runs_inline_if_thread_creation_fails(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler._maybe_schedule_restart = Mock()

        with patch(
            "utils.processes.threading.Thread.start",
            side_effect=RuntimeError("thread limit"),
        ):
            handler._schedule_restart_from_monitor("Example", "probe failed")

        handler._maybe_schedule_restart.assert_called_once()
        self.assertEqual({}, handler._restart_schedule_inflight)

    def test_waiting_restart_is_discarded_after_newer_healthy_result(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        process = Mock()
        handler.process_names["Example"] = process
        policy = {
            "enabled": True,
            "unhealthy_threshold": 1,
            "max_restarts": 3,
            "window_seconds": 300,
            "backoff_seconds": [0],
        }
        handler._get_service_restart_policy = Mock(return_value=policy)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        current, should_restart = handler._record_healthcheck_result_for_process(
            "Example", process, False, "probe failed", policy
        )
        self.assertTrue(current)
        self.assertTrue(should_restart)
        state = handler._get_restart_state("Example")
        failed_generation = state["healthcheck_generation"]
        transition_lock = handler._restart_transition_lock_for("Example")
        transition_lock.acquire()
        scheduler_finished = threading.Event()

        def schedule_failed_verdict():
            try:
                handler._maybe_schedule_restart(
                    "Example",
                    "probe failed",
                    expected_process=process,
                    expected_health_generation=failed_generation,
                )
            finally:
                scheduler_finished.set()

        scheduler = threading.Thread(target=schedule_failed_verdict)
        try:
            with patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=False,
            ):
                scheduler.start()
                self.assertFalse(scheduler_finished.wait(timeout=0.05))
                current, should_restart = (
                    handler._record_healthcheck_result_for_process(
                        "Example", process, True, None, policy
                    )
                )
                self.assertTrue(current)
                self.assertFalse(should_restart)
                self.assertEqual(state["readiness_state"], "ready")
                transition_lock.release()
                scheduler.join(timeout=2)
        finally:
            if transition_lock.locked():
                transition_lock.release()

        self.assertTrue(scheduler_finished.is_set())
        self.assertFalse(scheduler.is_alive())
        self.assertFalse(state["pending"])
        self.assertEqual(state["healthcheck_generation"], failed_generation + 1)

    def test_pending_restart_is_canceled_when_service_recovers_during_backoff(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        process = Mock()
        handler.process_names["Example"] = process
        policy = {
            "enabled": True,
            "unhealthy_threshold": 1,
            "max_restarts": 3,
            "window_seconds": 300,
            "backoff_seconds": [1],
        }
        handler._get_service_restart_policy = Mock(return_value=policy)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler.stop_process = Mock(return_value=(True, None))
        handler.start_process = Mock(return_value=(True, None))
        current, should_restart = handler._record_healthcheck_result_for_process(
            "Example", process, False, "probe failed", policy
        )
        self.assertTrue(current)
        self.assertTrue(should_restart)
        state = handler._get_restart_state("Example")
        failure_generation = state["healthcheck_generation"]
        delay_entered = threading.Event()
        release_delay = threading.Event()

        def wait_for_backoff(_seconds):
            delay_entered.set()
            self.assertTrue(release_delay.wait(timeout=2))

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=False,
            ),
            patch("utils.processes.time.sleep", side_effect=wait_for_backoff),
        ):
            handler._maybe_schedule_restart(
                "Example",
                "probe failed",
                expected_process=process,
                expected_health_generation=failure_generation,
            )
            self.assertTrue(delay_entered.wait(timeout=2))
            current, should_restart = handler._record_healthcheck_result_for_process(
                "Example", process, True, None, policy
            )
            self.assertTrue(current)
            self.assertFalse(should_restart)
            worker = next(
                thread
                for thread in threading.enumerate()
                if thread.name == "auto-restart-Example"
            )
            release_delay.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())

        handler.stop_process.assert_not_called()
        handler.start_process.assert_not_called()
        self.assertFalse(state["pending"])
        self.assertEqual(state["readiness_state"], "ready")
        self.assertEqual(state["healthcheck_generation"], failure_generation + 1)

    def test_pending_restart_survives_new_unhealthy_sample_during_backoff(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.startup_complete_event.set()
        process = Mock()
        handler.process_names["Example"] = process
        policy = {
            "enabled": True,
            "unhealthy_threshold": 1,
            "max_restarts": 3,
            "window_seconds": 300,
            "backoff_seconds": [1],
        }
        handler._get_service_restart_policy = Mock(return_value=policy)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler.stop_process = Mock(return_value=(True, None))
        handler.start_process = Mock(return_value=(True, None))

        current, should_restart = handler._record_healthcheck_result_for_process(
            "Example", process, False, "first probe failed", policy
        )
        self.assertTrue(current)
        self.assertTrue(should_restart)
        state = handler._get_restart_state("Example")
        first_failure_generation = state["healthcheck_generation"]
        delay_entered = threading.Event()
        release_delay = threading.Event()
        worker = None
        existing_threads = set(threading.enumerate())

        def wait_for_backoff(_seconds):
            delay_entered.set()
            self.assertTrue(release_delay.wait(timeout=2))

        try:
            with (
                patch(
                    "utils.installation_backup.installation_backup_blocker",
                    return_value=False,
                ),
                patch("utils.processes.time.sleep", side_effect=wait_for_backoff),
            ):
                handler._maybe_schedule_restart(
                    "Example",
                    "first probe failed",
                    expected_process=process,
                    expected_health_generation=first_failure_generation,
                )
                self.assertTrue(delay_entered.wait(timeout=2))

                current, should_restart = (
                    handler._record_healthcheck_result_for_process(
                        "Example", process, False, "still unhealthy", policy
                    )
                )
                self.assertTrue(current)
                self.assertTrue(should_restart)
                second_failure_generation = state["healthcheck_generation"]
                self.assertGreater(second_failure_generation, first_failure_generation)
                self.assertEqual(state["readiness_state"], "unhealthy")
                self.assertTrue(state["pending"])

                # The monitor may submit the newer unhealthy verdict while the
                # first delayed decision still owns the pending restart.
                handler._maybe_schedule_restart(
                    "Example",
                    "still unhealthy",
                    expected_process=process,
                    expected_health_generation=second_failure_generation,
                )

                worker = next(
                    thread
                    for thread in threading.enumerate()
                    if thread.name == "auto-restart-Example"
                    and thread not in existing_threads
                )
                release_delay.set()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
        finally:
            release_delay.set()
            if worker is not None and worker.is_alive():
                worker.join(timeout=2)

        handler.stop_process.assert_called_once()
        handler.start_process.assert_called_once_with("Example")
        self.assertFalse(state["pending"])
        self.assertTrue(state["awaiting_recovery"])
        self.assertEqual(state["readiness_state"], "starting")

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
            handler._maybe_schedule_restart("Example", "unexpected exit")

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

    def test_auto_restart_monitor_checks_other_services_while_transition_waits(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        for process_name, pid in (("SlowStop", 111), ("Other", 222)):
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
        handler._record_healthcheck_result_for_process = Mock(return_value=(True, True))
        transition_lock = handler._restart_transition_lock_for("SlowStop")
        transition_lock.acquire()
        schedule_entered = threading.Event()
        other_checked = threading.Event()
        slow_schedule_finished = threading.Event()
        other_schedule_finished = threading.Event()

        def health_check(process_name, _pid):
            if process_name == "Other":
                self.assertTrue(schedule_entered.wait(timeout=1))
                other_checked.set()
            return False, "unhealthy", False

        def schedule_restart(process_name, _reason, **_kwargs):
            if process_name == "SlowStop":
                schedule_entered.set()
                with transition_lock:
                    pass
                slow_schedule_finished.set()
            else:
                other_schedule_finished.set()

        handler._check_process_health = Mock(side_effect=health_check)
        handler._maybe_schedule_restart = Mock(side_effect=schedule_restart)

        def stop_after_pass(_seconds):
            handler.shutting_down = True

        try:
            with patch("utils.processes.time.sleep", side_effect=stop_after_pass):
                handler.start_auto_restart_monitor()
                handler.auto_restart_thread.join(timeout=1)

            self.assertFalse(handler.auto_restart_thread.is_alive())
            self.assertTrue(other_checked.is_set())
            self.assertTrue(transition_lock.locked())
        finally:
            transition_lock.release()
        self.assertTrue(slow_schedule_finished.wait(timeout=1))
        self.assertTrue(other_schedule_finished.wait(timeout=1))
        self.assertEqual(
            [call.args[0] for call in handler._maybe_schedule_restart.call_args_list],
            ["SlowStop", "Other"],
        )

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
        handler._check_process_health = Mock(
            side_effect=[RuntimeError("private probe detail"), (True, None, False)]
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
            handler._check_process_health.call_args_list,
            [call("Broken", 111), call("Healthy", 222)],
        )
        handler._record_healthcheck_result.assert_called_once_with(
            "Healthy", True, None, handler._get_service_restart_policy.return_value
        )
        self.assertEqual(handler._set_last_healthcheck_time.call_count, 2)
        handler._maybe_schedule_restart.assert_not_called()
        latest_error = handler.logger.error.call_args
        self.assertIn("Auto-restart monitor failed", latest_error.args[0])
        rendered_error = latest_error.args[0] % latest_error.args[1:]
        self.assertNotIn("private probe detail", rendered_error)

    def test_auto_restart_identity_mismatch_does_not_cancel_service_helpers(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.process_names["Example"] = Mock()
        original = Mock()
        with (
            patch("utils.processes.CONFIG_MANAGER") as config_manager,
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning",
                return_value=True,
            ) as cancel_tuning,
        ):
            config_manager.find_key_for_process.return_value = (None, None)
            result = handler.stop_process(
                "Example",
                disable_restart=False,
                expected_process=original,
                verify_expected_process=True,
            )

        self.assertFalse(result[0])
        cancel_tuning.assert_not_called()
        self.assertEqual(len(handler.process_names), 1)

    def test_process_registration_waits_for_health_verdict_recording(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        original = Mock(pid=123)
        original.poll.return_value = None
        replacement = Mock(pid=456)
        replacement.poll.return_value = None
        handler.process_names["Example"] = original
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
        handler._check_process_health = Mock(
            return_value=(False, "original process failed", False)
        )
        verdict_recording = threading.Event()
        release_verdict = threading.Event()

        def block_verdict_recording(*_args):
            verdict_recording.set()
            self.assertTrue(release_verdict.wait(timeout=2))
            return True

        handler._record_healthcheck_result = Mock(side_effect=block_verdict_recording)
        handler._set_last_healthcheck_time = Mock()
        handler._maybe_schedule_restart = Mock()
        replacement_registered = threading.Event()
        original_schedule = handler._schedule_restart_from_monitor

        def schedule_after_replacement(*args, **kwargs):
            self.assertTrue(replacement_registered.wait(timeout=2))
            original_schedule(*args, **kwargs)

        handler._schedule_restart_from_monitor = Mock(
            side_effect=schedule_after_replacement
        )

        def register_replacement():
            with handler.process_registry_lock:
                handler.process_names["Example"] = replacement
                handler.processes[replacement.pid] = {
                    "name": "Example",
                    "internal_name": "Example",
                    "description": "Example replacement",
                    "process_obj": replacement,
                    "managed_service": True,
                }
            replacement_registered.set()

        registration = threading.Thread(target=register_replacement)

        def stop_after_one_check(_seconds):
            handler.shutting_down = True

        try:
            with patch("utils.processes.time.sleep", side_effect=stop_after_one_check):
                handler.start_auto_restart_monitor()
                self.assertTrue(verdict_recording.wait(timeout=2))
                registration.start()
                self.assertFalse(replacement_registered.wait(timeout=0.05))
                release_verdict.set()
                registration.join(timeout=2)
                handler.auto_restart_thread.join(timeout=2)
        finally:
            release_verdict.set()

        self.assertFalse(registration.is_alive())
        self.assertFalse(handler.auto_restart_thread.is_alive())
        self.assertTrue(replacement_registered.is_set())
        self.assertIs(handler.process_names["Example"], replacement)
        handler._schedule_restart_from_monitor.assert_called_once_with(
            "Example", "original process failed", expected_process=original
        )
        handler._maybe_schedule_restart.assert_not_called()
        handler._record_healthcheck_result.assert_called_once_with(
            "Example",
            False,
            "original process failed",
            handler._get_service_restart_policy.return_value,
        )

    def test_pending_health_probe_does_not_consume_restart_failure_streak(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        process = Mock()
        process.pid = 123
        process.poll.return_value = None
        handler.process_names["Example"] = process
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
            return_value={
                "status": "starting",
                "healthy": False,
                "reason": "Application health probe is still running.",
                "details": {"pending": True},
            }
        )
        handler._record_healthcheck_result = Mock()
        handler._set_last_healthcheck_time = Mock()
        handler._maybe_schedule_restart = Mock()
        state = handler._get_restart_state("Example")
        state["unhealthy_count"] = 2
        state["last_healthcheck_time"] = 123.0

        def stop_after_one_check(_seconds):
            handler.shutting_down = True

        with patch("utils.processes.time.sleep", side_effect=stop_after_one_check):
            handler.start_auto_restart_monitor()
            handler.auto_restart_thread.join(timeout=1)

        self.assertFalse(handler.auto_restart_thread.is_alive())
        handler._record_healthcheck_result.assert_not_called()
        handler._set_last_healthcheck_time.assert_not_called()
        handler._maybe_schedule_restart.assert_not_called()
        self.assertEqual(state["unhealthy_count"], 2)
        self.assertEqual(state["last_healthcheck_time"], 123.0)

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
