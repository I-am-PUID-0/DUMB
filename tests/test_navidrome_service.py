import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from utils import navidrome_settings as settings
from utils import setup as dumb_setup


class NavidromeSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-navidrome-settings-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config_dir = self.root / "config"
        self.data_dir = self.config_dir / "data"
        self.music_dir = self.root / "music"
        self.config_dir.mkdir()
        self.data_dir.mkdir()
        self.music_dir.mkdir()
        native_isabs = os.path.isabs
        absolute_patcher = patch(
            "utils.navidrome_settings.os.path.isabs",
            side_effect=lambda value: str(value).startswith("/")
            or native_isabs(str(value)),
        )
        absolute_patcher.start()
        self.addCleanup(absolute_patcher.stop)
        self.paths = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.config_dir),
            "data_dir": str(self.data_dir),
            "music_folder": str(self.music_dir),
        }

    def test_managed_defaults_and_ffmpeg_environment_are_explicit(self):
        with (
            patch("utils.navidrome_settings.os.path.isfile", return_value=True),
            patch("utils.navidrome_settings.os.access", return_value=True),
        ):
            launch = settings.navidrome_launch_config(
                {**self.paths, "env": {"CUSTOM": "1"}}
            )
        self.assertEqual(launch["env"]["ND_BASEURL"], "/navidrome")
        self.assertEqual(launch["env"]["ND_MUSICFOLDER"], str(self.music_dir))
        self.assertEqual(launch["env"]["ND_DATAFOLDER"], str(self.data_dir))
        self.assertEqual(launch["env"]["ND_FFMPEGPATH"], "/usr/bin/ffmpeg")
        self.assertEqual(launch["env"]["ND_ENABLEINSIGHTSCOLLECTOR"], "false")
        self.assertEqual(launch["env"]["ND_ENABLEARTWORKUPLOAD"], "false")
        self.assertEqual(launch["env"]["CUSTOM"], "1")
        self.assertNotIn("ND_PASSWORDENCRYPTIONKEY", launch["env"])

    def test_launch_rejects_missing_ffmpeg_and_overlapping_persistent_paths(self):
        with (
            patch("utils.navidrome_settings.os.path.isfile", return_value=False),
            patch("utils.navidrome_settings.os.access", return_value=False),
        ):
            with self.assertRaisesRegex(settings.NavidromeConfigurationError, "FFmpeg"):
                settings.navidrome_launch_config(self.paths)
        with self.assertRaises(settings.NavidromeConfigurationError):
            settings.navidrome_paths({**self.paths, "data_dir": str(self.config_dir)})

    def test_setup_validates_full_custom_launch_layout(self):
        # Match the review's exact path relationships. All filesystem mutations
        # in setup are mocked; validation itself only inspects these path names.
        runtime_dir = "/opt/navidrome-bin"
        config_dir = "/opt/navidrome/config"
        data_dir = "/opt/navidrome/config/data"
        music_folder = "/data/music"
        config = {
            "enabled": True,
            "process_name": "Navidrome",
            "runtime_dir": runtime_dir,
            "config_dir": config_dir,
            "data_dir": data_dir,
            "music_folder": music_folder,
            "env": {},
        }

        def manager_get(key, default=None):
            return {"navidrome": config, "puid": 1000, "pgid": 1000}.get(key, default)

        with (
            patch.object(dumb_setup.CONFIG_MANAGER, "get", side_effect=manager_get),
            patch.object(dumb_setup.CONFIG_MANAGER, "save_config"),
            patch.object(dumb_setup, "navidrome_runtime_ready", return_value=True),
            patch.object(
                dumb_setup, "navidrome_runtime_matches_selection", return_value=True
            ),
            patch.object(dumb_setup, "_chown_recursive_if_needed"),
            patch.object(dumb_setup, "ensure_navidrome_password_key"),
            patch("os.path.isdir", return_value=True),
            patch("os.makedirs"),
            patch("utils.navidrome_settings.os.path.isfile", return_value=True),
            patch("utils.navidrome_settings.os.access", return_value=True),
            patch("utils.navidrome_settings._reject_symlink_components"),
            patch("utils.user_management._filesystem_type", return_value="ext4"),
        ):
            success, message = dumb_setup.setup_navidrome(None, configure_only=True)

        self.assertTrue(success, message)
        self.assertEqual(config["runtime_dir"], runtime_dir)
        self.assertEqual(config["config_dir"], config_dir)
        self.assertEqual(config["data_dir"], data_dir)
        self.assertEqual(config["music_folder"], music_folder)

    def test_private_key_is_generated_once_and_uses_private_file_mode(self):
        with patch(
            "utils.navidrome_settings.secrets.token_urlsafe",
            return_value="generated-secret",
        ) as generate:
            first = settings.ensure_navidrome_password_key(
                self.config_dir, self.data_dir
            )
            second = settings.ensure_navidrome_password_key(
                self.config_dir, self.data_dir
            )
        self.assertEqual(first, "generated-secret")
        self.assertEqual(second, first)
        generate.assert_called_once_with(64)
        key_path = settings.navidrome_password_key_path(self.config_dir)
        self.assertEqual(key_path.read_text(encoding="utf-8").strip(), first)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "managed ownership and modes are POSIX-specific")
    def test_new_config_ancestors_are_traversable_under_restrictive_umask(self):
        config_dir = self.root / "new-parent" / "nested" / "navidrome"
        data_dir = config_dir / "data"
        old_umask = os.umask(0o077)
        try:
            settings.ensure_navidrome_password_key(
                config_dir,
                data_dir,
                uid=os.geteuid(),
                gid=os.getegid(),
            )
        finally:
            os.umask(old_umask)

        for directory in (
            self.root / "new-parent",
            self.root / "new-parent" / "nested",
        ):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o711)
            self.assertEqual(directory.stat().st_uid, os.geteuid())
            self.assertEqual(directory.stat().st_gid, os.getegid())
        self.assertEqual(stat.S_IMODE(config_dir.stat().st_mode), 0o750)
        self.assertEqual(config_dir.stat().st_uid, os.geteuid())
        secret_dir = settings.navidrome_password_key_path(config_dir).parent
        key_path = settings.navidrome_password_key_path(config_dir)
        self.assertEqual(stat.S_IMODE(secret_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)

    def test_existing_default_database_without_key_fails_closed_and_preserves_state(
        self,
    ):
        database = self.data_dir / "navidrome.db"
        database.write_bytes(b"existing database")
        key_path = settings.navidrome_password_key_path(self.config_dir)
        with self.assertRaisesRegex(
            settings.NavidromeConfigurationError, "Restore the original key"
        ):
            settings.ensure_navidrome_password_key(self.config_dir, self.data_dir)
        self.assertTrue(database.exists())
        self.assertFalse(key_path.exists())

    def test_missing_key_with_custom_database_path_fails_closed_even_if_not_created(
        self,
    ):
        key_path = settings.navidrome_password_key_path(self.config_dir)
        with self.assertRaisesRegex(
            settings.NavidromeConfigurationError, "custom DbPath"
        ):
            settings.ensure_navidrome_password_key(
                self.config_dir,
                self.data_dir,
                env={"ND_DBPATH": str(self.root / "custom.db")},
            )
        self.assertFalse(key_path.exists())

    def test_in_memory_database_can_create_its_private_key(self):
        value = settings.ensure_navidrome_password_key(
            self.config_dir,
            self.data_dir,
            env={"ND_DBPATH": ":memory:"},
        )

        key_path = settings.navidrome_password_key_path(self.config_dir)
        self.assertEqual(value, key_path.read_text(encoding="utf-8").strip())

    def test_custom_toml_db_path_is_inspected_relative_to_config_directory(self):
        config_file = self.config_dir / "custom.toml"
        config_file.write_text('DbPath = "custom/navidrome.db"\n', encoding="utf-8")
        database = self.config_dir / "custom" / "navidrome.db"
        database.parent.mkdir()
        database.write_bytes(b"existing custom database")
        with self.assertRaisesRegex(
            settings.NavidromeConfigurationError, "custom DbPath"
        ):
            settings.ensure_navidrome_password_key(
                self.config_dir,
                self.data_dir,
                env={"ND_CONFIGFILE": "custom.toml"},
            )
        self.assertTrue(database.exists())

    def test_database_path_resolves_environment_and_toml_overrides(self):
        env_database = self.root / "env" / "navidrome.db"
        self.assertEqual(
            env_database,
            settings.navidrome_database_path(
                {
                    **self.paths,
                    "env": {"ND_DBPATH": f"{env_database}?_busy_timeout=5000"},
                }
            ),
        )

        config_file = self.config_dir / "custom.toml"
        config_file.write_text('DbPath = "custom/navidrome.db"\n', encoding="utf-8")
        self.assertEqual(
            self.config_dir / "custom" / "navidrome.db",
            settings.navidrome_database_path(
                {**self.paths, "env": {"ND_CONFIGFILE": "custom.toml"}}
            ),
        )

    def test_database_path_supports_all_upstream_config_formats(self):
        fixtures = {
            "settings.json": json.dumps({"DbPath": "json/navidrome.db"}),
            "settings.yaml": "DbPath: yaml/navidrome.db\n",
            "settings.yml": "dbpath: yml/navidrome.db\n",
            "settings.ini": "[default]\nDbPath = ini/navidrome.db\n",
        }
        expected_paths = {
            "settings.json": "json/navidrome.db",
            "settings.yaml": "yaml/navidrome.db",
            "settings.yml": "yml/navidrome.db",
            "settings.ini": "ini/navidrome.db",
        }
        for filename, contents in fixtures.items():
            with self.subTest(filename=filename):
                (self.config_dir / filename).write_text(contents, encoding="utf-8")
                self.assertEqual(
                    self.config_dir / expected_paths[filename],
                    settings.navidrome_database_path(
                        {**self.paths, "env": {"ND_CONFIGFILE": filename}}
                    ),
                )

    def test_database_path_resolves_sqlite_file_uris_and_memory_databases(self):
        absolute_database = self.root / "external" / "navidrome.db"
        self.assertEqual(
            absolute_database,
            settings.navidrome_database_path(
                {
                    **self.paths,
                    "env": {"ND_DBPATH": f"file:{absolute_database}?cache=shared"},
                }
            ),
        )
        self.assertEqual(
            self.config_dir / "relative" / "navidrome.db",
            settings.navidrome_database_path(
                {
                    **self.paths,
                    "env": {"ND_DBPATH": "file:relative/navidrome.db?cache=shared"},
                }
            ),
        )
        for value in (":memory:", "file:shared-memory?mode=memory&cache=shared"):
            with self.subTest(value=value):
                self.assertIsNone(
                    settings.navidrome_database_path(
                        {**self.paths, "env": {"ND_DBPATH": value}}
                    )
                )

    def test_database_path_rejects_non_local_file_uris(self):
        invalid_paths = (
            "file://nas.example/music/navidrome.db",
            "file:/tmp/navidrome.db?mode=memory&mode=rwc",
        )
        for value in invalid_paths:
            with (
                self.subTest(value=value),
                self.assertRaises(settings.NavidromeConfigurationError),
            ):
                settings.navidrome_database_path(
                    {**self.paths, "env": {"ND_DBPATH": value}}
                )

    def test_database_path_rejects_malformed_toml_and_invalid_environment(self):
        config_file = self.config_dir / "broken.toml"
        config_file.write_text("DbPath = [\n", encoding="utf-8")
        with self.assertRaises(settings.NavidromeConfigurationError):
            settings.navidrome_database_path(
                {**self.paths, "env": {"ND_CONFIGFILE": str(config_file)}}
            )
        with self.assertRaises(settings.NavidromeConfigurationError):
            settings.navidrome_database_path({**self.paths, "env": "invalid"})
        with self.assertRaises(settings.NavidromeConfigurationError):
            settings.navidrome_database_path({**self.paths, "env": {"ND_DBPATH": 42}})
        with self.assertRaises(settings.NavidromeConfigurationError):
            settings.navidrome_database_path(
                {**self.paths, "env": {"ND_DBPATH": "file:%00tmp/db"}}
            )

    def test_database_path_environment_override_takes_precedence_over_config_file(self):
        config_file = self.config_dir / "broken.toml"
        config_file.write_text("DbPath = [\n", encoding="utf-8")
        database_path = self.root / "environment.db"

        self.assertEqual(
            database_path,
            settings.navidrome_database_path(
                {
                    **self.paths,
                    "env": {
                        "ND_DBPATH": str(database_path),
                        "ND_CONFIGFILE": str(config_file),
                    },
                }
            ),
        )

    def test_database_path_fails_closed_when_custom_config_cannot_be_read(self):
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            with self.assertRaises(settings.NavidromeConfigurationError):
                settings.navidrome_database_path(
                    {**self.paths, "env": {"ND_CONFIGFILE": "custom.toml"}}
                )

    @unittest.skipIf(
        os.name == "nt", "symlink creation may require Windows developer mode"
    )
    def test_config_and_secret_symlink_paths_are_rejected_before_key_write(self):
        target = self.root / "target"
        target.mkdir()
        linked_config = self.root / "linked-config"
        linked_config.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(
            settings.NavidromeConfigurationError, "symbolic links"
        ):
            settings.ensure_navidrome_password_key(
                linked_config, linked_config / "data"
            )
        self.assertFalse((target / ".dumb-secrets").exists())

        config_dir = self.root / "real-config"
        config_dir.mkdir()
        secret_target = self.root / "secret-target"
        secret_target.mkdir()
        (config_dir / ".dumb-secrets").symlink_to(
            secret_target, target_is_directory=True
        )
        with self.assertRaisesRegex(
            settings.NavidromeConfigurationError, "symbolic links"
        ):
            settings.ensure_navidrome_password_key(config_dir, config_dir / "data")
        self.assertFalse((secret_target / "PasswordEncryptionKey").exists())

        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(target, target_is_directory=True)
        with self.assertRaises(settings.NavidromeConfigurationError):
            settings.ensure_navidrome_password_key(
                linked_parent / "child-config", linked_parent / "child-config" / "data"
            )
        self.assertFalse((target / "child-config" / ".dumb-secrets").exists())

    def test_child_environment_injects_file_key_and_ignores_config_value(self):
        settings.ensure_navidrome_password_key(self.config_dir, self.data_dir)
        config_path = self.root / "dumb_config.json"
        config_path.write_text("{}", encoding="utf-8")
        config_manager = SimpleNamespace(file_path=str(config_path))
        with patch("utils.config_loader.CONFIG_MANAGER", config_manager):
            env = settings.navidrome_process_environment(
                {
                    "ND_PASSWORDENCRYPTIONKEY": "public-config-secret",
                    "CUSTOM": "1",
                },
                self.config_dir,
            )
        self.assertNotEqual(env["ND_PASSWORDENCRYPTIONKEY"], "public-config-secret")
        self.assertEqual(
            env["ND_PASSWORDENCRYPTIONKEY"],
            settings.load_navidrome_password_key(self.config_dir),
        )
        self.assertEqual(env["CUSTOM"], "1")

    def test_shared_config_key_is_removed_instead_of_persisted(self):
        config = {"env": {"ND_PASSWORDENCRYPTIONKEY": "legacy-secret", "CUSTOM": "1"}}

        self.assertTrue(settings.remove_public_navidrome_key(config))
        self.assertEqual(config["env"], {"CUSTOM": "1"})
        self.assertFalse(settings.remove_public_navidrome_key(config))

    def test_default_template_has_opt_in_service_and_no_public_key(self):
        defaults = json.loads(
            Path("utils/dumb_config.json").read_text(encoding="utf-8")
        )
        schema = json.loads(
            Path("utils/dumb_config_schema.json").read_text(encoding="utf-8")
        )
        config = defaults["navidrome"]
        self.assertFalse(config["enabled"])
        self.assertEqual(config["port"], 4533)
        self.assertEqual(config["runtime_dir"], "/opt/navidrome")
        self.assertEqual(config["config_dir"], "/config/navidrome")
        self.assertEqual(config["data_dir"], "/config/navidrome/data")
        self.assertEqual(config["music_folder"], "/data/music")
        self.assertNotIn("ND_PASSWORDENCRYPTIONKEY", config["env"])
        self.assertIn("navidrome", schema["required"])
        self.assertNotIn("branch", schema["properties"]["navidrome"]["properties"])
        self.assertNotIn("commit_sha", schema["properties"]["navidrome"]["properties"])


if __name__ == "__main__":
    unittest.main()
