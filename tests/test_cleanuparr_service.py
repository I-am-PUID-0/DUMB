"""Managed multi-instance, update interruption and startup setup boundaries."""

import copy
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import validate

from utils import setup
from utils.auto_update import Update
from utils.cleanuparr_installer import CleanuparrInstallError
from utils.cleanuparr_runtime import prepare_cleanuparr_configuration
from utils.cleanuparr_startup import CleanuparrStartup, schedule_cleanuparr_setup
from utils.integration_result import ActionResult

ROOT = Path(__file__).resolve().parents[1]


class CleanuparrServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-service-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        self.instance = copy.deepcopy(defaults["cleanuparr"]["instances"]["Default"])
        self.instance.update(
            enabled=True,
            runtime_dir=str(self.root / "program"),
            config_dir=str(self.root / "state"),
        )
        self.other = {
            **copy.deepcopy(self.instance),
            "process_name": "Cleanuparr Usenet",
            "runtime_dir": str(self.root / "other-program"),
            "config_dir": str(self.root / "other-state"),
            "port": 11012,
        }
        config = {
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "postgres": {},
            "cleanuparr": {
                "instances": {"Default": self.instance, "Usenet": self.other}
            },
        }
        self.manager = SimpleNamespace(
            config=config,
            get=lambda key, default=None: config.get(key, default),
            save_config=Mock(),
        )

    def test_optional_defaults_schema_and_source_dispatch_remain_aligned(self):
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        validate(defaults, schema)
        instance = defaults["cleanuparr"]["instances"]["Default"]
        self.assertFalse(instance["enabled"])
        self.assertTrue(instance["auto_setup"])
        self.assertTrue(instance["setup_safe_mode"])
        self.assertIsNone(instance["arr_instances"])
        self.assertIsNone(instance["downloader_instances"])
        self.assertIn("cleanuparr", setup.SERVICE_MANAGED_SOURCE_KEYS)
        self.assertIn("cleanuparr", setup.COMMIT_PIN_SERVICE_KEYS)

    def test_targeted_configure_does_not_change_or_install_sibling(self):
        other = copy.deepcopy(self.other)
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch(
                "utils.cleanuparr_installer.remember_cleanuparr_runtime",
                return_value={"accepted": True},
            ),
            patch("utils.cleanuparr_installer.install_cleanuparr_runtime") as install,
            patch("utils.cleanuparr_postgres.configure_cleanuparr_postgres_runtime"),
            patch(
                "utils.cleanuparr_runtime.prepare_cleanuparr_configuration",
                return_value={"env": {"PORT": "11011"}},
            ) as prepare,
        ):
            success, error = setup.setup_cleanuparr(
                Mock(), configure_only=True, target_instance_name="Default"
            )
        self.assertTrue(success, error)
        install.assert_not_called()
        prepare.assert_called_once()
        self.assertEqual(self.other, other)

    def test_missing_runtime_in_configure_phase_is_nonmutating(self):
        before = copy.deepcopy(self.instance)
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch(
                "utils.cleanuparr_installer.remember_cleanuparr_runtime",
                return_value=None,
            ),
            patch("utils.cleanuparr_installer.install_cleanuparr_runtime") as install,
            patch("utils.cleanuparr_postgres.configure_cleanuparr_postgres_runtime"),
            patch(
                "utils.cleanuparr_runtime.prepare_cleanuparr_configuration"
            ) as prepare,
        ):
            success, _ = setup.setup_cleanuparr(
                Mock(), configure_only=True, target_instance_name="Default"
            )
        self.assertFalse(success)
        install.assert_not_called()
        prepare.assert_not_called()
        self.assertEqual(self.instance, before)

    def test_native_state_preparation_never_changes_program_ownership(self):
        runtime = Path(self.instance["runtime_dir"])
        runtime.mkdir()
        marker = runtime / "preserve"
        marker.write_text("program")
        before = runtime.stat()
        with patch("utils.user_management._filesystem_type", return_value="ext4"):
            launch = prepare_cleanuparr_configuration(
                self.instance, self.manager.config
            )
        self.assertEqual(runtime.stat().st_uid, before.st_uid)
        self.assertEqual(marker.read_text(), "program")
        self.assertEqual(launch["env"]["DOTNET_RUNNING_IN_CONTAINER"], "false")
        self.assertTrue(Path(launch["config_dir"]).is_dir())

    def test_native_file_cannot_silently_override_the_managed_private_listener(self):
        self.instance["bind_address"] = "127.0.0.1"
        state = Path(self.instance["config_dir"])
        state.mkdir(mode=0o700)
        native = state / "cleanuparr.json"
        native.write_text(json.dumps({"BIND_ADDRESS": "0.0.0.0"}))
        original = native.read_bytes()
        with patch("utils.user_management._filesystem_type", return_value="ext4"):
            with self.assertRaisesRegex(ValueError, "managed listener"):
                prepare_cleanuparr_configuration(self.instance, self.manager.config)
        self.assertEqual(native.read_bytes(), original)

    def test_native_private_listener_is_preserved_when_explicitly_selected(self):
        self.instance["bind_address"] = "127.0.0.1"
        state = Path(self.instance["config_dir"])
        state.mkdir(mode=0o700)
        native = state / "cleanuparr.json"
        native.write_text(json.dumps({"BIND_ADDRESS": "127.0.0.1"}))
        original = native.read_bytes()
        with patch("utils.user_management._filesystem_type", return_value="ext4"):
            launch = prepare_cleanuparr_configuration(
                self.instance, self.manager.config
            )
        self.assertEqual(launch["env"]["BIND_ADDRESS"], "127.0.0.1")
        self.assertEqual(native.read_bytes(), original)

    def test_native_file_private_bind_is_not_overwritten_by_public_default(self):
        state = Path(self.instance["config_dir"])
        state.mkdir(mode=0o700)
        native = state / "cleanuparr.json"
        native.write_text(json.dumps({"BIND_ADDRESS": "127.0.0.1"}))
        original = native.read_bytes()
        with patch("utils.user_management._filesystem_type", return_value="ext4"):
            with self.assertRaisesRegex(ValueError, "managed listener"):
                prepare_cleanuparr_configuration(self.instance, self.manager.config)
        self.assertEqual(native.read_bytes(), original)

    def test_candidate_build_failure_does_not_stop_running_instance(self):
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = Mock()
        updater.process_handler.process_names = {"Cleanuparr"}
        updater.process_handler.setup_tracker = {"Cleanuparr"}
        updater.process_handler.setup_tracker_lock = threading.Lock()
        updater.stop_process = Mock()
        updater.start_process = Mock()
        with (
            patch(
                "utils.auto_update.cleanuparr_target_status",
                return_value={"installed": False},
            ),
            patch(
                "utils.auto_update.install_cleanuparr_runtime",
                side_effect=CleanuparrInstallError("candidate failed"),
            ),
            patch("utils.auto_update.configure_project") as configure,
        ):
            success, error = updater._update_cleanuparr(
                "Cleanuparr", self.instance, "cleanuparr", "Default"
            )
        self.assertFalse(success)
        self.assertIn("candidate failed", error)
        updater.stop_process.assert_not_called()
        updater.start_process.assert_not_called()
        configure.assert_not_called()
        self.assertEqual(updater.process_handler.setup_tracker, {"Cleanuparr"})


