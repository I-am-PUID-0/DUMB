"""Manual-only SABnzbd service lifecycle and preservation contracts."""

import copy
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import ValidationError, validate

from utils import setup, user_management
from utils.auto_update import Update
from utils.sabnzbd_installer import SABnzbdInstallError
from utils.service_health import ServiceHealthMonitor
from utils.service_reset import build_service_reset_preview, execute_service_reset
from utils.versions import Versions

ROOT = Path(__file__).resolve().parents[1]


def _private_module(name):
    # Older router fixtures replace shared imports during discovery. Inspect
    # the production catalogs privately instead of extending those global stubs.
    spec = importlib.util.spec_from_file_location(
        f"_sabnzbd_{name}", ROOT / "utils" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ResetConfigManager:
    def __init__(self, root, defaults, config):
        self.default_config_path = str(root / "defaults.json")
        self.file_path = str(root / "controller.json")
        self.config = copy.deepcopy(config)
        Path(self.default_config_path).write_text(json.dumps(defaults))
        self.save_config()

    def find_key_for_process(self, process_name):
        for key, config in self.config.items():
            if isinstance(config, dict) and config.get("process_name") == process_name:
                return key, None
        return None, None

    def save_config(self):
        Path(self.file_path).write_text(json.dumps(self.config))


class SABnzbdServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="dumb-sabnzbd-service-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        self.config = copy.deepcopy(self.defaults["sabnzbd"])
        self.config.update(
            enabled=True,
            runtime_dir=str(self.root / "runtime"),
            config_dir=str(self.root / "state"),
            config_file=str(self.root / "state/sabnzbd.ini"),
            log_file=str(self.root / "state/logs/sabnzbd.log"),
        )
        self.controller = {
            "sabnzbd": self.config,
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "radarr": {"instances": {"Streaming": {"enabled": True}}},
        }
        self.manager = SimpleNamespace(
            get=lambda key, default=None: self.controller.get(key, default),
            save_config=Mock(),
        )
        dependency_patch = patch.object(setup, "validate_sabnzbd_dependencies")
        self.dependency_guard = dependency_patch.start()
        self.addCleanup(dependency_patch.stop)

    def _updater(self):
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = Mock()
        updater.process_handler.process_names = {
            "SABnzbd": SimpleNamespace(pid=321, poll=lambda: 0)
        }
        updater.process_handler._process_group_alive = Mock(return_value=False)
        updater.process_handler.setup_tracker = {"SABnzbd"}
        updater.process_handler.setup_tracker_lock = threading.Lock()
        updater.stop_process = Mock()
        updater.start_process = Mock(return_value=(Mock(), None))
        return updater

    @staticmethod
    def _target(installed=False):
        return {
            "selector": "latest",
            "installed": installed,
            "current_version": "5.1.2",
            "available_version": "5.1.3",
            "release_tag": "5.1.3",
            "current_commit_sha": "b" * 40,
            "commit_sha": "a" * 40,
        }

    def test_defaults_schema_and_manual_only_role(self):
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        validate(self.defaults, schema)
        validate(self.config, schema["properties"]["sabnzbd"])
        self.assertFalse(self.defaults["sabnzbd"]["enabled"])
        self.assertFalse(self.defaults["sabnzbd"]["auto_update"])
        self.assertIn("sabnzbd", setup.SERVICE_MANAGED_SOURCE_KEYS)
        self.assertIn("sabnzbd", setup.COMMIT_PIN_SERVICE_KEYS)
        for forbidden in ("api_key", "servers", "categories", "core_service"):
            self.assertNotIn(forbidden, self.defaults["sabnzbd"])
        catalog = _private_module("arrangement_catalog")
        self.assertIn("sabnzbd", catalog.OPTIONAL_KEYS)
        self.assertNotIn("sabnzbd", catalog.CORE_KEYS)
        self.assertTrue(catalog.MANUAL_TASKS["sabnzbd"])
        providers = _private_module("arrangement_providers")
        self.assertNotIn("sabnzbd", providers.PROVIDERS)

    def test_source_schema_accepts_full_pins_and_rejects_partial_pins(self):
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        service_schema = schema["properties"]["sabnzbd"]
        validate(
            {**self.config, "branch_enabled": True, "branch": "master"}, service_schema
        )
        validate({**self.config, "commit_sha": "A" * 40}, service_schema)
        for value in ("abc123", "refs/heads/master", "g" * 40):
            with self.subTest(commit_sha=value):
                with self.assertRaises(ValidationError):
                    validate({**self.config, "commit_sha": value}, service_schema)

    def test_optional_api_exposes_manual_setup_without_core_dependencies(self):
        # The legacy process-router fixture permanently installs module stubs.
        # Keep it in a short-lived child so this suite cannot poison discovery.
        script = r"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from tests.test_process_update_notices import process_router as router
root = Path.cwd()
manager = SimpleNamespace(default_config_path=str(root / "utils/dumb_config.json"), config={})
with patch.object(router, "CONFIG_MANAGER", manager):
    response = asyncio.run(router.get_optional_services(logger=Mock(), core_service=None, optional_services=[]))
service = next(item for item in response["optional_services"] if item["key"] == "sabnzbd")
assert service["service_options"]["port"] == 8085
assert service["service_options"]["config_dir"] == "/sabnzbd"
assert not service["supports_instances"]
assert "manual" in service["description"].lower()
assert "sabnzbd" in router.OPTIONAL_POST_CORE
assert "sabnzbd" not in router._POSTGRES_REQUIRED_OPTIONALS
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_disabled_and_invalid_setup_do_not_install_or_write_state(self):
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "install_sabnzbd_runtime") as install,
            patch.object(setup, "configure_sabnzbd") as configure,
        ):
            self.config["enabled"] = False
            self.assertEqual(setup.setup_sabnzbd(Mock()), (True, None))
            self.config["enabled"] = True
            success, message = setup.setup_sabnzbd(
                Mock(), install_only=True, configure_only=True
            )
        self.assertFalse(success)
        self.assertIn("phase", message)
        install.assert_not_called()
        configure.assert_not_called()
        self.assertFalse(Path(self.config["config_dir"]).exists())

    def test_missing_runtime_configure_phase_never_installs_or_writes_state(self):
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "sabnzbd_runtime_ready", return_value=False),
            patch.object(setup, "install_sabnzbd_runtime") as install,
            patch.object(setup, "configure_sabnzbd") as configure,
        ):
            success, message = setup.setup_sabnzbd(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("install phase", message)
        install.assert_not_called()
        configure.assert_not_called()
        self.manager.save_config.assert_not_called()
        self.assertFalse(Path(self.config["config_dir"]).exists())

    def test_install_only_does_not_configure_native_settings(self):
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "sabnzbd_runtime_ready", return_value=False),
            patch.object(setup, "install_sabnzbd_runtime") as install,
            patch.object(setup, "configure_sabnzbd") as configure,
        ):
            success, message = setup.setup_sabnzbd(Mock(), install_only=True)
        self.assertTrue(success, message)
        install.assert_called_once_with(self.config)
        configure.assert_not_called()
        self.assertFalse(Path(self.config["config_dir"]).exists())

    def test_existing_runtime_still_requires_working_native_download_tools(self):
        self.dependency_guard.side_effect = SABnzbdInstallError(
            "SABnzbd requires official unrar and par2; update the runtime image."
        )
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "sabnzbd_runtime_ready", return_value=True),
            patch.object(setup, "sabnzbd_runtime_matches_selection", return_value=True),
            patch.object(setup, "install_sabnzbd_runtime") as install,
            patch.object(setup, "configure_sabnzbd") as configure,
        ):
            success, message = setup.setup_sabnzbd(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("unrar and par2", message)
        self.dependency_guard.assert_called_once_with()
        install.assert_not_called()
        configure.assert_not_called()
        self.assertFalse(Path(self.config["config_dir"]).exists())

    def test_configuration_preserves_servers_folders_keys_and_streaming_policy(self):
        native = Path(self.config["config_file"])
        native.parent.mkdir()
        native.write_text(
            "[misc]\napi_key = keep-native-key\ndownload_dir = /downloads/incomplete\n"
            "complete_dir = /downloads/finished\n[servers]\n[[example]]\n"
            "host = news.example.com\npassword = keep-native-password\n"
            "[categories]\n[[movies]]\ndir = movies\n"
        )
        streaming_before = copy.deepcopy(self.controller["radarr"])
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "sabnzbd_runtime_ready", return_value=True),
            patch.object(setup, "sabnzbd_runtime_matches_selection", return_value=True),
            patch.object(setup, "install_sabnzbd_runtime") as install,
            patch.object(setup.os, "chown") as chown,
            patch.object(setup, "_chown_recursive_if_needed") as recursive,
        ):
            success, message = setup.setup_sabnzbd(Mock(), configure_only=True)
        self.assertTrue(success, message)
        install.assert_not_called()
        recursive.assert_not_called()
        self.assertEqual(
            [call.args[0] for call in chown.call_args_list],
            [str(native.parent), str(native)],
        )
        self.assertEqual(self.controller["radarr"], streaming_before)
        content = native.read_text()
        for expected in (
            "api_key = keep-native-key",
            "password = keep-native-password",
            "download_dir = /downloads/incomplete",
            "complete_dir = /downloads/finished",
            "[categories]\n[[movies]]\ndir = movies\n",
            "url_base = /sabnzbd",
        ):
            self.assertIn(expected, content)
        self.assertEqual(self.config["env"]["HOME"], str(native.parent))

    def test_failed_controller_save_restores_memory(self):
        before = copy.deepcopy(self.config)
        self.manager.save_config.side_effect = OSError("fixture save failure")
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "sabnzbd_runtime_ready", return_value=True),
            patch.object(setup, "sabnzbd_runtime_matches_selection", return_value=True),
            patch.object(setup.os, "chown"),
        ):
            success, message = setup.setup_sabnzbd(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("fixture save failure", message)
        self.assertEqual(self.config, before)

    def test_offline_startup_reuses_matching_release_branch_or_commit(self):
        updater = self._updater()
        for selector, changes in (
            ("latest", {}),
            ("branch:master", {"branch_enabled": True}),
            ("commit:" + "a" * 40, {"commit_sha": "a" * 40}),
        ):
            with self.subTest(selector=selector):
                self.config.update(branch_enabled=False, commit_sha="")
                self.config.update(changes)
                with (
                    patch("utils.auto_update.sabnzbd_runtime_ready", return_value=True),
                    patch(
                        "utils.auto_update.sabnzbd_runtime_matches_selection",
                        return_value=True,
                    ) as matches,
                    patch("utils.auto_update.sabnzbd_target_status") as online,
                ):
                    needs_install = updater._should_run_install_phase_for_preinstalled(
                        "SABnzbd", "sabnzbd", None, self.config
                    )
                self.assertFalse(needs_install)
                matches.assert_called_once_with(self.config["runtime_dir"], selector)
                online.assert_not_called()

    def test_candidate_build_failure_does_not_interrupt_running_downloader(self):
        updater = self._updater()
        with (
            patch(
                "utils.auto_update.sabnzbd_target_status", return_value=self._target()
            ),
            patch(
                "utils.auto_update.install_sabnzbd_runtime",
                side_effect=SABnzbdInstallError("candidate fixture failed"),
            ),
            patch("utils.auto_update.configure_project") as configure,
        ):
            success, message = updater.update_check(
                "SABnzbd", self.config, "sabnzbd", None
            )
        self.assertFalse(success)
        self.assertIn("candidate fixture failed", message)
        updater.stop_process.assert_not_called()
        updater.start_process.assert_not_called()
        configure.assert_not_called()
        self.assertEqual(updater.process_handler.setup_tracker, {"SABnzbd"})

    def test_configured_sources_validate_before_activation_without_touching_native_state(
        self,
    ):
        native = Path(self.config["config_file"])
        native.parent.mkdir()
        native.write_text("native state and account settings")
        for kind, changes in (
            ("release", {"release_version_enabled": True, "release_version": "5.1.3"}),
            ("branch", {"branch_enabled": True, "branch": "master"}),
            ("commit", {"commit_sha": "a" * 40}),
        ):
            with self.subTest(kind=kind):
                self.config.update(
                    branch_enabled=False, commit_sha="", release_version_enabled=False
                )
                self.config.update(changes)
                updater = self._updater()
                events = []
                updater.stop_process.side_effect = lambda name: events.append("stopped")
                updater.start_process.side_effect = lambda *args: (
                    events.append("started") or Mock(),
                    None,
                )

                def install(config, *, before_activate, force):
                    self.assertTrue(force)
                    self.assertFalse(updater.stop_process.called)
                    events.append("validated")
                    before_activate()
                    return {"version": "5.1.3", "display_version": "source-" + "a" * 12}

                def configure(*args):
                    events.append("configured")
                    return True, None

                with (
                    patch(
                        "utils.auto_update.sabnzbd_target_status",
                        return_value=self._target(),
                    ),
                    patch(
                        "utils.auto_update.install_sabnzbd_runtime", side_effect=install
                    ),
                    patch("utils.auto_update.configure_project", side_effect=configure),
                    patch("utils.auto_update.setup_release_version") as generic_release,
                    patch("utils.auto_update.setup_branch_version") as generic_branch,
                ):
                    success, message = updater._install_configured_target(
                        "SABnzbd", self.config, "sabnzbd", None, kind
                    )
                self.assertTrue(success, message)
                self.assertIn("source-" + "a" * 12, message)
                self.assertEqual(
                    events, ["validated", "stopped", "configured", "started"]
                )
                generic_release.assert_not_called()
                generic_branch.assert_not_called()
                self.assertEqual(updater.process_handler.setup_tracker, set())
                self.assertEqual(
                    native.read_text(), "native state and account settings"
                )

    def test_source_checks_report_exact_pin_without_scheduling_automatic_advancement(
        self,
    ):
        updater = self._updater()
        for kind in ("release", "branch", "commit"):
            with self.subTest(kind=kind):
                with patch(
                    "utils.auto_update.sabnzbd_target_status",
                    return_value=self._target(),
                ):
                    payload = updater._manual_check_sabnzbd(
                        "SABnzbd", self.config, kind, 100, True, 24, "04:00", 200
                    )
                self.assertEqual(payload["status"], "blocked")
                self.assertEqual(payload["configured_target_kind"], kind)
                self.assertFalse(payload["configured_target_installed"])
                self.assertEqual(payload["available_commit_sha"], "a" * 40)
                self.assertFalse(payload["auto_update_enabled"])
                self.assertIsNone(payload["next_check_at"])

    def test_refused_stop_never_activates_candidate_or_reconfigures_native_state(self):
        for live_parent, live_children in ((True, False), (False, True)):
            with self.subTest(live_parent=live_parent, live_children=live_children):
                updater = self._updater()
                updater.process_handler.process_names["SABnzbd"].poll = lambda: (
                    None if live_parent else 0
                )
                updater.process_handler._process_group_alive.return_value = (
                    live_children
                )
                events = []

                def install(config, *, before_activate, force):
                    events.append("validated")
                    before_activate()
                    events.append("activated")
                    return {"version": "5.1.3"}

                with (
                    patch(
                        "utils.auto_update.sabnzbd_target_status",
                        return_value=self._target(),
                    ),
                    patch(
                        "utils.auto_update.install_sabnzbd_runtime", side_effect=install
                    ),
                    patch("utils.auto_update.configure_project") as configure,
                ):
                    success, message = updater._install_configured_target(
                        "SABnzbd", self.config, "sabnzbd", None, "release"
                    )
                self.assertFalse(success)
                self.assertIn("did not fully stop", message)
                self.assertEqual(events, ["validated"])
                updater.stop_process.assert_called_once_with("SABnzbd")
                updater.start_process.assert_not_called()
                configure.assert_not_called()
                self.assertEqual(updater.process_handler.setup_tracker, {"SABnzbd"})

    def test_runtime_snapshot_excludes_native_queue_and_download_tree(self):
        runtime = Path(self.config["runtime_dir"])
        runtime.mkdir()
        native = Path(self.config["config_file"])
        native.parent.mkdir()
        native.write_bytes(b"preserve queue settings")
        updater = self._updater()
        with patch("utils.auto_update.sabnzbd_runtime_ready", return_value=True):
            self.assertEqual(
                updater._snapshot_target("sabnzbd", self.config), str(runtime)
            )
            for path in (
                "/",
                self.config["config_dir"],
                str(native.parent / "downloads"),
            ):
                with self.subTest(path=path):
                    self.assertIsNone(
                        updater._snapshot_target(
                            "sabnzbd", {**self.config, "runtime_dir": path}
                        )
                    )
        self.assertEqual(native.read_bytes(), b"preserve queue settings")

    def test_versions_reads_source_display_marker_from_selected_runtime(self):
        runtime = Path(self.config["runtime_dir"])
        runtime.mkdir()
        display = "master-" + "a" * 12
        (runtime / "version.txt").write_text(display)
        manager = SimpleNamespace(get_instance=lambda *args: self.config)
        with patch.dict(
            Versions.version_check.__globals__, {"CONFIG_MANAGER": manager}
        ):
            version, error = Versions().version_check("SABnzbd", None, "sabnzbd")
        self.assertIsNone(error)
        self.assertEqual(version, display)

    def test_native_health_checks_only_local_version_api_and_rejects_wrong_identity(
        self,
    ):
        for content, expected in (
            (b'{"version":"5.1.3"}', "healthy"),
            (b'{"status":"ok"}', "degraded"),
        ):
            with self.subTest(content=content):
                response = Mock(
                    status_code=200, headers={"content-type": "application/json"}
                )
                response.raw.read.side_effect = [
                    content[offset : offset + 1] for offset in range(len(content))
                ] + [b""]
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                with patch(
                    "utils.service_health._request_health_http", return_value=response
                ) as request:
                    result = ServiceHealthMonitor(cache_ttl_seconds=0).check(
                        "sabnzbd", "SABnzbd", {"port": 18085}
                    )
                self.assertEqual(result["status"], expected)
                self.assertEqual(
                    request.call_args.args[:2],
                    (
                        "GET",
                        "http://127.0.0.1:18085/sabnzbd/api?mode=version&output=json",
                    ),
                )

    def test_default_state_namespace_is_mapped_to_persistent_data_root(self):
        config = SimpleNamespace(
            get=lambda key, default=None: {
                "data_root": "/data",
                "infinidysk": {"config_dir": "/infinidysk"},
            }.get(key, default),
            uses_legacy_infinidysk_identity=lambda: False,
        )
        with (
            patch.object(user_management, "config", config),
            patch.object(user_management, "is_mount", return_value=True),
            patch.object(user_management, "cleanup_broken_symlinks"),
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(
                user_management, "_major_migration_recovery_pending", return_value=False
            ),
            patch.object(user_management, "migrate_and_symlink") as migrate,
            patch.object(user_management.os.path, "lexists", return_value=False),
            patch.object(user_management.os.path, "exists", return_value=False),
        ):
            user_management.migrate_symlinks()
        self.assertIn(
            ("/sabnzbd", "/data/sabnzbd"),
            [call.args for call in migrate.call_args_list],
        )

    def _reset_fixture(self, *, recognized=True):
        state = self.root / "data/sabnzbd"
        runtime = self.root / "opt/sabnzbd"
        state.mkdir(parents=True)
        runtime.mkdir(parents=True)
        namespace = self.root / "sabnzbd"
        namespace.symlink_to(state, target_is_directory=True)
        persistent = {
            "sabnzbd.ini": b"native account settings",
            "admin/queue.sab": b"queued jobs",
            "admin/history1.db": b"download history",
            "downloads/incomplete/job/__ADMIN__/job.sab": b"resume metadata",
            "downloads/incomplete/job/file.part": b"partial article content",
            "downloads/complete/movie.mkv": b"completed media",
            "logs/sabnzbd.log": b"native log",
        }
        for relative, content in persistent.items():
            path = state / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (runtime / "application.txt").write_text("runtime")
        if recognized:
            (runtime / ".dumb-sabnzbd.json").write_text(
                json.dumps(
                    {
                        "version": "5.1.3",
                        "release_tag": "5.1.3",
                        "source_kind": "release",
                        "install_selector": "latest",
                        "commit_sha": "a" * 40,
                        "python_version": "3.11",
                    }
                )
            )
        defaults = {
            "data_root": str(self.root / "data"),
            "sabnzbd": {
                **self.config,
                "enabled": False,
                "runtime_dir": str(runtime),
                "config_dir": str(namespace),
                "config_file": str(namespace / "sabnzbd.ini"),
                "log_file": str(namespace / "logs/sabnzbd.log"),
            },
        }
        config = copy.deepcopy(defaults)
        config["sabnzbd"]["enabled"] = True
        return state, runtime, persistent, defaults, config

    def test_remove_clears_only_recognized_runtime_and_preserves_all_native_data(self):
        state, runtime, persistent, defaults, config = self._reset_fixture()
        manager = ResetConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "SABnzbd", "remove")
        self.assertEqual(
            {target["resolved_path"] for target in preview["file_targets"]},
            {str(runtime)},
        )
        result = execute_service_reset(
            manager,
            Mock(service_reset_guard=None),
            "SABnzbd",
            "remove",
            "SABnzbd",
            preview_token=preview["preview_token"],
        )
        self.assertEqual(list(runtime.iterdir()), [])
        self.assertTrue(
            any(
                "download folders are retained" in warning
                for warning in result["warnings"]
            )
        )
        for relative, content in persistent.items():
            self.assertEqual((state / relative).read_bytes(), content)

    def test_reset_preserves_runtime_and_native_download_state(self):
        state, runtime, persistent, defaults, config = self._reset_fixture()
        config["sabnzbd"].update(
            branch_enabled=True, branch="development", commit_sha="b" * 40
        )
        manager = ResetConfigManager(self.root, defaults, config)
        process_handler = Mock(
            service_reset_guard=Mock(return_value=contextlib.nullcontext())
        )
        result = execute_service_reset(
            manager, process_handler, "SABnzbd", "reset", "SABnzbd"
        )
        process_handler.service_reset_guard.assert_called_once_with(
            "SABnzbd", require_siblings_stopped=False
        )
        self.assertEqual(result["file_targets"], [])
        self.assertEqual(manager.config["sabnzbd"], defaults["sabnzbd"])
        self.assertTrue((runtime / "application.txt").exists())
        for relative, content in persistent.items():
            self.assertEqual((state / relative).read_bytes(), content)

    def test_remove_retains_unrecognized_runtime(self):
        _, runtime, _, defaults, config = self._reset_fixture(recognized=False)
        manager = ResetConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "SABnzbd", "remove")
        self.assertEqual(preview["file_targets"], [])
        self.assertTrue((runtime / "application.txt").exists())
        self.assertTrue(
            any(
                "recognized controller-owned" in warning
                for warning in preview["warnings"]
            )
        )

    def test_remove_retains_runtime_shared_with_other_service_ancestors_or_children(
        self,
    ):
        _, runtime, _, defaults, config = self._reset_fixture()
        for other_path in (runtime / "other", runtime.parent):
            with self.subTest(other_path=other_path):
                config["other"] = {
                    "enabled": True,
                    "process_name": "Other",
                    "config_dir": str(other_path),
                }
                manager = ResetConfigManager(self.root, defaults, config)
                preview = build_service_reset_preview(manager, "SABnzbd", "remove")
                self.assertEqual(preview["file_targets"], [])
                self.assertTrue(
                    any("shared" in warning for warning in preview["warnings"])
                )

    def test_remove_never_targets_runtime_nested_in_native_state_namespace(self):
        state, runtime, _, defaults, config = self._reset_fixture()
        nested = state / "downloads/incomplete/managed-runtime"
        runtime.rename(nested)
        defaults["sabnzbd"]["runtime_dir"] = str(nested)
        config["sabnzbd"]["runtime_dir"] = str(nested)
        manager = ResetConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "SABnzbd", "remove")
        self.assertEqual(preview["file_targets"], [])
        self.assertTrue((nested / "application.txt").exists())


if __name__ == "__main__":
    unittest.main()
