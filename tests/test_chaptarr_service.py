import asyncio
import copy
import importlib
import sys
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from jsonschema import ValidationError, validate

from utils import setup
from utils.auto_update import Update
from utils.service_health import ServiceHealthMonitor
from utils.versions import Versions

ROOT = Path(__file__).resolve().parents[1]


class ChaptarrServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dumb-chaptarr-service-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.enterContext(
            patch.object(
                setup, "remember_chaptarr_runtime", return_value={"accepted": True}
            )
        )
        self.config = copy.deepcopy(
            json.loads((ROOT / "utils/dumb_config.json").read_text())["chaptarr"]
        )
        self.config.update(
            enabled=True,
            runtime_dir=str(self.root / "runtime"),
            config_dir=str(self.root / "config"),
        )
        self.manager = SimpleNamespace(
            get=lambda key: {
                "chaptarr": self.config,
                "puid": os.geteuid(),
                "pgid": os.getegid(),
            }.get(key),
            config={
                "puid": os.geteuid(),
                "pgid": os.getegid(),
                "data_root": str(self.root / "data"),
            },
            save_config=Mock(),
        )

    def _setup_context(self):
        return (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "validate_chaptarr_dotnet_runtime"),
            patch("utils.user_management._filesystem_type", return_value="ext4"),
            patch(
                "utils.chaptarr_settings.shutil.which",
                side_effect=lambda name: "/usr/bin/" + name,
            ),
        )

    def _updater(self):
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = Mock()
        updater.process_handler.process_names = {"Chaptarr"}
        updater.process_handler.setup_tracker = {"Chaptarr"}
        updater.process_handler.setup_tracker_lock = threading.Lock()
        updater.stop_process = Mock()
        updater.start_process = Mock(return_value=(Mock(), None))
        return updater

    @staticmethod
    def _target(installed=False):
        return {
            "selector": "latest",
            "installed": installed,
            "current_version": "v0.9.999",
            "available_version": "v0.9.1000",
            "release_tag": "v0.9.1000",
            "commit_sha": "a" * 40,
        }

    def test_defaults_validate_and_service_is_optional(self):
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        validate(defaults, schema)
        self.assertFalse(defaults["chaptarr"]["enabled"])
        self.assertIn("chaptarr", setup.SERVICE_MANAGED_SOURCE_KEYS)
        self.assertIn("chaptarr", setup.COMMIT_PIN_SERVICE_KEYS)
        validate(self.config, schema["properties"]["chaptarr"])

    def test_optional_api_advertises_configurable_storage_without_core_dependencies(
        self,
    ):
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
        with patch.object(router, "CONFIG_MANAGER", manager):
            response = asyncio.run(
                router.get_optional_services(
                    logger=Mock(), core_service=None, optional_services=[]
                )
            )
        service = next(
            item for item in response["optional_services"] if item["key"] == "chaptarr"
        )
        self.assertEqual(service["service_options"]["port"], 8789)
        self.assertEqual(service["service_options"]["config_dir"], "/chaptarr/config")
        self.assertIn("local", service["service_option_descriptions"]["config_dir"])
        self.assertFalse(service["service_options"]["branch_enabled"])
        self.assertEqual(service["service_options"]["branch"], "develop")
        self.assertEqual(service["service_options"]["commit_sha"], "")
        self.assertIn("official", service["service_option_descriptions"]["commit_sha"])
        self.assertNotIn("chaptarr", router._POSTGRES_REQUIRED_OPTIONALS)
        self.assertIn("chaptarr", router.OPTIONAL_POST_CORE)
        self.assertFalse(service["supports_instances"])

    def test_configure_prepares_persistent_dirs_without_chowning_runtime(self):
        patches = self._setup_context()
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patch.object(setup, "chaptarr_runtime_ready", return_value=True),
            patch.object(
                setup, "chaptarr_runtime_matches_selection", return_value=True
            ),
            patch.object(setup, "install_chaptarr_runtime") as install,
            patch.object(setup, "_chown_recursive_if_needed") as chown,
        ):
            success, error = setup.setup_chaptarr(Mock(), configure_only=True)
        self.assertTrue(success, error)
        install.assert_not_called()
        self.assertTrue((self.root / "config").is_dir())
        chown.assert_not_called()
        self.assertEqual(self.config["env"]["Chaptarr__Server__UrlBase"], "/chaptarr")
        self.manager.save_config.assert_called_once_with("Chaptarr")

    def test_missing_runtime_does_not_configure_or_create_a_library(self):
        patches = self._setup_context()
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patch.object(setup, "chaptarr_runtime_ready", return_value=False),
            patch.object(setup, "install_chaptarr_runtime") as install,
        ):
            success, error = setup.setup_chaptarr(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("install phase", error)
        install.assert_not_called()
        self.manager.save_config.assert_not_called()
        self.assertFalse((self.root / "config").exists())

    def test_remote_sqlite_is_rejected_before_install_or_mutation(self):
        for filesystem in ("nfs", "nfs4", "cifs", "smb3", "fuse.rclone", None):
            with self.subTest(filesystem=filesystem):
                patches = self._setup_context()
                with (
                    patches[0],
                    patches[1],
                    patches[3],
                    patch(
                        "utils.user_management._filesystem_type",
                        return_value=filesystem,
                    ),
                    patch.object(setup, "install_chaptarr_runtime") as install,
                ):
                    success, error = setup.setup_chaptarr(Mock(), install_only=True)
                self.assertFalse(success)
                self.assertIn("local filesystem", error)
                install.assert_not_called()
                self.assertFalse((self.root / "config").exists())

    def test_failed_configuration_save_restores_memory(self):
        before = copy.deepcopy(self.config)
        self.manager.save_config.side_effect = OSError("fixture save failure")
        patches = self._setup_context()
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patch.object(setup, "chaptarr_runtime_ready", return_value=True),
            patch.object(
                setup, "chaptarr_runtime_matches_selection", return_value=True
            ),
        ):
            success, error = setup.setup_chaptarr(Mock(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("fixture save failure", error)
        self.assertEqual(self.config, before)

    def test_latest_startup_can_reuse_offline_runtime(self):
        updater = self._updater()
        with (
            patch("utils.auto_update.chaptarr_runtime_ready", return_value=True),
            patch(
                "utils.auto_update.chaptarr_runtime_matches_selection",
                return_value=True,
            ),
            patch("utils.auto_update.chaptarr_target_status") as online_check,
        ):
            needs_install = updater._should_run_install_phase_for_preinstalled(
                "Chaptarr", "chaptarr", None, self.config
            )
        self.assertFalse(needs_install)
        online_check.assert_not_called()

    def test_update_build_failure_keeps_running_process_untouched(self):
        from utils.chaptarr_installer import ChaptarrInstallError

        updater = self._updater()
        with (
            patch("utils.auto_update._chaptarr_launch_configuration"),
            patch(
                "utils.auto_update.chaptarr_target_status",
                return_value=self._target(),
            ),
            patch(
                "utils.auto_update.install_chaptarr_runtime",
                side_effect=ChaptarrInstallError("candidate fixture failed"),
            ),
            patch("utils.auto_update.configure_project") as configure,
        ):
            success, error = updater.update_check(
                "Chaptarr", self.config, "chaptarr", None
            )
        self.assertFalse(success)
        self.assertIn("candidate fixture failed", error)
        updater.stop_process.assert_not_called()
        updater.start_process.assert_not_called()
        configure.assert_not_called()
        self.assertEqual(updater.process_handler.setup_tracker, {"Chaptarr"})

    def test_configured_release_validates_candidate_before_stopping(self):
        updater = self._updater()
        self.config.update(release_version_enabled=True, release_version="v0.9.1000")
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
            return {"version": "v0.9.1000"}

        def configure(*args):
            events.append("configured")
            return True, None

        with (
            patch("utils.auto_update._chaptarr_launch_configuration"),
            patch(
                "utils.auto_update.chaptarr_target_status",
                return_value=self._target(),
            ),
            patch("utils.auto_update.install_chaptarr_runtime", side_effect=install),
            patch("utils.auto_update.configure_project", side_effect=configure),
            patch("utils.auto_update.setup_release_version") as generic,
        ):
            success, error = updater._install_configured_target(
                "Chaptarr", self.config, "chaptarr", None, "release"
            )
        self.assertTrue(success, error)
        self.assertEqual(events, ["validated", "stopped", "configured", "started"])
        generic.assert_not_called()
        self.assertEqual(updater.process_handler.setup_tracker, set())

    def test_failed_stop_refuses_runtime_activation(self):
        updater = self._updater()
        previous = Mock(pid=12345)
        previous.poll.return_value = None
        updater.process_handler.process_names = {"Chaptarr": previous}
        activated = []

        def candidate(config, *, before_activate, force):
            before_activate()
            activated.append(True)
            return {"version": "0.9.1000"}

        with (
            patch("utils.auto_update._chaptarr_launch_configuration"),
            patch(
                "utils.auto_update.chaptarr_target_status", return_value=self._target()
            ),
            patch("utils.auto_update.install_chaptarr_runtime", side_effect=candidate),
            patch("utils.auto_update.os.getpgid", side_effect=ProcessLookupError),
            patch("utils.auto_update.configure_project") as configure,
        ):
            success, message = updater._update_chaptarr(
                "Chaptarr", self.config, "chaptarr", None
            )
        self.assertFalse(success)
        self.assertIn("did not stop", message)
        self.assertEqual(activated, [])
        updater.start_process.assert_not_called()
        configure.assert_not_called()

    def test_cleanup_failure_does_not_claim_previous_runtime_was_restored(self):
        from utils.chaptarr_installer import ChaptarrCleanupError

        updater = self._updater()

        def cleanup_failure(config, *, before_activate, force):
            before_activate()
            raise ChaptarrCleanupError("retained cleanup fixture")

        with (
            patch("utils.auto_update._chaptarr_launch_configuration"),
            patch(
                "utils.auto_update.chaptarr_target_status", return_value=self._target()
            ),
            patch(
                "utils.auto_update.install_chaptarr_runtime",
                side_effect=cleanup_failure,
            ),
        ):
            success, message = updater._update_chaptarr(
                "Chaptarr", self.config, "chaptarr", None
            )
        self.assertFalse(success)
        self.assertIn("transaction recovery is required", message)
        self.assertNotIn("Previous runtime restarted", message)
        updater.start_process.assert_called_once()

    def test_post_activation_failures_report_recovery_without_runtime_only_rollback(
        self,
    ):
        for configured in (False, True):
            with self.subTest(configured=configured):
                updater = self._updater()
                updater.start_process.return_value = (None, "startup fixture failed")

                def installed(config, *, before_activate, force):
                    before_activate()
                    return {"version": "0.9.1000"}

                with (
                    patch("utils.auto_update._chaptarr_launch_configuration"),
                    patch(
                        "utils.auto_update.chaptarr_target_status",
                        return_value=self._target(),
                    ),
                    patch(
                        "utils.auto_update.install_chaptarr_runtime",
                        side_effect=installed,
                    ),
                    patch(
                        "utils.auto_update.configure_project",
                        return_value=(configured, "configure fixture failed"),
                    ),
                ):
                    success, message = updater._update_chaptarr(
                        "Chaptarr", self.config, "chaptarr", None
                    )
                self.assertFalse(success)
                self.assertIn("not automatically rolled back", message)
                self.assertIsNone(updater._snapshot_target("chaptarr", self.config))
                if configured:
                    updater.start_process.assert_called_once()
                else:
                    updater.start_process.assert_not_called()

    def test_fixed_release_check_reports_configured_target_without_advancing(self):
        updater = self._updater()
        self.config.update(release_version_enabled=True, release_version="v0.9.1000")
        with patch(
            "utils.auto_update.chaptarr_target_status",
            return_value=self._target(),
        ):
            payload = updater._manual_check_chaptarr(
                "Chaptarr", self.config, "release", 100, True, 24, "04:00", 200
            )
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["available_version"], "v0.9.1000")
        self.assertEqual(payload["configured_target_kind"], "release")
        self.assertFalse(payload["configured_target_installed"])
        self.assertIsNone(payload["next_check_at"])

    def test_source_schema_accepts_branch_and_commit_and_rejects_partial_pins(self):
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        service_schema = schema["properties"]["chaptarr"]
        validate(
            {**self.config, "branch_enabled": True, "branch": "feature/example"},
            service_schema,
        )
        validate({**self.config, "commit_sha": "A" * 40}, service_schema)
        for value in ("abc123", "refs/heads/develop", "g" * 40):
            with self.subTest(commit_sha=value):
                with self.assertRaises(ValidationError):
                    validate({**self.config, "commit_sha": value}, service_schema)

    def test_source_check_reports_configured_kind_and_revision(self):
        updater = self._updater()
        for kind, changes in (
            ("branch", {"branch_enabled": True, "branch": "develop"}),
            ("commit", {"commit_sha": "a" * 40}),
        ):
            for installed in (False, True):
                with self.subTest(kind=kind, installed=installed):
                    self.config.update(branch_enabled=False, commit_sha="")
                    self.config.update(changes)
                    target = {
                        **self._target(installed),
                        "selector": f"{kind}:"
                        + ("develop" if kind == "branch" else "a" * 40),
                        "current_version": (
                            ("develop" if kind == "branch" else "commit")
                            + "-"
                            + "b" * 12
                        ),
                        "available_version": (
                            ("develop" if kind == "branch" else "commit")
                            + "-"
                            + "a" * 12
                        ),
                        "current_commit_sha": "b" * 40,
                    }
                    self.assertEqual(
                        updater._get_update_block_reason(self.config, "chaptarr"),
                        kind,
                    )
                    with patch(
                        "utils.auto_update.chaptarr_target_status",
                        return_value=target,
                    ):
                        payload = updater._manual_update_check_internal(
                            "Chaptarr", self.config, "chaptarr", None
                        )
                    self.assertEqual(payload["configured_target_kind"], kind)
                    self.assertEqual(payload["configured_target_installed"], installed)
                    self.assertEqual(
                        payload["status"], "no_update" if installed else "blocked"
                    )
                    self.assertEqual(payload["current_commit_sha"], "b" * 40)
                    self.assertEqual(payload["available_commit_sha"], "a" * 40)
                    self.assertEqual(
                        payload["available_version"], target["available_version"]
                    )
                    self.assertFalse(payload["auto_update_enabled"])
                    self.assertIsNone(payload["next_check_at"])

    def test_explicit_branch_and_commit_install_uses_validated_candidate(self):
        for kind, changes in (
            ("branch", {"branch_enabled": True, "branch": "develop"}),
            ("commit", {"commit_sha": "a" * 40}),
        ):
            with self.subTest(kind=kind):
                self.config.update(branch_enabled=False, commit_sha="")
                self.config.update(changes)
                updater = self._updater()
                events = []
                updater.stop_process.side_effect = lambda name: events.append("stopped")
                display = ("develop" if kind == "branch" else "commit") + "-" + "a" * 12

                def install(config, *, before_activate, force):
                    self.assertEqual(config, self.config)
                    self.assertTrue(force)
                    self.assertFalse(updater.stop_process.called)
                    events.append("validated")
                    before_activate()
                    return {"version": "0.9.1000", "display_version": display}

                with (
                    patch("utils.auto_update._chaptarr_launch_configuration"),
                    patch(
                        "utils.auto_update.chaptarr_target_status",
                        return_value=self._target(),
                    ),
                    patch(
                        "utils.auto_update.install_chaptarr_runtime",
                        side_effect=install,
                    ),
                    patch(
                        "utils.auto_update.configure_project",
                        return_value=(True, None),
                    ) as configure,
                    patch("utils.auto_update.setup_branch_version") as generic,
                ):
                    success, message = updater._install_configured_target(
                        "Chaptarr", self.config, "chaptarr", None, kind
                    )
                self.assertTrue(success, message)
                self.assertIn(display, message)
                self.assertEqual(events, ["validated", "stopped"])
                configure.assert_called_once()
                updater.start_process.assert_called_once()
                generic.assert_not_called()
                self.assertEqual(updater.process_handler.setup_tracker, set())

    def test_scheduled_checks_do_not_advance_source_pins(self):
        for changes in (
            {"branch_enabled": True, "branch": "develop"},
            {"commit_sha": "a" * 40},
        ):
            with self.subTest(changes=changes):
                self.config.update(branch_enabled=False, commit_sha="")
                self.config.update(changes)
                updater = self._updater()
                with (
                    patch(
                        "utils.auto_update.chaptarr_target_status",
                        return_value=self._target(),
                    ),
                    patch("utils.auto_update.install_chaptarr_runtime") as install,
                ):
                    payload = updater._scheduled_update_check_admitted(
                        "Chaptarr", self.config, "chaptarr", None
                    )
                self.assertEqual(payload["status"], "blocked")
                install.assert_not_called()
                updater.stop_process.assert_not_called()

    def test_branch_startup_reuses_verified_runtime_without_online_lookup(self):
        self.config.update(branch_enabled=True, branch="develop")
        updater = self._updater()
        with (
            patch("utils.auto_update.chaptarr_runtime_ready", return_value=True),
            patch(
                "utils.auto_update.chaptarr_runtime_matches_selection",
                return_value=True,
            ) as matches,
            patch("utils.auto_update.chaptarr_target_status") as online,
        ):
            self.assertFalse(
                updater._should_run_install_phase_for_preinstalled(
                    "Chaptarr", "chaptarr", None, self.config
                )
            )
        matches.assert_called_once_with(self.config["runtime_dir"], "branch:develop")
        online.assert_not_called()

    def test_library_automation_tasks_stay_manual_and_no_hidden_dependencies(self):
        from utils.arrangement_catalog import (
            ARR_KEYS,
            MANUAL_TASKS,
            OPTIONAL_KEYS,
            service_roles,
        )
        from utils.dependency_map import build_conditional_dependency_map

        self.assertIn("chaptarr", OPTIONAL_KEYS)
        self.assertNotIn("chaptarr", ARR_KEYS)
        self.assertEqual(
            service_roles("chaptarr"),
            [{"key": "library-automation", "title": "Library automation"}],
        )
        tasks = {task[0]: task for task in MANUAL_TASKS["chaptarr"]}
        self.assertEqual(
            set(tasks), {"account", "library", "indexers", "audiobookshelf"}
        )
        self.assertFalse(tasks["audiobookshelf"][3])
        config = {
            "chaptarr": self.config,
            "audiobookshelf": {"enabled": True},
            "prowlarr": {"instances": {"Default": {"enabled": True}}},
        }
        dependencies = build_conditional_dependency_map(lambda key: config.get(key, {}))
        self.assertNotIn("chaptarr", dependencies)
        self.assertNotIn("chaptarr", dependencies.get("prowlarr", set()))

    def test_onboarding_checks_proposed_mapped_sqlite_storage_before_bootstrap(self):
        from utils.arrangement_plan import build_plan
        from utils.arrangement_runtime import ArrangementRuntime

        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        current = copy.deepcopy(defaults)
        current["data_root"] = "/srv/storage"
        manager = SimpleNamespace(
            config=current,
            default_config_path=ROOT / "utils/dumb_config.json",
            save_config=Mock(),
        )
        runtime = ArrangementRuntime(manager, Mock(), Mock(), Mock())
        payload = {"core_services": [], "optional_services": ["chaptarr"]}
        plan = build_plan(payload, current, defaults, plan_id="a" * 32)
        for filesystem, acceptable in (
            ("nfs", False),
            ("fuse.rclone", False),
            ("ext4", True),
        ):
            with (
                self.subTest(filesystem=filesystem),
                patch(
                    "utils.arrangement_preflight.mount_inventory",
                    return_value=[("/", "overlay"), ("/srv/storage", filesystem)],
                ),
                patch("utils.arrangement_preflight.storage_checks", return_value=[]),
                patch("utils.arrangement_ports.port_checks", return_value=[]),
            ):
                checks = runtime.preflight(plan, payload)
            item = next(
                check for check in checks if check["key"] == "chaptarr_local_config"
            )
            self.assertEqual(item["filesystem"], filesystem)
            self.assertEqual(item["ok"], acceptable)
            self.assertTrue(item["critical"])
        manager.save_config.assert_not_called()

    def test_database_backup_inventory_includes_native_sqlite_without_creating_it(self):
        from utils.installation_backup_inventory import _effective_persistence

        directories, databases = _effective_persistence(
            "chaptarr", self.config, str(self.root / "data")
        )
        self.assertEqual(directories, [])
        self.assertEqual(
            databases,
            [
                str(self.root / "config/chaptarr.db"),
                str(self.root / "config/logs.db"),
                str(self.root / "config/cache.db"),
                str(self.root / "config/staging.db"),
            ],
        )
        self.assertFalse((self.root / "config").exists())

    def test_data_root_mapping_preserves_existing_state_and_creates_private_namespace(
        self,
    ):
        import utils.user_management as users

        data = self.root / "data"
        data.mkdir()
        alias = self.root / "chaptarr"
        target = data / "chaptarr"
        with (
            patch.object(users, "user_id", os.geteuid()),
            patch.object(users, "group_id", os.getegid()),
            patch.object(users, "is_mount", return_value=False),
        ):
            users._prepare_chaptarr_data_alias(str(alias), str(target))
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), target)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        (target / "preserved.txt").write_text("preserve")
        alias.unlink()
        alias.mkdir()
        (alias / "native.sqlite").write_text("preserve original")
        with (
            patch.object(users, "user_id", os.geteuid()),
            patch.object(users, "group_id", os.getegid()),
            patch.object(users, "is_mount", return_value=False),
            self.assertRaisesRegex(ValueError, "explicit migration"),
        ):
            users._prepare_chaptarr_data_alias(str(alias), str(target))
        self.assertEqual((alias / "native.sqlite").read_text(), "preserve original")
        self.assertEqual((target / "preserved.txt").read_text(), "preserve")

    def test_removal_never_claims_namespace_siblings_or_media(self):
        from tests.test_service_reset import FakeConfigManager
        from utils.service_reset import build_service_reset_preview

        data = self.root / "data"
        namespace = data / "chaptarr"
        config_dir = namespace / "config"
        runtime = self.root / "opt/chaptarr"
        config_dir.mkdir(parents=True)
        runtime.mkdir(parents=True)
        (namespace / "unrelated.txt").write_text("preserve")
        (runtime / "unmanaged.txt").write_text("preserve")
        service = {
            **self.config,
            "config_dir": str(config_dir),
            "runtime_dir": str(runtime),
            "log_file": str(config_dir / "logs/chaptarr.txt"),
        }
        defaults = {"data_root": str(data), "chaptarr": service}
        manager = FakeConfigManager(self.root, defaults, defaults)
        with patch(
            "utils.chaptarr_installer.chaptarr_runtime_owned", return_value=False
        ):
            preview = build_service_reset_preview(manager, "Chaptarr", "remove")
        paths = {target["resolved_path"] for target in preview["file_targets"]}
        self.assertIn(str(config_dir), paths)
        self.assertNotIn(str(namespace), paths)
        self.assertNotIn(str(runtime), paths)
        self.assertTrue((namespace / "unrelated.txt").exists())
        self.assertTrue(
            any("not a recognized" in warning for warning in preview["warnings"])
        )

    def test_runtime_only_snapshots_are_refused_for_database_migrations(self):
        updater = self._updater()
        self.assertIsNone(updater._snapshot_target("chaptarr", self.config))

    def test_activation_failure_restarts_restored_previous_runtime(self):
        from utils.chaptarr_installer import ChaptarrInstallError

        updater = self._updater()

        def failed_activation(config, *, before_activate, force):
            before_activate()
            raise ChaptarrInstallError("activation fixture failed")

        with (
            patch("utils.auto_update._chaptarr_launch_configuration"),
            patch(
                "utils.auto_update.chaptarr_target_status", return_value=self._target()
            ),
            patch(
                "utils.auto_update.install_chaptarr_runtime",
                side_effect=failed_activation,
            ),
            patch("utils.auto_update.configure_project") as configure,
        ):
            success, error = updater._update_chaptarr(
                "Chaptarr", self.config, "chaptarr", None
            )
        self.assertFalse(success)
        self.assertIn("Previous runtime restarted", error)
        updater.stop_process.assert_called_once_with("Chaptarr")
        updater.start_process.assert_called_once()
        configure.assert_not_called()

    def test_versions_reads_custom_runtime_marker(self):
        runtime = Path(self.config["runtime_dir"])
        runtime.mkdir()
        (runtime / "version.txt").write_text("v0.9.1000")
        manager = SimpleNamespace(get_instance=lambda *args: self.config)
        with patch.dict(
            Versions.version_check.__globals__, {"CONFIG_MANAGER": manager}
        ):
            version, error = Versions().version_check("Chaptarr", None, "chaptarr")
        self.assertIsNone(error)
        self.assertEqual(version, "v0.9.1000")

    def test_native_healthcheck_uses_selected_service_port(self):
        class Raw:
            def __init__(self, body):
                self.body = body
                self.position = 0

            def read(self, amount, decode_content=True):
                chunk = self.body[self.position : self.position + amount]
                self.position += len(chunk)
                return chunk

        response = Mock(
            status_code=200, raw=Raw(b"OK"), headers={"content-type": "text/plain"}
        )
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch(
            "utils.service_health._request_health_http", return_value=response
        ) as request:
            result = ServiceHealthMonitor(cache_ttl_seconds=0).check(
                "chaptarr", "Chaptarr", {"port": 8790}
            )
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(
            request.call_args.args[:2], ("GET", "http://127.0.0.1:8790/chaptarr/ping")
        )


if __name__ == "__main__":
    unittest.main()
