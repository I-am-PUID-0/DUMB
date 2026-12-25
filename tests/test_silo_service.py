"""Controller contracts for Silo's source runtime and persistent database."""

import ast
import asyncio
import importlib
import sys
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import ValidationError, validate

from utils import setup
from utils.auto_update import Update
from utils.database_health import _provider_for_service, _service_postgres_connection
from utils.service_backup_postgres import ServicePostgresError, _specifications
from utils.service_health import ServiceHealthMonitor
from utils.service_postgres import configure_service_postgres_runtime
from utils.silo_installer import SiloInstallError
from utils.versions import Versions

ROOT = Path(__file__).resolve().parents[1]


def _dependency_builder():
    # Legacy router suites replace the shared module during discovery. Load this
    # graph privately so its managed/external decision exercises production code.
    spec = importlib.util.spec_from_file_location(
        "_silo_dependency_contract", ROOT / "utils/dependency_map.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_conditional_dependency_map


class SiloServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dumb-silo-service-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.enterContext(
            patch.object(
                setup, "remember_silo_runtime", return_value={"accepted": True}
            )
        )
        receipt_patch = patch(
            "utils.silo_lifecycle.RECEIPT_ROOT", self.root / "receipts"
        )
        receipt_patch.start()
        self.addCleanup(receipt_patch.stop)
        self.defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        self.config = copy.deepcopy(self.defaults["silo"])
        self.config.update(
            enabled=True,
            runtime_dir=str(self.root / "runtime"),
            config_dir=str(self.root / "state"),
        )
        self.controller = {
            "silo": self.config,
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "postgres": {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 5432,
                "user": "fixture",
                "password": "fixture-database-value",
            },
        }
        self.manager = SimpleNamespace(
            config=self.controller,
            get=lambda key, default=None: self.controller.get(key, default),
            save_config=Mock(),
        )

    def _updater(self):
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = Mock()
        updater.process_handler.process_names = {"Silo Server": Mock()}
        updater.process_handler.setup_tracker = {"Silo Server"}
        updater.process_handler.setup_tracker_lock = threading.Lock()
        updater.stop_process = Mock()
        updater.start_process = Mock(return_value=(Mock(), None))
        return updater

    @staticmethod
    def _target(installed=False):
        return {
            "installed": installed,
            "current_version": "commit-" + "b" * 12,
            "available_version": "commit-" + "a" * 12,
            "current_commit_sha": "b" * 40,
            "commit_sha": "a" * 40,
        }

    def test_defaults_schema_core_source_and_three_listener_contract(self):
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        validate(self.defaults, schema)
        self.assertFalse(self.defaults["silo"]["enabled"])
        self.assertNotIn("release_version_enabled", self.defaults["silo"])
        self.assertIn("silo", setup.SERVICE_MANAGED_SOURCE_KEYS)
        self.assertIn("silo", setup.COMMIT_PIN_SERVICE_KEYS)
        self.assertEqual(
            [
                self.config[field]
                for field in ("port", "jellyfin_port", "audiobookshelf_port")
            ],
            [8070, 8071, 8072],
        )
        with self.assertRaises(ValidationError):
            validate(
                {**self.config, "commit_sha": "abc123"}, schema["properties"]["silo"]
            )

    def test_configure_reuses_runtime_and_preserves_memory_after_save_failure(self):
        before = copy.deepcopy(self.config)
        self.manager.save_config.side_effect = OSError("fixture save failure")
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(
                setup,
                "silo_launch_config",
                return_value={"runtime_dir": self.config["runtime_dir"]},
            ),
            patch.object(setup, "silo_runtime_ready", return_value=True),
            patch.object(setup, "silo_runtime_matches_selection", return_value=True),
            patch.object(
                setup,
                "prepare_silo_configuration",
                return_value={"env": {"MODE": "integrated"}},
            ) as prepare,
            patch.object(setup, "install_silo_runtime") as install,
        ):
            success, error = setup.setup_silo(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("fixture save failure", error)
        self.assertEqual(self.config, before)
        prepare.assert_called_once_with(self.config, self.controller)
        install.assert_not_called()

    def test_configure_does_not_save_automatic_ffmpeg_and_reselects_new_bundle(self):
        from utils import silo_settings

        system = self.root / "system"
        bundle = self.root / "bundle"
        system.mkdir()
        bundle.mkdir()

        def executable(directory):
            binary = directory / "ffmpeg"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            return str(binary)

        system_ffmpeg = executable(system)
        launches = []

        def prepare(config, controller):
            launch = silo_settings.silo_launch_config(config)
            launches.append(copy.deepcopy(launch))
            return launch

        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "silo_runtime_ready", return_value=True),
            patch.object(setup, "silo_runtime_matches_selection", return_value=True),
            patch.object(setup, "prepare_silo_configuration", side_effect=prepare),
            patch.object(
                silo_settings, "JELLYFIN_FFMPEG_DIR", str(bundle), create=True
            ),
            patch.dict(os.environ, {"PATH": str(system), "SILO_FFMPEG_PATH": ""}),
        ):
            success, error = setup.setup_silo(Mock(), configure_only=True)
            self.assertTrue(success, error)
            self.assertEqual(system_ffmpeg, launches[-1]["env"]["SILO_FFMPEG_PATH"])
            self.assertNotIn("SILO_FFMPEG_PATH", self.config["env"])
            self.manager.save_config.assert_called_once_with("Silo Server")
            bundled_ffmpeg = executable(bundle)
            success, error = setup.setup_silo(Mock(), configure_only=True)
            self.assertTrue(success, error)
            self.assertEqual(bundled_ffmpeg, launches[-1]["env"]["SILO_FFMPEG_PATH"])
            self.assertNotIn("SILO_FFMPEG_PATH", self.config["env"])

    def test_configure_preserves_original_ffmpeg_override_including_empty_value(self):
        from utils import silo_settings

        for configured in ("/operator/ffmpeg", ""):
            with self.subTest(configured=configured):
                self.config["env"]["SILO_FFMPEG_PATH"] = configured
                with (
                    patch.object(setup, "CONFIG_MANAGER", self.manager),
                    patch.object(setup, "silo_runtime_ready", return_value=True),
                    patch.object(
                        setup, "silo_runtime_matches_selection", return_value=True
                    ),
                    patch.object(
                        setup,
                        "prepare_silo_configuration",
                        side_effect=lambda config, controller: silo_settings.silo_launch_config(
                            config
                        ),
                    ),
                    patch.object(
                        silo_settings.shutil, "which", return_value="/usr/bin/ffmpeg"
                    ),
                ):
                    success, error = setup.setup_silo(Mock(), configure_only=True)
                self.assertTrue(success, error)
                self.assertEqual(configured, self.config["env"]["SILO_FFMPEG_PATH"])

    def test_configure_uses_native_environment_ffmpeg_without_saving_it(self):
        from utils import silo_settings

        launches = []

        def prepare(config, controller):
            launch = silo_settings.silo_launch_config(config)
            launches.append(launch)
            return launch

        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "silo_runtime_ready", return_value=True),
            patch.object(setup, "silo_runtime_matches_selection", return_value=True),
            patch.object(setup, "prepare_silo_configuration", side_effect=prepare),
            patch.object(silo_settings.shutil, "which", return_value=None),
            patch.dict(os.environ, {"SILO_FFMPEG_PATH": "/operator/ffmpeg"}),
        ):
            success, error = setup.setup_silo(Mock(), configure_only=True)
        self.assertTrue(success, error)
        self.assertEqual("/operator/ffmpeg", launches[-1]["env"]["SILO_FFMPEG_PATH"])
        self.assertNotIn("SILO_FFMPEG_PATH", self.config["env"])

    def test_configure_without_runtime_does_not_prepare_database_or_state(self):
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(
                setup,
                "silo_launch_config",
                return_value={"runtime_dir": self.config["runtime_dir"]},
            ),
            patch.object(setup, "silo_runtime_ready", return_value=False),
            patch.object(setup, "prepare_silo_configuration") as prepare,
            patch.object(setup, "install_silo_runtime") as install,
        ):
            success, error = setup.setup_silo(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("install phase", error)
        install.assert_not_called()
        prepare.assert_not_called()
        self.assertFalse(Path(self.config["config_dir"]).exists())

    def test_managed_provisioning_and_dependency_never_capture_external_urls(self):
        builder = _dependency_builder()
        for external in (None, "postgresql://remote:separate@db.example.com/library"):
            with self.subTest(external=external is not None):
                self.controller["postgres"]["databases"] = []
                self.config["env"] = {"DATABASE_URL": external} if external else {}
                graph = builder(self.manager.get)
                if external:
                    self.assertNotIn("silo", graph)
                else:
                    self.assertEqual(graph["silo"], {"postgres"})
                configure_service_postgres_runtime(self.manager)
                names = [
                    item["name"] for item in self.controller["postgres"]["databases"]
                ]
                self.assertEqual(names, [] if external else ["silo"])

    def test_health_resolves_exact_database_and_selected_backup_explains_extension_limit(
        self,
    ):
        self.config["env"][
            "DATABASE_URL"
        ] = "postgresql://fixture:fixture-database-value@127.0.0.1:5432/silo_library"
        self.assertEqual(_provider_for_service("silo", self.config), "postgresql")
        connection = _service_postgres_connection("silo", self.config, self.controller)
        self.assertEqual(connection["database"], "silo_library")
        with self.assertRaisesRegex(ServicePostgresError, "requires pgvector"):
            _specifications(self.controller, "silo", None, self.config)
        self.config["env"][
            "DATABASE_URL"
        ] = "postgresql://remote:separate@db.example.com/remote_library"
        connection = _service_postgres_connection("silo", self.config, self.controller)
        self.assertEqual(connection["database"], "remote_library")
        with self.assertRaises(ServicePostgresError):
            _specifications(self.controller, "silo", None, self.config)

    def test_verified_source_runtime_reuses_offline_without_resolving_branch(self):
        self.config.update(commit_sha="", branch_enabled=True, branch="main")
        updater = self._updater()
        with (
            patch("utils.auto_update.silo_runtime_ready", return_value=True),
            patch(
                "utils.auto_update.silo_runtime_matches_selection", return_value=True
            ) as matches,
            patch("utils.auto_update.silo_target_status") as online,
        ):
            needs_install = updater._should_run_install_phase_for_preinstalled(
                "Silo Server", "silo", None, self.config
            )
        self.assertFalse(needs_install)
        matches.assert_called_once_with(self.config["runtime_dir"], "branch:main")
        online.assert_not_called()

    def test_scheduled_updates_are_manual_only(self):
        updater = self._updater()
        with (
            patch("utils.auto_update.silo_launch_config"),
            patch("utils.auto_update.silo_target_status") as online,
            patch("utils.auto_update.install_silo_runtime") as install,
        ):
            success, message = updater.update_check(
                "Silo Server", self.config, "silo", None
            )
        self.assertFalse(success)
        self.assertIn("manual", message)
        online.assert_not_called()
        install.assert_not_called()
        updater.stop_process.assert_not_called()

    def test_build_failure_does_not_interrupt_running_server(self):
        updater = self._updater()
        with (
            patch("utils.auto_update.silo_launch_config"),
            patch("utils.auto_update.silo_target_status", return_value=self._target()),
            patch(
                "utils.auto_update.install_silo_runtime",
                side_effect=SiloInstallError("candidate failed"),
            ),
            patch("utils.auto_update.configure_project") as configure,
        ):
            success, message = updater._install_configured_target(
                "Silo Server", self.config, "silo", None, "commit"
            )
        self.assertFalse(success)
        self.assertIn("candidate failed", message)
        updater.stop_process.assert_not_called()
        updater.start_process.assert_not_called()
        configure.assert_not_called()

    def test_manual_source_install_validates_before_stopping_and_keeps_display_marker(
        self,
    ):
        updater = self._updater()
        events = []
        updater.stop_process.side_effect = lambda name: events.append("stopped")

        def install(config, *, before_activate, force):
            self.assertTrue(force)
            events.append("validated")
            before_activate()
            return {"display_version": "commit-" + "a" * 12}

        with (
            patch("utils.auto_update.silo_launch_config"),
            patch("utils.auto_update.silo_target_status", return_value=self._target()),
            patch("utils.auto_update.install_silo_runtime", side_effect=install),
            patch("utils.auto_update.configure_project", return_value=(True, None)),
        ):
            success, message = updater._install_configured_target(
                "Silo Server", self.config, "silo", None, "commit"
            )
        self.assertTrue(success, message)
        self.assertIn("commit-" + "a" * 12, message)
        self.assertEqual(events, ["validated", "stopped"])
        updater.start_process.assert_called_once()

    def test_failed_stop_prevents_activation(self):
        updater = self._updater()
        updater.process_handler.process_names["Silo Server"].poll.return_value = None
        activated = []

        def install(config, *, before_activate, force):
            before_activate()
            activated.append(True)

        with (
            patch("utils.auto_update.silo_launch_config"),
            patch("utils.auto_update.silo_target_status", return_value=self._target()),
            patch("utils.auto_update.install_silo_runtime", side_effect=install),
        ):
            success, message = updater._install_configured_target(
                "Silo Server", self.config, "silo", None, "commit"
            )
        self.assertFalse(success)
        self.assertIn("could not be stopped", message)
        self.assertEqual(activated, [])
        updater.start_process.assert_not_called()

    def test_selected_source_status_compares_commit_identity(self):
        updater = self._updater()
        with patch("utils.auto_update.silo_target_status", return_value=self._target()):
            result = updater._manual_check_silo(
                "Silo Server", self.config, "commit", 100, True, 24, "04:00", 200
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["available_commit_sha"], "a" * 40)
        self.assertEqual(result["configured_target_kind"], "commit")
        self.assertFalse(result["auto_update_enabled"])
        self.assertIsNone(result["next_check_at"])

    def test_native_readiness_reports_storage_degradation_and_database_failure(self):
        for status_code, status, expected in (
            (200, "ok", "healthy"),
            (200, "degraded", "degraded"),
            (503, "error", "unhealthy"),
            (503, "shutting_down", "unhealthy"),
        ):
            with self.subTest(status=status):
                response = Mock(
                    status_code=status_code,
                    headers={"content-type": "application/json"},
                )
                body = json.dumps({"status": status}).encode()
                response.raw.read.side_effect = [
                    body[offset : offset + 1] for offset in range(len(body))
                ] + [b""]
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                with patch(
                    "utils.service_health._request_health_http", return_value=response
                ) as request:
                    result = ServiceHealthMonitor(cache_ttl_seconds=0).check(
                        "silo", "Silo Server", {"port": 18070}
                    )
                self.assertEqual(result["status"], expected)
                self.assertEqual(
                    request.call_args.args[1], "http://127.0.0.1:18070/api/v1/ready"
                )

    def test_version_marker_uses_runtime_without_reading_persistent_data(self):
        runtime = Path(self.config["runtime_dir"])
        runtime.mkdir()
        (runtime / "version.txt").write_text("commit-" + "a" * 12)
        manager = SimpleNamespace(get_instance=lambda *args: self.config)
        with patch.dict(
            Versions.version_check.__globals__, {"CONFIG_MANAGER": manager}
        ):
            version, error = Versions().version_check("Silo Server", None, "silo")
        self.assertIsNone(error)
        self.assertEqual(version, "commit-" + "a" * 12)

    def test_onboarding_exposes_core_media_source_and_compatibility_ports(self):
        fixture = next(
            (
                sys.modules[name]
                for name in (
                    "test_process_update_notices",
                    "tests.test_process_update_notices",
                )
                if name in sys.modules
            ),
            None,
        )
        if fixture is None:
            fixture = importlib.import_module("tests.test_process_update_notices")
        router = fixture.process_router
        manager = SimpleNamespace(
            default_config_path=str(ROOT / "utils/dumb_config.json"), config={}
        )
        manager.get = lambda key, default=None: manager.config.get(key, default)
        with patch.object(router, "CONFIG_MANAGER", manager):
            result = asyncio.run(router.get_core_services(logger=Mock()))
            managed = router._effective_core_dependencies("silo", self.config)
            external = router._effective_core_dependencies(
                "silo",
                {
                    **self.config,
                    "env": {
                        "DATABASE_URL": "postgresql://external@db.example.com/silo"
                    },
                },
            )
        service = next(
            item for item in result["core_services"] if item["key"] == "silo"
        )
        options = service["service_options"]["silo"]
        self.assertEqual(options["jellyfin_port"], 8071)
        self.assertEqual(options["audiobookshelf_port"], 8072)
        self.assertEqual(options["config_dir"], "/silo")
        self.assertNotIn("release_version_enabled", options)
        self.assertIn(
            "official", service["service_option_descriptions"]["silo"]["commit_sha"]
        )
        self.assertEqual(managed, ["postgres"])
        self.assertEqual(external, [])
        self.assertFalse(service["supports_instances"])

    def test_removal_preview_retains_foreign_runtime_and_external_state(self):
        from tests.test_service_reset import FakeConfigManager
        from utils.service_reset import build_service_reset_preview

        defaults = copy.deepcopy(self.defaults)
        defaults["data_root"] = str(self.root / "data")
        defaults["silo"].update(
            runtime_dir=str(self.root / "managed-runtime"),
            config_dir=str(self.root / "managed-state"),
            log_file=str(self.root / "log"),
        )
        current = copy.deepcopy(defaults)
        foreign_runtime = Path(defaults["silo"]["runtime_dir"])
        foreign_runtime.mkdir()
        (foreign_runtime / "foreign.txt").write_text("retain")
        state = self.root / "external-state"
        state.mkdir()
        (state / ".secret_key").write_text("retain original key")
        current["silo"]["config_dir"] = str(state)
        manager = FakeConfigManager(self.root, defaults, current)
        result = build_service_reset_preview(manager, "Silo Server", "remove")
        paths = {item["resolved_path"] for item in result["file_targets"]}
        self.assertNotIn(str(foreign_runtime), paths)
        self.assertNotIn(str(state), paths)
        self.assertTrue(
            any(
                "recognized controller-owned Silo" in warning
                for warning in result["warnings"]
            )
        )
        self.assertTrue((state / ".secret_key").exists())

    def test_process_launch_uses_fresh_preparation_after_generic_environment_merge(
        self,
    ):
        from utils.processes import ProcessHandler

        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.setup_tracker.add("Silo Server")
        handler._check_immediate_exit_and_log = Mock(
            return_value=(False, "fixture stop")
        )
        self.config["log_file"] = ""
        self.manager.find_key_for_process = lambda name: ("silo", None)
        self.manager.get_instance = lambda *args: self.config
        launch = {
            "config_dir": self.config["config_dir"],
            "command": [self.config["runtime_dir"] + "/silo", "-env", "/dev/null"],
            "env": {
                "MODE": "integrated",
                "PORT": "18070",
                "DATABASE_URL_FILE": self.config["config_dir"] + "/.database_url",
                "SECRET_KEY_FILE": self.config["config_dir"] + "/.secret_key",
                "SILO_FFMPEG_PATH": "/operator/selected-ffmpeg",
                "LIBVA_DRIVER_NAME": "selected-driver",
            },
        }
        with (
            patch("utils.processes.CONFIG_MANAGER", self.manager),
            patch(
                "utils.silo_settings.prepare_silo_configuration", return_value=launch
            ),
            patch("utils.processes.subprocess.Popen") as popen,
            patch("utils.processes.notify_event"),
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://wrong@db.example.com/wrong",
                    "SECRET_KEY": "wrong",
                    "SILO_ARTWORK_PATH": "/wrong",
                    "SILO_FFMPEG_PATH": "/wrong/ffmpeg",
                    "LIBVA_DRIVER_NAME": "inherited-driver",
                    "LIBVA_DRIVERS_PATH": "/operator/driver-directory",
                },
            ),
        ):
            handler._start_process_admitted(
                "Silo Server", env={"PORT": "1", "DATABASE_URL": "wrong"}
            )
        self.assertEqual(popen.call_args.args[0], launch["command"])
        arguments = popen.call_args.kwargs
        self.assertEqual(arguments["cwd"], self.config["config_dir"])
        self.assertEqual(arguments["user"], os.geteuid())
        self.assertEqual(arguments["group"], os.getegid())
        self.assertEqual(arguments["env"]["PORT"], "18070")
        self.assertEqual(
            arguments["env"]["SILO_FFMPEG_PATH"], "/operator/selected-ffmpeg"
        )
        self.assertEqual(arguments["env"]["LIBVA_DRIVER_NAME"], "selected-driver")
        self.assertEqual(
            arguments["env"]["LIBVA_DRIVERS_PATH"], "/operator/driver-directory"
        )
        self.assertEqual(
            arguments["env"]["DATABASE_URL_FILE"], launch["env"]["DATABASE_URL_FILE"]
        )
        for key in ("DATABASE_URL", "SECRET_KEY", "SILO_ARTWORK_PATH"):
            self.assertNotIn(key, arguments["env"])

    def test_startup_reserves_all_three_listener_ports_and_avoids_conflicts(self):
        tree = ast.parse((ROOT / "main.py").read_text())
        names = {
            "_seed_used_ports",
            "_reserve_port",
            "_reserve_config_port",
            "_apply_global_port_reservations",
        }
        module = ast.Module(
            body=[
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name in names
            ],
            type_ignores=[],
        )
        namespace = {
            "logger": Mock(),
            "_is_port_available": lambda value: True,
            "_reserve_traefik_ports": Mock(return_value=False),
        }
        namespace["_find_free_port"] = lambda start, used: next(
            port for port in range(start, 65536) if port not in used
        )
        exec(  # noqa: S102 - trusted local functions
            compile(module, "main-port-contract", "exec"), namespace
        )
        self.controller["other"] = {"enabled": True, "port": 8071}
        namespace["_apply_global_port_reservations"](self.manager)
        ports = [
            self.config[field]
            for field in ("port", "jellyfin_port", "audiobookshelf_port")
        ]
        self.assertEqual(len(set(ports)), 3)
        self.assertEqual(self.controller["other"]["port"], 8073)
        self.assertEqual(ports, [8070, 8071, 8072])


if __name__ == "__main__":
    unittest.main()
