import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from utils import navidrome_settings as settings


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
            settings.ensure_navidrome_password_key(linked_config, self.data_dir)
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
            settings.ensure_navidrome_password_key(config_dir, self.data_dir)
        self.assertFalse((secret_target / "PasswordEncryptionKey").exists())

        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(
            settings.NavidromeConfigurationError, "symbolic links"
        ):
            settings.ensure_navidrome_password_key(
                linked_parent / "child-config", self.data_dir
            )
        self.assertFalse((target / "child-config" / ".dumb-secrets").exists())

    def test_child_environment_injects_file_key_and_ignores_config_value(self):
        settings.ensure_navidrome_password_key(self.config_dir, self.data_dir)
        env = settings.navidrome_process_environment(
            {"ND_PASSWORDENCRYPTIONKEY": "public-config-secret", "CUSTOM": "1"},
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
