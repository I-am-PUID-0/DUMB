import os
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

config_loader = types.ModuleType("utils.config_loader")
config_loader.CONFIG_MANAGER = types.SimpleNamespace(
    get=lambda *args, **kwargs: {},
    find_key_for_process=lambda process_name: (None, None),
    get_instance=lambda instance_name, key: None,
)
sys.modules["utils.config_loader"] = config_loader

from api.api_state import APIState


class APIStateHelperTests(unittest.TestCase):
    def test_health_batch_expires_and_invalidates_on_process_replacement(self):
        state = self._state()
        state._health_snapshot_lock = threading.Lock()
        state._health_snapshot = (None, 0.0, [])
        running = {"worker": 1}
        state._refresh_status_cache = lambda: running
        with (
            patch.object(
                state,
                "_build_health_snapshot",
                side_effect=lambda rows: list(rows.values()),
            ) as build,
            patch("api.api_state.time.monotonic", side_effect=[0, 0.1, 0.2, 0.8, 0.8]),
        ):
            self.assertEqual(state.get_running_status_snapshot(True), [1])
            self.assertEqual(state.get_running_status_snapshot(True), [1])
            running = {"worker": 2}
            self.assertEqual(state.get_running_status_snapshot(True), [2])
            self.assertEqual(state.get_running_status_snapshot(True), [2])
            self.assertEqual(build.call_count, 3)

    def test_replacement_during_read_does_not_cache_old_data_as_current(self):
        state = self._state()
        state._status_cache = (None, {})
        with (
            patch.object(state, "_get_status_mtime", side_effect=[1, 2, 2]),
            patch.object(
                state, "_load_status_from_file", side_effect=[{"old": 1}, {"new": 2}]
            ) as read,
        ):
            self.assertEqual(state._refresh_status_cache(), {"old": 1})
            self.assertEqual(state._refresh_status_cache(), {"new": 2})
            self.assertEqual(state._refresh_status_cache(), {"new": 2})
            self.assertEqual(read.call_count, 2)

    def _state(self):
        state = APIState.__new__(APIState)
        state._update_cache = {}
        state._update_cache_lock = threading.Lock()
        state._update_notices = {
            "applied": [],
            "info": [],
            "project_statuses": {},
        }
        state._update_notices_lock = threading.Lock()
        state._save_update_notices = lambda: None
        return state

    def test_current_dumb_version_prefers_environment(self):
        state = self._state()

        with patch.dict(os.environ, {"DUMB_VERSION": "dev-abc1234"}, clear=False):
            self.assertEqual(state._current_dumb_version(), "dev-abc1234")

    def test_current_dumb_version_reads_project_metadata(self):
        state = self._state()

        def fake_project_version(path, default="0.0.0"):
            if path == "/tmp/project/pyproject.toml":
                return "2.6.1"
            return default

        with patch.dict(os.environ, {"DUMB_VERSION": ""}, clear=False):
            with patch("os.getcwd", return_value="/tmp/project"):
                with patch("api.api_state.get_project_version", fake_project_version):
                    self.assertEqual(state._current_dumb_version(), "2.6.1")

    def test_version_classifiers(self):
        state = self._state()

        self.assertTrue(state._is_dev_version("2.5.0-dev.1"))
        self.assertTrue(state._is_dev_version("v2.5.0-dev.1"))
        self.assertFalse(state._is_dev_version("2.5.0"))
        self.assertTrue(state._is_release_version("2.5.0"))
        self.assertTrue(state._is_release_version("v2.5.0"))
        self.assertFalse(state._is_release_version("2.5.0-dev.1"))
        self.assertEqual(state._branch_commit_marker("dev-abcdef1"), "abcdef1")
        self.assertIsNone(state._branch_commit_marker("2.5.0"))

    def test_pending_recovery_visible_in_single_and_batch_health(self):
        state = self._state()
        state._refresh_status_cache = lambda: {"Example": 42}
        stats = {
            "recovery": {"state": "deferred", "reason": "Sustained resource pressure"}
        }
        state.process_handler = types.SimpleNamespace(
            get_restart_stats=lambda name: stats,
            get_process_health=lambda name, pid: {
                "healthy": True,
                "status": "healthy",
                "reason": None,
            },
        )
        for result in (
            state.get_status_details("Example", include_health=True),
            state._build_health_snapshot({"Example": 42})[0],
        ):
            self.assertEqual(result["health_status"], "degraded")
            self.assertEqual(result["health_reason"], stats["recovery"]["reason"])
            self.assertEqual(result["restart"], stats)
        stats["recovery"]["state"] = "recovered"
        self.assertEqual(
            state.get_status_details("Example", include_health=True)["health_status"],
            "healthy",
        )

    def test_get_status_details_checks_dumb_api_current_process_health(self):
        state = self._state()
        state._refresh_status_cache = lambda: {}
        state.process_handler = types.SimpleNamespace(
            get_restart_stats=lambda process_name: {"process_name": process_name},
            get_process_health=lambda process_name, pid: {
                "status": "degraded",
                "healthy": True,
                "reason": "Application dependency is degraded",
                "details": {
                    "probe": "application",
                    "components": [
                        {"name": "provider", "status": "degraded"},
                    ],
                },
            },
        )

        with patch("api.api_state.os.getpid", return_value=4321):
            details = state.get_status_details("DUMB API", include_health=True)

        self.assertEqual(details["status"], "running")
        self.assertTrue(details["healthy"])
        self.assertEqual(details["health_status"], "degraded")
        self.assertEqual(
            details["health_reason"],
            "Application dependency is degraded",
        )
        self.assertEqual(
            details["health_details"]["components"],
            [{"name": "provider", "status": "degraded"}],
        )
        self.assertEqual(details["restart"], {"process_name": "DUMB API"})

    def test_status_cache_keeps_last_valid_snapshot_when_file_is_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "running_processes.json"
            status_path.write_text(json.dumps({"Radarr": 4321}), encoding="utf-8")
            state = APIState.__new__(APIState)
            state.logger = types.SimpleNamespace(error=lambda *_args: None)
            state.status_file_path = str(status_path)
            state._status_cache = (None, {})
            state._status_mtime = None

            self.assertEqual({"Radarr": 4321}, state._refresh_status_cache())
            last_good_mtime = status_path.stat().st_mtime_ns

            status_path.write_text('{"Radarr":', encoding="utf-8")
            os.utime(
                status_path,
                ns=(last_good_mtime + 1_000_000_000, last_good_mtime + 1_000_000_000),
            )
            self.assertEqual({"Radarr": 4321}, state._refresh_status_cache())
            self.assertEqual("running", state.get_status("Radarr"))

            invalid_shape_mtime = status_path.stat().st_mtime_ns
            status_path.write_text("[]", encoding="utf-8")
            os.utime(
                status_path,
                ns=(
                    invalid_shape_mtime + 1_000_000_000,
                    invalid_shape_mtime + 1_000_000_000,
                ),
            )
            self.assertEqual({"Radarr": 4321}, state._refresh_status_cache())

    def test_status_cache_reloads_when_file_changes_during_snapshot_read(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "running_processes.json"
            status_path.write_text(json.dumps({"Radarr": 4321}), encoding="utf-8")
            state = APIState.__new__(APIState)
            state.logger = types.SimpleNamespace(error=lambda *_args: None)
            state.status_file_path = str(status_path)
            state._status_cache = (None, {})
            state._status_mtime = None
            original_load = state._load_status_from_file

            def replace_status_after_read():
                snapshot = original_load()
                changed_mtime = status_path.stat().st_mtime_ns + 1_000_000_000
                status_path.write_text(json.dumps({"Sonarr": 8765}), encoding="utf-8")
                os.utime(status_path, ns=(changed_mtime, changed_mtime))
                return snapshot

            state._load_status_from_file = replace_status_after_read

            self.assertEqual({"Radarr": 4321}, state._refresh_status_cache())
            state._load_status_from_file = original_load
            self.assertEqual({"Sonarr": 8765}, state._refresh_status_cache())
            self.assertEqual("stopped", state.get_status("Radarr"))

    def test_first_run_update_notice_uses_release_url_for_release_version(self):
        state = self._state()
        state._update_notices_file_existed = False
        state._current_dumb_version = lambda: "2.5.0"

        state._ensure_first_run_update_notice()

        notice = state.get_update_notices()["info"][0]
        self.assertEqual(notice["id"], "update-notices-intro:2.5.0")
        self.assertEqual(
            notice["release_url"],
            "https://github.com/I-am-PUID-0/DUMB/releases/tag/2.5.0",
        )
        self.assertEqual(notice["notes_label"], "Release notes")

    def test_first_run_update_notice_uses_commit_url_for_branch_marker(self):
        state = self._state()
        state._update_notices_file_existed = False
        state._current_dumb_version = lambda: "dev-abcdef1"

        state._ensure_first_run_update_notice()

        notice = state.get_update_notices()["info"][0]
        self.assertEqual(
            notice["release_url"], "https://github.com/I-am-PUID-0/DUMB/commit/abcdef1"
        )
        self.assertEqual(notice["notes_label"], "View commit")

    def test_updated_status_records_applied_notice_from_previous_available_version(
        self,
    ):
        state = self._state()
        state.set_update_status(
            "Radarr",
            {
                "status": "available",
                "current_version": "1.0.0",
                "available_version": "1.1.0",
                "checked_at": 100,
            },
        )

        state.set_update_status(
            "Radarr", {"status": "updated", "message": "Updated Radarr."}
        )

        status = state.get_update_status("radarr")
        self.assertEqual(status["previous_version"], "1.0.0")
        self.assertEqual(status["current_version"], "1.1.0")
        notice = state.get_update_notices()["applied"][0]
        self.assertEqual(notice["process_name"], "Radarr")
        self.assertEqual(notice["previous_version"], "1.0.0")
        self.assertEqual(notice["current_version"], "1.1.0")

    def test_project_update_status_is_retained_by_backend(self):
        state = self._state()

        state.set_update_status(
            "DUMB API",
            {
                "status": "update_available",
                "current_version": "2.1.0",
                "available_version": "2.4.0",
                "releases_behind": 3,
                "checked_at": 100,
            },
        )

        retained = state._update_notices["project_statuses"]["dumbapi"]
        self.assertEqual("update_available", retained["status"])
        self.assertEqual(3, retained["releases_behind"])

        restarted = self._state()
        restarted._update_notices["project_statuses"] = {"dumbapi": retained}
        restarted._restore_project_update_statuses()
        self.assertEqual(
            "2.4.0",
            restarted.get_update_status("DUMB API")["available_version"],
        )

    def test_project_update_status_retains_configured_source_evidence(self):
        state = self._state()
        state._is_project_update_process = lambda name: True
        state._persist_project_update_status(
            "DUMB Frontend",
            {
                "process_name": "DUMB Frontend",
                "status": "update_available",
                "current_version": "dev-abcdef12",
                "available_version": "dev-fedcba98",
                "configured_target_kind": "branch",
                "configured_target_installed": False,
                "unrelated_secret": "must not persist",
            },
        )
        retained = state._update_notices["project_statuses"]["dumbfrontend"]
        self.assertEqual("branch", retained["configured_target_kind"])
        self.assertIs(False, retained["configured_target_installed"])
        self.assertNotIn("unrelated_secret", retained)
        restarted = self._state()
        restarted._update_notices["project_statuses"] = {"dumbfrontend": retained}
        restarted._restore_project_update_statuses()
        self.assertEqual(
            "branch",
            restarted.get_update_status("DUMB Frontend")["configured_target_kind"],
        )

    def test_failed_project_recheck_keeps_known_available_notice(self):
        state = self._state()
        state.set_update_status(
            "DUMB Frontend",
            {
                "status": "update_available",
                "current_version": "1.70.0",
                "available_version": "1.80.0",
            },
        )

        with patch("api.api_state.notify_event"):
            state.set_update_status(
                "DUMB Frontend",
                {"status": "error", "message": "GitHub unavailable"},
            )

        status = state.get_update_status("DUMB Frontend")
        self.assertEqual("update_available", status["status"])
        self.assertEqual("1.80.0", status["available_version"])
        self.assertEqual("GitHub unavailable", status["last_check_error"])

    def test_project_schedule_refresh_keeps_retained_terminal_result(self):
        state = self._state()
        state.set_update_status(
            "DUMB Frontend",
            {
                "status": "update_available",
                "current_version": "1.70.0",
                "available_version": "1.80.0",
                "checked_at": 100,
            },
        )

        state.set_update_status(
            "DUMB Frontend",
            {
                "status": "scheduled",
                "next_check_at": 500,
                "auto_update_enabled": True,
            },
        )

        status = state.get_update_status("DUMB Frontend")
        self.assertEqual("update_available", status["status"])
        self.assertEqual("1.80.0", status["available_version"])
        self.assertEqual(500, status["next_check_at"])


if __name__ == "__main__":
    unittest.main()