class CleanuparrStartupTests(unittest.TestCase):
    def setUp(self):
        self.native = {
            "enabled": True,
            "auto_setup": True,
            "process_name": "Cleanuparr",
        }
        self.configuration = {"cleanuparr": {"instances": {"Default": self.native}}}
        self.manager = SimpleNamespace(
            config=self.configuration, get=lambda key: self.configuration.get(key)
        )
        self.handler = SimpleNamespace(
            process_names={}, shutting_down=False, _prefixed_name=lambda value: value
        )
        self.coordinator = CleanuparrStartup(self.handler, self.manager)

    def test_stopped_enabled_service_is_never_bootstrapped(self):
        with patch("utils.cleanuparr_settings.patch_cleanuparr_config") as patch_native:
            self.coordinator.run()
        patch_native.assert_not_called()

    def test_running_native_readiness_failure_schedules_bounded_retry(self):
        self.handler.process_names["Cleanuparr"] = Mock(poll=Mock(return_value=None))
        outcome = ActionResult(
            action_id="fixture",
            service_key="cleanuparr",
            action="arr_links",
            execution="waiting_dependency",
            retryable=True,
        )

        def reconcile(results, **kwargs):
            results.append(outcome)
            self.assertEqual(
                set(kwargs["configuration"]["cleanuparr"]["instances"]), {"Default"}
            )
            return False, "waiting"

        with (
            patch(
                "utils.cleanuparr_settings.patch_cleanuparr_config",
                side_effect=reconcile,
            ),
            patch.object(self.coordinator.retry, "schedule") as schedule,
        ):
            self.coordinator.run()
        schedule.assert_called_once()
        self.assertEqual(self.coordinator.last_results, [outcome])

    def test_manual_setup_optout_never_creates_a_startup_worker(self):
        self.native["auto_setup"] = False
        self.assertFalse(
            schedule_cleanuparr_setup(self.handler, "cleanuparr", self.manager)
        )
        self.assertFalse(hasattr(self.handler, "_cleanuparr_startup"))


if __name__ == "__main__":
    unittest.main()
