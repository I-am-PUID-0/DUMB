"""Prowlarr ignores only obsolete generated local Arr waits, without state edits."""

import copy
from contextlib import contextmanager
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from utils.auto_update import Update
from utils.processes import ProcessHandler
from utils.prowlarr_waits import effective_prowlarr_waits


class ProwlarrWaitLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.disabled = {"url": "http://127.0.0.1:8686/ping"}
        self.enabled = {"url": "http://127.0.0.1:8989/ping"}
        self.custom = {"url": "https://indexers.example/ready", "timeout": 2}
        self.service = {
            "enabled": True,
            "process_name": "Prowlarr",
            "config_dir": "/tmp",
            "command": ["fixture-not-executed"],
            "suppress_logging": True,
            "env": {},
            "wait_for_url": [self.disabled, self.enabled, self.custom],
        }
        self.current = {
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "prowlarr": self.service,
            "lidarr": {"instances": {"music": {"enabled": False, "port": 8686}}},
            "sonarr": {"instances": {"shows": {"enabled": True, "port": 8989}}},
        }
        self.manager = SimpleNamespace(
            get=lambda key, default=None: self.current.get(key, default),
            find_key_for_process=lambda _name: ("prowlarr", None),
            get_instance=lambda _instance, key: self.current[key],
        )

    @contextmanager
    def prepared(self):
        handler = object.__new__(ProcessHandler)
        with patch.object(ProcessHandler, "_write_startup_state"):
            handler.init_attributes(Mock())
        handler._check_immediate_exit_and_log = Mock(return_value=(True, None))
        handler._update_running_processes_file = Mock()
        process = Mock(pid=12345)
        process.poll.return_value = None
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
            patch(
                "utils.setup.setup_project",
                create=True,
                side_effect=AssertionError("Prepared start reran setup"),
            ),
            patch(
                "utils.setup.configure_project",
                create=True,
                side_effect=AssertionError("Prepared start changed configuration"),
            ),
            patch("utils.processes._process_identity", return_value={}),
            patch("utils.processes.notify_event"),
            patch("utils.processes.SubprocessLogger"),
            patch("utils.infinidysk_v2_arr_sync.schedule_arr_sync"),
            patch("utils.infinidysk_v2_fuse_tuning.schedule_fuse_tuning"),
            patch("utils.processes.time.sleep"),
            patch("utils.processes.wait_for_urls", return_value=(True, None)) as waits,
            patch("utils.processes.subprocess.Popen", return_value=process) as spawn,
        ):
            yield handler, waits, spawn

    def test_prepared_start_filters_disabled_arr_without_rewriting_saved_configuration(
        self,
    ):
        before = copy.deepcopy(self.current)
        with self.prepared() as (handler, waits, spawn):
            success, error = handler.start_prepared_process("Prowlarr")
            self.assertTrue(success, error)
            self.assertEqual(waits.call_args.args[0], [self.enabled, self.custom])
            spawn.assert_called_once()
        self.assertEqual(self.current, before)

    def test_update_start_uses_same_effective_waits_without_saving_configuration(self):
        before = copy.deepcopy(self.current)
        process = object()
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = Mock(shutting_down=False)
        updater.process_handler.start_process.return_value = (process, None)
        updater._finalize_runtime_snapshot = Mock(return_value=(process, None))
        with (
            patch("utils.auto_update.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.time.sleep") as sleep,
            patch(
                "utils.auto_update.wait_for_urls", return_value=(True, None)
            ) as waits,
            patch(
                "utils.prowlarr_settings.patch_prowlarr_apps",
                create=True,
                return_value=(True, None),
            ),
        ):
            self.assertEqual(
                updater.start_process("Prowlarr", self.service, "prowlarr", None),
                (process, None),
            )
            self.assertEqual(waits.call_args.args[0], [self.enabled, self.custom])
            self.assertNotIn((5,), [call.args for call in sleep.call_args_list])
        self.assertEqual(self.current, before)

    def test_all_arrs_disabled_skips_waits_during_prepared_recovery(self):
        self.current["sonarr"]["instances"]["shows"]["enabled"] = False
        self.service["wait_for_url"] = [self.disabled, self.enabled]
        before = copy.deepcopy(self.current)
        with self.prepared() as (handler, waits, spawn):
            self.assertTrue(handler.start_prepared_process("Prowlarr")[0])
            waits.assert_not_called()
            spawn.assert_called_once()
        self.assertEqual(self.current, before)

    def test_non_prowlarr_prepared_start_keeps_its_explicit_dependencies(self):
        self.current["example"] = self.service
        self.manager.find_key_for_process = lambda _name: ("example", None)
        with self.prepared() as (handler, waits, _spawn):
            self.assertTrue(handler.start_prepared_process("Prowlarr")[0])
            self.assertEqual(waits.call_args.args[0], self.service["wait_for_url"])

    def test_custom_auth_timeout_or_other_probe_fields_are_preserved(self):
        rows = [
            {**self.disabled, "auth": ["reserved-user", "reserved-password"]},
            {**self.disabled, "timeout": 2},
            {**self.disabled, "probe_method": "HEAD"},
            {"url": "http://external.example:8686/ping"},
            {"url": "http://127.0.0.1:8686/other"},
            {"url": "http://127.0.0.1:8687/ping"},
            {"url": "https://127.0.0.1:8686/ping"},
            "http://127.0.0.1:8686/ping",
            None,
        ]
        original = copy.deepcopy(rows)
        self.assertEqual(effective_prowlarr_waits(rows, self.manager.get), original)
        self.assertEqual(rows, original)

    def test_shared_or_unknown_owner_enable_state_keeps_dependency(self):
        for enabled in (True, None, "false", 0):
            with self.subTest(enabled=enabled):
                self.current["radarr"] = {
                    "instances": {"other": {"enabled": enabled, "port": 8686}}
                }
                self.assertEqual(
                    effective_prowlarr_waits([self.disabled], self.manager.get),
                    [self.disabled],
                )

    def test_exact_custom_base_and_local_aliases_match_without_url_normalization(self):
        for host in ("127.0.0.1", "localhost", "[::1]"):
            with self.subTest(host=host):
                self.current["lidarr"]["instances"]["music"].update(
                    host=host, base_url="/music"
                )
                generated = {"url": f"http://{host}:8686/music/ping"}
                custom = {"url": f"http://{host}:8686/music//ping"}
                self.assertEqual(
                    effective_prowlarr_waits([generated, custom], self.manager.get),
                    [custom],
                )

    def test_malformed_or_external_managed_config_does_not_authorize_removal(self):
        original = copy.deepcopy(self.current["lidarr"]["instances"]["music"])
        for changes in (
            {"enabled": None},
            {"port": True},
            {"port": "invalid"},
            {"port": 0},
            {"port": 65536},
            {"host": "external.example"},
            {"base_url": "/music?target=elsewhere"},
        ):
            with self.subTest(changes=changes):
                self.current["lidarr"]["instances"]["music"] = {**original, **changes}
                self.assertEqual(
                    effective_prowlarr_waits([self.disabled], self.manager.get),
                    [self.disabled],
                )

    def test_all_matching_owners_must_be_explicitly_disabled(self):
        self.current["radarr"] = {
            "instances": {"other": {"enabled": False, "port": 8686}}
        }
        self.assertEqual(
            effective_prowlarr_waits([self.disabled], self.manager.get), []
        )
        del self.current["lidarr"]["instances"]["music"]["enabled"]
        self.assertEqual(
            effective_prowlarr_waits([self.disabled], self.manager.get), [self.disabled]
        )

    def test_non_list_wait_shapes_and_returned_custom_data_remain_independent(self):
        for value in (
            "http://127.0.0.1:8686/ping",
            {**self.disabled, "timeout": 2},
            None,
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    effective_prowlarr_waits(value, self.manager.get), value
                )
        result = effective_prowlarr_waits([self.custom], self.manager.get)
        result[0]["timeout"] = 99
        self.assertEqual(self.custom["timeout"], 2)


if __name__ == "__main__":
    unittest.main()
