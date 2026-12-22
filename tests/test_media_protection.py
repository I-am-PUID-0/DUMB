import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from utils import media_protection


class FakeProcess:
    def poll(self):
        return None


class FakeConfigManager:
    def __init__(self):
        self.config = {
            "dumb": {
                "media_protection": {
                    "enabled": True,
                    "recovery_stabilization_seconds": 5,
                    "recovery_timeout_seconds": 30,
                    "monitor_interval_seconds": 2,
                    "services": [],
                }
            },
            "cli_debrid": {
                "enabled": True,
                "process_name": "CLI Debrid",
            },
            "plex": {
                "enabled": True,
                "process_name": "Plex Media Server",
            },
            "jellyfin": {"enabled": False, "process_name": "Jellyfin"},
            "emby": {"enabled": False, "process_name": "Emby Server"},
        }
        self.saved = 0

    def get(self, key, default=None):
        return self.config.get(key, default)

    def get_instance(self, instance_name=None, key=None):
        return self.config.get(key)

    def find_key_for_process(self, process_name):
        for key, config in self.config.items():
            if isinstance(config, dict) and config.get("process_name") == process_name:
                return key, None
        return None, None

    def save_config(self):
        self.saved += 1


class FakeProcessHandler:
    def __init__(self):
        self.startup_phase = "ready"
        self.processes = {
            10: {"name": "CLI Debrid", "process_obj": FakeProcess()},
            11: {"name": "Plex Media Server", "process_obj": FakeProcess()},
        }
        self.stopped = []
        self.started = []

    def stop_process(self, process_name):
        self.stopped.append(process_name)
        self.processes = {
            pid: info
            for pid, info in self.processes.items()
            if info["name"] != process_name
        }

    def start_process(self, process_name):
        self.started.append(process_name)
        self.processes[max(self.processes, default=20) + 1] = {
            "name": process_name,
            "process_obj": FakeProcess(),
        }
        return True, None

    def _find_process_entry(self, process_name):
        for pid, info in self.processes.items():
            if info["name"] == process_name:
                return pid, info
        return None, None

    def get_process_health(self, process_name, pid):
        return {"status": "healthy"}


class FakeAdapter:
    def __init__(self, state):
        self.state = state
        self.guarded = 0
        self.restored = 0

    def activity(self):
        return {
            "state": self.state,
            "active_sessions": 1 if self.state == "busy" else 0,
        }

    def enter_scan_guard(self):
        self.guarded += 1
        return {"changed": ["scan"]}

    def restore_scan_guard(self, snapshot):
        self.restored += 1
        return ["scan"]


class MediaProtectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config = FakeConfigManager()
        self.handler = FakeProcessHandler()
        self.logger = Mock()
        self.adapter = FakeAdapter("idle")
        self.patches = [
            patch.object(media_protection, "CONFIG_MANAGER", self.config),
            patch.object(media_protection, "notify_event"),
            patch.object(
                media_protection,
                "build_adapter",
                side_effect=lambda *args, **kwargs: self.adapter,
            ),
        ]
        self.started_patches = [item.start() for item in self.patches]
        self.notify_event = self.started_patches[1]
        self.manager = media_protection.MediaProtectionManager(
            self.handler,
            self.logger,
            state_path=str(Path(self.temp_dir.name) / "state.json"),
        )

    def tearDown(self):
        self.manager.shutdown()
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def test_protection_is_enabled_by_default(self):
        policy = media_protection.protection_policy("Plex Media Server")
        self.assertTrue(policy["enabled"])
        self.assertFalse(policy["api_key_configured"])

    def test_already_stopped_media_server_is_not_protected(self):
        self.handler.stop_process("Plex Media Server")

        preflight = self.manager.preflight("CLI Debrid", "restart")
        result = self.manager.begin_planned("CLI Debrid", "restart", "safe")

        self.assertFalse(preflight["protected"])
        self.assertEqual([], preflight["media_servers"])
        self.assertEqual("not_applicable", result["status"])
        self.assertIsNone(result["token"])
        self.assertIsNone(self.manager.begin_unplanned("CLI Debrid", "crashed"))
        self.assertEqual({}, self.manager.incidents)
        self.assertEqual(0, self.adapter.guarded)
        self.notify_event.assert_not_called()

    def test_disabled_decypharr_cannot_protect_running_plex(self):
        self.config.config["decypharr"] = {
            "enabled": False,
            "process_name": "Decypharr",
            "mount_path": "/mnt/debrid/decypharr",
        }
        result = self.manager.begin_planned("Decypharr", "stop", "stop_now")
        self.assertEqual("not_applicable", result["status"])
        self.assertIsNone(self.manager.begin_unplanned("Decypharr", "crashed"))
        self.manager.handle_unexpected_exit("Decypharr", "crashed")
        self.assertEqual({}, self.manager.incidents)
        self.assertEqual([], self.handler.stopped)
        self.assertEqual(0, self.adapter.guarded)
        self.notify_event.assert_not_called()

    def test_monitor_retires_persisted_unused_incident_without_mutations(self):
        self.manager.incidents["unused"] = {
            "target_process": "Decypharr",
            "status": "waiting_for_recovery",
            "media_servers": [],
        }
        self.manager._save()
        self.manager._load()
        with patch.object(
            self.manager._stop_event,
            "wait",
            side_effect=lambda _: self.manager._stop_event.set(),
        ):
            self.manager._monitor()
        self.assertEqual([], self.manager.status()["active"])
        self.assertFalse(self.manager.has_blocking_incident())
        self.manager._load()
        self.assertEqual("recovered", self.manager.incidents["unused"]["status"])
        self.assertEqual([], self.handler.stopped)
        self.assertEqual([], self.handler.started)
        self.assertEqual(0, self.adapter.restored)

    def test_unused_incident_retains_possible_side_effects_and_operation_holds(self):
        for extra, entries in (
            ({}, [{"stopped_by_dumb": True}]),
            ({}, [{"guard_snapshot": {"changed": ["scan"]}}]),
            ({}, [{"guard_error": "partial failure"}]),
            ({"awaiting_operation_completion": True}, []),
            ({"operation_interrupted_at": 1}, []),
            ({"status": "active"}, []),
        ):
            with self.subTest(extra=extra, entries=entries):
                self.manager.incidents["unused"] = {
                    "target_process": "Decypharr",
                    "status": "waiting_for_recovery",
                    "media_servers": entries,
                    **extra,
                }
                self.assertFalse(self.manager._retire_unused_incident("unused"))
                self.assertTrue(self.manager.status()["active"])

    def test_enabled_dependency_and_namespace_migration_retain_incident(self):
        self.manager.incidents["unused"] = {
            "target_process": "CLI Debrid",
            "status": "waiting_for_recovery",
            "media_servers": [],
        }
        self.assertFalse(self.manager._retire_unused_incident("unused"))
        self.config.config["cli_debrid"]["enabled"] = False
        with patch.object(
            media_protection, "infinidysk_namespace_migration_active", return_value=True
        ):
            self.assertFalse(self.manager._retire_unused_incident("unused"))
        self.assertTrue(self.manager._retire_unused_incident("unused"))

    def test_disabled_protection_or_target_cannot_stop_guarded_server_later(self):
        for disabled in ("target", "global", "policy"):
            with self.subTest(disabled=disabled):
                self.config.config["cli_debrid"]["enabled"] = True
                root = self.config.config["dumb"]["media_protection"]
                root["enabled"] = True
                root["services"] = []
                self.adapter.state = "busy"
                token = self.manager.begin_unplanned("CLI Debrid", "crashed")
                incident = self.manager.incidents[token]
                if disabled == "target":
                    self.config.config["cli_debrid"]["enabled"] = False
                elif disabled == "global":
                    root["enabled"] = False
                else:
                    root["services"] = [
                        {"process_name": "Plex Media Server", "enabled": False}
                    ]
                self.adapter.state = "idle"
                self.assertFalse(
                    self.manager._stop_idle_media_if_admitted(
                        token, incident["media_servers"][0]
                    )
                )
                self.assertEqual([], self.handler.stopped)
                self.assertEqual(0, self.adapter.restored)
                self.manager.incidents.clear()

    def test_safe_planned_action_defers_for_active_stream(self):
        self.adapter.state = "busy"
        result = self.manager.begin_planned("CLI Debrid", "restart", "safe")
        self.assertEqual(result["status"], "deferred")
        self.assertTrue(result["preflight"]["busy"])
        self.assertEqual(self.handler.stopped, [])
        self.assertEqual(self.adapter.guarded, 0)

    def test_namespace_migration_defers_all_new_protection_incidents(self):
        with patch.object(
            media_protection,
            "infinidysk_namespace_migration_active",
            return_value=True,
        ):
            planned = self.manager.begin_planned("CLI Debrid", "restart", "stop_now")
            unexpected = self.manager.begin_unplanned("CLI Debrid", "crashed")

        self.assertEqual("deferred", planned["status"])
        self.assertTrue(planned["preflight"]["migration_blocked"])
        self.assertIsNone(unexpected)
        self.assertEqual({}, self.manager.incidents)
        self.assertEqual([], self.handler.stopped)
        self.assertEqual(0, self.adapter.guarded)

    def test_keep_running_override_guards_scans_without_stopping_plex(self):
        self.adapter.state = "busy"
        result = self.manager.begin_planned("CLI Debrid", "restart", "keep_running")
        self.assertEqual(result["status"], "protected")
        self.assertEqual(self.adapter.guarded, 1)
        self.assertNotIn("Plex Media Server", self.handler.stopped)

    def test_planned_restart_waits_for_completion_and_stabilization(self):
        result = self.manager.begin_planned("CLI Debrid", "restart", "safe")
        self.assertIn("Plex Media Server", self.handler.stopped)
        incident = self.manager.incidents[result["token"]]
        self.assertTrue(incident["awaiting_operation_completion"])
        self.assertTrue(self.manager._dependency_ready(incident))
        self.assertFalse(self.manager._ready_for_recovery(incident))

        self.manager.complete_planned(result["token"], success=True)

        incident = self.manager.incidents[result["token"]]
        self.assertFalse(incident["awaiting_operation_completion"])
        self.assertEqual(incident["status"], "waiting_for_recovery")
        self.assertTrue(self.manager._ready_for_recovery(incident))
        self.assertNotIn("Plex Media Server", self.handler.started)
        self.assertEqual(self.adapter.restored, 0)

        self.manager._recover(result["token"])

        self.assertIn("Plex Media Server", self.handler.started)
        self.assertEqual(self.adapter.restored, 1)
        self.assertEqual(self.manager.incidents[result["token"]]["status"], "recovered")

    def test_planned_action_defers_when_media_server_refuses_to_stop(self):
        original_stop = self.handler.stop_process

        def stop(process_name):
            if process_name == "Plex Media Server":
                return False, "process group remained active"
            return original_stop(process_name)

        with patch.object(self.handler, "stop_process", side_effect=stop):
            result = self.manager.begin_planned("CLI Debrid", "restart", "safe")

        self.assertEqual("deferred", result["status"])
        self.assertIsNone(result["token"])
        self.assertTrue(result["preflight"]["blocked"])
        self.assertEqual("Plex Media Server", result["preflight"]["stop_failed"])
        self.assertEqual(
            "process group remained active", result["preflight"]["stop_error"]
        )
        self.assertTrue(self.manager._is_running("Plex Media Server"))
        incident = next(iter(self.manager.incidents.values()))
        state = incident["media_servers"][0]
        self.assertFalse(state["stopped_by_dumb"])
        self.assertEqual("process group remained active", state["stop_error"])
        self.assertEqual("waiting_for_recovery", incident["status"])
        self.assertEqual([], self.handler.started)
        self.assertEqual(0, self.adapter.restored)

        # Recovery is owned by the monitor after the request has returned.
        with patch.object(
            media_protection,
            "infinidysk_namespace_migration_active",
            return_value=False,
        ):
            self.manager._recover(incident["id"])
        self.assertEqual("recovered", incident["status"])
        self.assertEqual(1, self.adapter.restored)

    def test_planned_stop_failure_never_restarts_media_server_in_request(self):
        self.config.config["jellyfin"] = {
            "enabled": True,
            "process_name": "Jellyfin",
        }
        self.handler.processes[12] = {
            "name": "Jellyfin",
            "process_obj": FakeProcess(),
        }
        original_stop = self.handler.stop_process

        def stop(process_name):
            if process_name == "Jellyfin":
                return False, "process group remained active"
            return original_stop(process_name)

        with patch.object(self.handler, "stop_process", side_effect=stop):
            result = self.manager.begin_planned("CLI Debrid", "restart", "safe")

        self.assertEqual("deferred", result["status"])
        self.assertEqual(["Plex Media Server"], self.handler.stopped)
        self.assertEqual([], self.handler.started)
        incident = next(iter(self.manager.incidents.values()))
        self.assertEqual("waiting_for_recovery", incident["status"])
        self.assertTrue(incident["media_servers"][0]["stopped_by_dumb"])
        self.assertFalse(incident["media_servers"][1]["stopped_by_dumb"])

        with patch.object(
            media_protection,
            "infinidysk_namespace_migration_active",
            return_value=False,
        ):
            self.manager._recover(incident["id"])

        self.assertEqual(["Plex Media Server"], self.handler.started)
        self.assertNotIn("Jellyfin", self.handler.started)

    def test_planned_update_cannot_recover_while_target_is_still_running(self):
        result = self.manager.begin_planned("CLI Debrid", "update", "safe")
        incident = self.manager.incidents[result["token"]]

        self.assertTrue(self.manager._dependency_ready(incident))
        self.assertFalse(self.manager._ready_for_recovery(incident))
        self.assertNotIn("Plex Media Server", self.handler.started)

    def test_planned_stop_releases_operation_hold_only_after_stop_completes(self):
        result = self.manager.begin_planned("CLI Debrid", "stop", "safe")
        incident = self.manager.incidents[result["token"]]
        self.assertFalse(self.manager._ready_for_recovery(incident))

        self.handler.stop_process("CLI Debrid")
        self.manager.complete_planned(result["token"], success=True)

        incident = self.manager.incidents[result["token"]]
        self.assertFalse(incident["awaiting_operation_completion"])
        self.assertFalse(self.manager._ready_for_recovery(incident))
        self.assertNotIn("Plex Media Server", self.handler.started)

        self.handler.start_process("CLI Debrid")
        self.assertTrue(self.manager._ready_for_recovery(incident))

    def test_unexpected_outage_preserves_active_stream(self):
        self.adapter.state = "busy"
        token = self.manager.begin_unplanned("CLI Debrid", "crashed")
        self.assertIsNotNone(token)
        self.assertEqual(self.adapter.guarded, 1)
        self.assertNotIn("Plex Media Server", self.handler.stopped)
        self.assertEqual(self.manager.begin_unplanned("CLI Debrid", "again"), token)

    def test_outage_and_monitor_do_not_mark_a_refused_stop_as_stopped(self):
        self.adapter.state = "busy"
        token = self.manager.begin_unplanned("CLI Debrid", "crashed")
        incident = self.manager.incidents[token]
        state = incident["media_servers"][0]
        self.assertFalse(state["stopped_by_dumb"])

        self.adapter.state = "idle"
        with patch.object(
            self.handler,
            "stop_process",
            return_value=(False, "process group remained active"),
        ):
            self.assertFalse(self.manager._stop_idle_media_if_admitted(token, state))

        current_state = incident["media_servers"][0]
        self.assertFalse(current_state["stopped_by_dumb"])
        self.assertEqual("process group remained active", current_state["stop_error"])
        self.assertTrue(self.manager._is_running("Plex Media Server"))

        self.assertTrue(self.manager._stop_idle_media_if_admitted(token, state))
        current_state = incident["media_servers"][0]
        self.assertTrue(current_state["stopped_by_dumb"])
        self.assertNotIn("stop_error", current_state)

    def test_recovery_failure_retries_without_repeating_critical_notification(self):
        result = self.manager.begin_planned("CLI Debrid", "restart", "safe")
        self.notify_event.reset_mock()
        self.adapter.restore_scan_guard = Mock(
            side_effect=RuntimeError("restore failed")
        )

        self.manager.complete_planned(result["token"], success=True)
        self.manager._recover(result["token"])
        incident = self.manager.incidents[result["token"]]
        self.assertEqual(incident["status"], "recovery_failed")
        self.assertTrue(incident["recovery_failure_notified"])
        self.assertGreater(
            incident["next_recovery_attempt_at"], incident["recovered_at"]
        )
        self.assertEqual(self.notify_event.call_count, 1)

        self.manager._recover(result["token"])
        self.assertEqual(self.notify_event.call_count, 1)

    def test_namespace_migration_holds_recovery_and_idle_stop_mutations(self):
        result = self.manager.begin_planned("CLI Debrid", "restart", "safe")
        self.manager.complete_planned(result["token"], success=True)
        incident = self.manager.incidents[result["token"]]
        state = incident["media_servers"][0]
        state["stopped_by_dumb"] = False
        self.handler.started.clear()
        self.handler.start_process("Plex Media Server")
        self.handler.started.clear()

        with patch.object(
            media_protection,
            "infinidysk_namespace_migration_active",
            return_value=True,
        ):
            recovered = self.manager._recover(result["token"])
            stopped = self.manager._stop_idle_media_if_admitted(result["token"], state)

        self.assertFalse(recovered)
        self.assertFalse(stopped)
        self.assertEqual("waiting_for_recovery", incident["status"])
        self.assertTrue(self.manager.has_blocking_incident())
        self.assertEqual([], self.handler.started)
        self.assertEqual(0, self.adapter.restored)

    def test_plex_library_paths_are_replaced_as_one_exact_set(self):
        section = Mock()
        section.key = "7"
        section.title = "Movies"
        section.locations = ["/mnt/debrid/nzbdav-symlinks/movies"]

        def edit(**kwargs):
            section.locations = list(kwargs["location"])

        section.edit.side_effect = edit
        plex = Mock()
        plex.library.sections.return_value = [section]
        adapter = media_protection.PlexAdapter(
            "plex", "Plex Media Server", {}, {}, self.logger
        )
        with patch.object(adapter, "_connect", return_value=plex):
            self.assertEqual(
                ["/mnt/debrid/nzbdav-symlinks/movies"],
                adapter.library_paths()[0]["paths"],
            )
            changed = adapter.replace_library_paths(
                [
                    {
                        "id": "7",
                        "name": "Movies",
                        "paths": ["/mnt/debrid/infinidysk-symlinks/movies"],
                    }
                ]
            )
        self.assertEqual(1, len(changed))
        section.edit.assert_called_once_with(
            location=["/mnt/debrid/infinidysk-symlinks/movies"]
        )

    def test_plex_library_operations_use_extended_timeout(self):
        adapter = media_protection.PlexAdapter(
            "plex", "Plex Media Server", {}, {}, self.logger
        )
        plex = Mock()
        plex.library.sections.return_value = []

        with patch.object(adapter, "_connect", return_value=plex) as connect:
            adapter.library_paths()

        connect.assert_called_once_with(
            timeout=media_protection.PLEX_LIBRARY_OPERATION_TIMEOUT_SECONDS
        )

    def test_plex_library_timeout_is_accepted_after_exact_verification(self):
        section = Mock()
        section.key = "7"
        section.title = "Movies"
        section.locations = ["/mnt/debrid/nzbdav-symlinks/movies"]
        section.edit.side_effect = media_protection.requests.exceptions.ReadTimeout(
            "slow Plex response"
        )
        plex = Mock()
        plex.library.sections.return_value = [section]
        adapter = media_protection.PlexAdapter(
            "plex", "Plex Media Server", {}, {}, self.logger
        )

        with (
            patch.object(adapter, "_connect_for_library_operation", return_value=plex),
            patch.object(
                adapter, "_wait_for_library_paths", return_value=True
            ) as verify,
        ):
            changed = adapter.replace_library_paths(
                [
                    {
                        "id": "7",
                        "name": "Movies",
                        "paths": ["/mnt/debrid/infinidysk-symlinks/movies"],
                    }
                ]
            )

        self.assertEqual(1, len(changed))
        verify.assert_called_once_with("7", ["/mnt/debrid/infinidysk-symlinks/movies"])

    def test_plex_library_timeout_fails_when_exact_paths_cannot_be_verified(self):
        section = Mock()
        section.key = "7"
        section.title = "Movies"
        section.locations = ["/mnt/debrid/nzbdav-symlinks/movies"]
        section.edit.side_effect = media_protection.requests.exceptions.ReadTimeout(
            "slow Plex response"
        )
        plex = Mock()
        plex.library.sections.return_value = [section]
        adapter = media_protection.PlexAdapter(
            "plex", "Plex Media Server", {}, {}, self.logger
        )

        with (
            patch.object(adapter, "_connect_for_library_operation", return_value=plex),
            patch.object(adapter, "_wait_for_library_paths", return_value=False),
            self.assertRaisesRegex(RuntimeError, "could not be verified"),
        ):
            adapter.replace_library_paths(
                [
                    {
                        "id": "7",
                        "name": "Movies",
                        "paths": ["/mnt/debrid/infinidysk-symlinks/movies"],
                    }
                ]
            )

    def test_jellyfin_library_path_adds_destination_before_removing_source(self):
        adapter = media_protection.MediaBrowserAdapter(
            "jellyfin",
            "Jellyfin Media Server",
            {"port": 8096},
            {"api_key": "secret"},
            self.logger,
        )
        current = ["/mnt/debrid/nzbdav-symlinks/shows"]
        calls = []

        def folders():
            return [{"ItemId": "9", "Name": "Shows", "Locations": list(current)}]

        def request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("params")))
            target = kwargs["params"]["path"]
            if method == "POST":
                current.append(target)
            else:
                current.remove(target)

        with (
            patch.object(adapter, "_virtual_folders", side_effect=folders),
            patch.object(adapter, "_request", side_effect=request),
        ):
            adapter.replace_library_paths(
                [
                    {
                        "id": "9",
                        "name": "Shows",
                        "paths": ["/mnt/debrid/infinidysk-symlinks/shows"],
                    }
                ]
            )
        self.assertEqual(["/mnt/debrid/infinidysk-symlinks/shows"], current)
        self.assertEqual("POST", calls[0][0])
        self.assertEqual("DELETE", calls[1][0])


if __name__ == "__main__":
    unittest.main()
