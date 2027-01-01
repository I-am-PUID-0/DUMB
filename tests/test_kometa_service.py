import asyncio
import importlib
import json
import os
import threading
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from jsonschema import validate

from utils import setup, user_management
import utils.versions as versions_module
from utils.kometa_settings import prepare_kometa_config
from utils.versions import Versions

ROOT = Path(__file__).resolve().parents[1]


class KometaServiceTests(unittest.TestCase):
    def setUp(self):
        self.defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        self.schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())

    def test_create_and_onboard_without_reusing_secrets_or_allocating_ports(self):
        router = importlib.import_module(
            "tests.test_process_update_notices"
        ).process_router
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "config.json"
        self.template = self.defaults["kometa"]["instances"]["Default"]
        self.path.write_text(json.dumps(self.defaults))
        self.defaults["data_root"] = str(self.root)
        self.template["env"] = {"CUSTOM": "private"}
        manager = SimpleNamespace(
            default_config_path=str(self.path),
            config=self.defaults,
            find_key_for_process=lambda _: (None, None),
            save_config=Mock(),
        )
        service = self.defaults["kometa"]
        instances = service["instances"]
        with patch.object(router, "CONFIG_MANAGER", manager):

            def add(name):
                return router.create_kometa_instance(
                    SimpleNamespace(name=name, schedule="04:15")
                )

            self.assertFalse(add("Movies")["enabled"])
            self.assertNotIn("CUSTOM", instances["Movies"].get("env", {}))
            for name in ("movies", "Shows"):
                (self.root / "kometa-instances" / name.lower()).mkdir(parents=True)
                with self.assertRaises(router.HTTPException) as error:
                    add(name)
                self.assertEqual(error.exception.status_code, 409)
            with (
                patch.object(router, "_ensure_optional_process_running") as run,
                patch.object(router, "ensure_arr_postgres_dependency_running"),
            ):
                router._start_optional_service(
                    "kometa", service, {}, {}, Mock(), Mock(), Mock(), self.defaults
                )
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], "Kometa")
                self.assertNotIn("port", self.template)
                self.assertFalse(instances["Movies"]["enabled"])
                run.reset_mock()
                router._start_optional_service(
                    "kometa",
                    service,
                    {"instances": [{"instance_name": "Movies", "schedule": "04:15"}]},
                    {},
                    Mock(),
                    Mock(),
                    Mock(),
                    self.defaults,
                )
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], "Kometa Movies")
                self.assertNotIn("instances", instances["Movies"])
                self.assertNotIn("port", instances["Movies"])
            manager.save_config.side_effect = OSError
            with self.assertRaises(OSError):
                add("Anime")
            self.assertNotIn("Anime", instances)

    def test_defaults_validate_and_kometa_is_optional(self):
        validate(self.defaults, self.schema)
        config = self.defaults["kometa"]["instances"]["Default"]

        self.assertFalse(config["enabled"])
        self.assertEqual(config["process_name"], "Kometa")
        self.assertEqual(config["config_file"], "/kometa/config/config.yml")
        self.assertEqual(config["platforms"], ["python"])
        self.assertNotIn("port", config)
        validate(self.defaults["kometa"], self.schema["properties"]["kometa"])
        self.assertIn("kometa", setup.COMMIT_PIN_SERVICE_KEYS)

    def test_default_kometa_setup_bootstraps_missing_runtime_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = dict(self.defaults["kometa"]["instances"]["Default"])
            config.update(enabled=True, config_dir=str(root))
            manager = SimpleNamespace(
                find_key_for_process=lambda _process_name: ("kometa", None),
                get_instance=lambda _instance_name, _key: config,
                get=lambda _key, default=None: default,
            )
            handler = SimpleNamespace(
                setup_tracker_lock=threading.Lock(), setup_tracker=set()
            )

            with (
                patch.object(setup, "CONFIG_MANAGER", manager),
                patch.object(
                    setup, "setup_release_version", return_value=(True, None)
                ) as install,
            ):
                result = setup._setup_project_inner(
                    handler, "Kometa", install_phase=True, configure_phase=False
                )

            self.assertEqual(result, (True, None))
            install.assert_called_once_with(
                handler, config, "Kometa", "kometa", resolved_release="latest"
            )

            (root / "kometa.py").write_text("# Kometa entrypoint\n")
            python = root / "venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/usr/bin/env python\n")
            self.assertTrue(setup._kometa_runtime_artifacts_ready(str(root)))

    def test_commit_pinned_kometa_runtime_is_recognized_and_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sha = "a" * 40
            (root / "kometa.py").write_text("# Kometa entrypoint\n")
            (root / "version.txt").write_text(f"commit-{sha[:12]}\n")
            python = root / "venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/usr/bin/env python\n")
            (root / ".dumb_branch_state.json").write_text(
                json.dumps(
                    {
                        "repo_owner": "Kometa-Team",
                        "repo_name": "Kometa",
                        "source_kind": "commit",
                        "source_ref": sha,
                        "commit_sha": sha,
                    }
                ),
                encoding="utf-8",
            )
            config = {
                "config_dir": str(root),
                "repo_owner": "Kometa-Team",
                "repo_name": "Kometa",
                "commit_sha": sha,
            }
            handler = Mock()

            with (
                patch.object(
                    setup.downloader,
                    "get_commit",
                    return_value=("https://example.test/kometa.zip", "Kometa-sha"),
                ) as get_commit,
                patch.object(setup, "clear_directory") as clear_directory,
                patch.object(setup, "additional_setup") as additional_setup,
            ):
                result = setup.setup_branch_version(handler, config, "Kometa", "kometa")

            self.assertEqual(result, (True, None))
            get_commit.assert_called_once_with("Kometa-Team", "Kometa", sha)
            clear_directory.assert_not_called()
            additional_setup.assert_not_called()

    def test_fresh_commit_pinned_install_then_reuses_runtime_without_rebuild(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sha = "b" * 40
            config = {
                "config_dir": str(root),
                "config_file": "config/config.yml",
                "repo_owner": "Kometa-Team",
                "repo_name": "Kometa",
                "commit_sha": sha,
                "clear_on_update": False,
            }
            manager = SimpleNamespace(
                get=lambda key, default=None: config if key == "kometa" else default,
                get_instance=lambda _instance_name, _key: config,
            )

            def download_and_extract(_url, target_dir, **kwargs):
                staging = root / "archive-staging"
                template_dir = staging / "config"
                template_dir.mkdir(parents=True, exist_ok=True)
                (template_dir / "config.yml.template").write_text(
                    "libraries: {}\n", encoding="utf-8"
                )
                valid, error = kwargs["staging_validator"](str(staging))
                self.assertTrue(valid, error)
                target = Path(target_dir)
                (target / "kometa.py").write_text(
                    "# Kometa entrypoint\n", encoding="utf-8"
                )
                python = target / "venv" / "bin" / "python"
                python.parent.mkdir(parents=True)
                python.write_text("#!/usr/bin/env python\n", encoding="utf-8")
                return True, None

            uid = getattr(os, "geteuid", lambda: 0)()
            gid = getattr(os, "getegid", lambda: 0)()
            with (
                patch.object(setup, "_BRANCH_STATE_DIR", str(root / "branch-state")),
                patch.object(
                    setup.downloader,
                    "get_commit",
                    return_value=("https://example.test/kometa.zip", "Kometa-sha"),
                ) as get_commit,
                patch.object(
                    setup.downloader,
                    "download_and_extract",
                    side_effect=download_and_extract,
                ) as download,
                patch.object(
                    setup, "additional_setup", wraps=setup.additional_setup
                ) as additional_setup,
                patch.object(setup, "user_id", uid),
                patch.object(setup, "group_id", gid),
                patch.object(versions_module, "CONFIG_MANAGER", manager),
            ):
                first = setup.setup_branch_version(Mock(), config, "Kometa", "kometa")
                self.assertEqual(len(list((root / "branch-state").glob("*.json"))), 1)
                second = setup.setup_branch_version(Mock(), config, "Kometa", "kometa")

            self.assertEqual(first, (True, None))
            self.assertEqual(second, (True, None))
            self.assertEqual(get_commit.call_count, 2)
            download.assert_called_once()
            additional_setup.assert_called_once()
            self.assertTrue(setup._kometa_runtime_artifacts_ready(str(root)))
            self.assertEqual(
                (root / "config" / "config.yml").read_text(encoding="utf-8"),
                "libraries: {}\n",
            )

    def test_release_version_uses_upstream_file_but_not_operator_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            version = root / "VERSION"
            version.write_text("2.5.5\n")
            config = {"config_dir": temporary}
            manager = Mock()
            manager.get_instance.return_value = config
            with patch.object(versions_module, "CONFIG_MANAGER", manager):
                check = Versions().version_check
                self.assertEqual(check("Kometa", key="kometa"), ("v2.5.5", None))
                config["config_file"] = str(version)
                self.assertIsNone(check("Kometa", key="kometa")[0])
                config.pop("config_file")
                version.write_text("not a version")
                self.assertIsNone(check("Kometa", key="kometa")[0])

    def test_commit_pinned_kometa_version_marker_is_written_and_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker_path = root / "version.txt"
            marker_path.write_text("operator configuration\n", encoding="utf-8")
            commit = "a" * 40
            config = {
                "config_dir": str(root),
                "config_file": str(marker_path),
                "commit_sha": commit,
            }
            manager = SimpleNamespace(
                get=lambda key, default=None: config if key == "kometa" else default,
                get_instance=lambda _instance_name, _key: config,
            )
            version_manager = Versions()

            with patch.object(versions_module, "CONFIG_MANAGER", manager):
                success, error = version_manager.version_write(
                    "Kometa",
                    key="kometa",
                    version_path=str(marker_path),
                    version=f"commit-{commit[:12]}",
                )
                observed, read_error = version_manager.version_check(
                    "Kometa", key="kometa"
                )
                operator_config = marker_path.read_text(encoding="utf-8")
                expected_version_marker = version_manager.version_marker_path(
                    str(root), str(marker_path)
                )
                config["commit_sha"] = ""
                config["branch_enabled"] = False
                unpinned_version, unpinned_error = version_manager.version_check(
                    "Kometa", key="kometa"
                )

        self.assertTrue(success, error)
        self.assertIsNone(read_error)
        self.assertEqual(observed, f"commit-{commit[:12]}")
        self.assertEqual(operator_config, "operator configuration\n")
        self.assertEqual(
            expected_version_marker,
            str(root / ".dumb-version-1.txt"),
        )
        self.assertIsNone(unpinned_error)
        self.assertEqual(unpinned_version, f"commit-{commit[:12]}")

    def test_kometa_persistent_yaml_is_excluded_without_skipping_template(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_dir = root / "config"
            config_dir.mkdir()
            sibling_yaml = config_dir / "operator.yml"
            sibling_yaml.write_text("operator: keep\n", encoding="utf-8")
            assets = config_dir / "assets"
            assets.mkdir()
            asset = assets / "logo.svg"
            asset.write_text("<svg>keep</svg>\n", encoding="utf-8")
            config = dict(self.defaults["kometa"]["instances"]["Default"])
            config.update(
                config_dir=str(root),
                config_file=str(config_dir / "config.yml"),
                # Include the legacy directory exclusion to ensure an
                # existing config remains protected during an update.
                exclude_dirs=[str(config_dir), str(root / "venv")],
            )

            clear_excludes = setup._update_persistent_excludes(
                config, str(root), service_key="kometa"
            )
            download_excludes, error = setup._kometa_download_excludes(
                config, str(root), clear_excludes
            )
            self.assertIsNone(error)
            normalized = setup.downloader._normalized_archive_excludes(
                str(root), download_excludes
            )
            staging = root / "archive-staging"
            staged_config = staging / "config"
            staged_config.mkdir(parents=True)
            (staged_config / "config.yml.template").write_text(
                "libraries:\n  Movies:\n    collection_files: []\n",
                encoding="utf-8",
            )

            self.assertIn(str(config_dir), clear_excludes)
            self.assertIn("config/config.yml", normalized)
            self.assertIn("config/operator.yml", normalized)
            self.assertIn("config/assets", normalized)
            self.assertNotIn("config", normalized)
            self.assertNotIn(
                "/kometa/config",
                self.defaults["kometa"]["instances"]["Default"]["exclude_dirs"],
            )
            self.assertNotIn("config/config.yml.template", normalized)
            success, error = setup._stage_kometa_config_template(
                config, str(root), str(staging)
            )
            self.assertTrue(success, error)

            success, error = prepare_kometa_config(config)
            self.assertTrue(success, error)
            self.assertIn(
                "collection_files: []", (config_dir / "config.yml").read_text()
            )
            self.assertEqual(
                sibling_yaml.read_text(encoding="utf-8"), "operator: keep\n"
            )
            self.assertEqual(asset.read_text(encoding="utf-8"), "<svg>keep</svg>\n")

    def test_custom_kometa_filename_keeps_canonical_archive_template(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_dir = root / "config"
            config_dir.mkdir()
            existing_template = config_dir / "config.yml.template"
            existing_template.write_text("stale template\n", encoding="utf-8")
            operator_file = config_dir / "operator.yml"
            operator_file.write_text("operator: keep\n", encoding="utf-8")
            config = dict(self.defaults["kometa"]["instances"]["Default"])
            config.update(
                config_dir=str(root),
                config_file=str(config_dir / "custom.yml"),
                exclude_dirs=[str(config_dir)],
            )
            excludes, error = setup._kometa_download_excludes(
                config, str(root), list(config["exclude_dirs"])
            )
            self.assertIsNone(error)
            normalized = setup.downloader._normalized_archive_excludes(
                str(root), excludes
            )
            self.assertNotIn("config/config.yml.template", normalized)
            self.assertIn("config/operator.yml", normalized)

            staging = root / "archive-staging"
            source = staging / "config" / "config.yml.template"
            source.parent.mkdir(parents=True)
            source.write_text("libraries:\n  Movies:\n    collection_files: []\n")

            success, error = setup._stage_kometa_config_template(
                config, str(root), str(staging)
            )

            self.assertTrue(success, error)
            self.assertEqual(
                (config_dir / "custom.yml.template").read_text(encoding="utf-8"),
                source.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                existing_template.read_text(encoding="utf-8"), "stale template\n"
            )
            self.assertEqual(
                operator_file.read_text(encoding="utf-8"), "operator: keep\n"
            )

    def test_startup_persists_kometa_runtime_under_data_root(self):
        manager = SimpleNamespace(
            get=lambda key, default=None: {
                "data_root": "/data",
                "infinidysk": {"config_dir": "/infinidysk", "runtime_generation": "2"},
                "cli_debrid": {},
                "cli_battery": {},
            }.get(key, default),
            uses_legacy_infinidysk_identity=lambda: False,
        )
        migrate = Mock()
        with (
            patch.object(user_management, "config", manager),
            patch.object(user_management, "is_mount", return_value=True),
            patch.object(user_management, "cleanup_broken_symlinks"),
            patch.object(
                user_management, "_major_migration_recovery_pending", return_value=False
            ),
            patch.object(user_management, "migrate_and_symlink", migrate),
            patch.object(user_management.os.path, "lexists", return_value=False),
            patch.object(user_management.os.path, "exists", return_value=False),
        ):
            user_management.migrate_symlinks()

        self.assertIn(
            ("/kometa", "/data/kometa"), [call.args for call in migrate.call_args_list]
        )

    def test_optional_service_catalog_exposes_kometa_without_a_web_port(self):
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
            item for item in response["optional_services"] if item["key"] == "kometa"
        )
        self.assertEqual(service["name"], "Kometa")
        self.assertTrue(service["supports_instances"])
        self.assertNotIn("port", service["service_options"])
        self.assertIn("first scheduled run", service["description"].lower())

    def test_prepare_config_copies_official_template_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "kometa"
            config_dir = root / "config"
            config_dir.mkdir(parents=True)
            template = config_dir / "config.yml.template"
            template.write_text("plex:\n  url: http://plex:32400\n", encoding="utf-8")
            config_file = config_dir / "config.yml"
            config = {
                "config_dir": str(root),
                "config_file": str(config_file),
            }

            success, error = prepare_kometa_config(config)

            self.assertTrue(success, error)
            self.assertEqual(
                config_file.read_text(encoding="utf-8"), template.read_text()
            )
            self.assertEqual(config_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config_dir.stat().st_mode & 0o777, 0o700)

    def test_prepare_config_preserves_existing_user_yaml(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "kometa"
            config_dir = root / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "config.yml.template").write_text("template: true\n")
            config_file = config_dir / "config.yml"
            config_file.write_text("plex:\n  token: user-value\n")

            success, error = prepare_kometa_config(
                {"config_dir": str(root), "config_file": str(config_file)}
            )

            self.assertTrue(success, error)
            self.assertEqual(config_file.read_text(), "plex:\n  token: user-value\n")
            self.assertEqual(config_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config_dir.stat().st_mode & 0o777, 0o700)

    def test_prepare_config_never_replaces_concurrently_created_user_yaml(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "kometa"
            config_dir = root / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "config.yml.template").write_text("template: true\n")
            config_file = config_dir / "config.yml"

            def create_user_config_then_conflict(source, target):
                Path(target).write_text("plex:\n  token: concurrent-user-value\n")
                raise FileExistsError(target)

            with patch(
                "utils.kometa_settings.os.link",
                side_effect=create_user_config_then_conflict,
            ):
                success, error = prepare_kometa_config(
                    {"config_dir": str(root), "config_file": str(config_file)}
                )

            self.assertFalse(success)
            self.assertIn("appeared during setup", error)
            self.assertEqual(
                config_file.read_text(), "plex:\n  token: concurrent-user-value\n"
            )
            self.assertEqual(list(config_dir.glob(".config.yml.*.tmp")), [])

    def test_prepare_config_rejects_symlink_and_path_outside_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "kometa"
            config_dir = root / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "config.yml.template").write_text("template: true\n")
            outside = Path(temporary) / "external.yml"
            outside.write_text("keep: true\n")
            link = config_dir / "config.yml"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("Symlink creation is unavailable in this environment")

            success, error = prepare_kometa_config(
                {"config_dir": str(root), "config_file": str(link)}
            )

            self.assertFalse(success)
            self.assertIn("symlink", error.lower())
            self.assertEqual(outside.read_text(), "keep: true\n")

            success, error = prepare_kometa_config(
                {"config_dir": str(root), "config_file": str(outside)}
            )
            self.assertFalse(success)
            self.assertIn("inside", error.lower())

    def test_additional_setup_prepares_config_after_python_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "kometa"
            config_dir = root / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "config.yml.template").write_text("libraries: {}\n")
            config = {
                "enabled": True,
                "platforms": ["python"],
                "config_dir": str(root),
                "config_file": str(config_dir / "config.yml"),
            }
            manager = SimpleNamespace(
                get=lambda key: {"puid": os.geteuid(), "pgid": os.getegid()}.get(key)
            )
            handler = Mock()
            with (
                patch.object(setup, "CONFIG_MANAGER", manager),
                patch.object(setup, "user_id", os.geteuid()),
                patch.object(setup, "group_id", os.getegid()),
                patch.object(
                    setup, "setup_environment", return_value=(True, None)
                ) as env_setup,
            ):
                success, error = setup.additional_setup(
                    handler, "Kometa", config, "kometa"
                )

            self.assertTrue(success, error)
            env_setup.assert_called_once_with(handler, "kometa", ["python"], str(root))
            self.assertTrue(Path(config["config_file"]).is_file())

    def test_python_environment_uses_python_312_for_kometa(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            handler = Mock()
            handler.start_process.return_value = (True, None)
            handler.returncode = 0
            cache = root / "cache"
            with (
                patch.object(setup, "shared_cache_path", return_value=str(cache)),
                patch.object(setup, "_prepare_shared_build_cache"),
                patch.object(setup.shutil, "which", return_value="/usr/bin/python3.12"),
                patch.object(setup, "run_locked"),
            ):
                success, error = setup.setup_python_environment(
                    handler, "kometa", str(root)
                )

        self.assertTrue(success, error)
        venv_setup = handler.start_process.call_args_list[0]
        self.assertEqual(venv_setup.args[0], "python_env_setup")
        self.assertEqual(venv_setup.args[2][0], "python3.12")


if __name__ == "__main__":
    unittest.main()
