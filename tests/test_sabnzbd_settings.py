"""Manual SABnzbd setup preserves native credentials, paths and state."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils import sabnzbd_settings as settings


class SABnzbdSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-sab-settings-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.data),
            "port": 8085,
        }

    def test_launch_uses_native_ini_parent_for_persistence_without_folder_overrides(
        self,
    ):
        launch = settings.sabnzbd_launch_config(self.config)
        self.assertEqual(str(self.data), launch["env"]["HOME"])
        self.assertEqual(str(self.data / "sabnzbd.ini"), launch["config_file"])
        self.assertEqual(
            str(self.root / "runtime/.venv/bin/python"), launch["command"][0]
        )
        self.assertIn("--config-file", launch["command"])
        self.assertEqual(["--browser", "0"], launch["command"][-2:])
        self.assertFalse(self.data.exists())

    def test_fresh_bootstrap_only_manages_listener_and_is_idempotent(self):
        launch = settings.configure_sabnzbd(self.config)
        path = Path(launch["config_file"])
        self.assertEqual(
            "[misc]\nhost = 0.0.0.0\nport = 8085\nurl_base = /sabnzbd\n",
            path.read_text(),
        )
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        before = path.stat().st_mtime_ns
        settings.configure_sabnzbd(self.config)
        self.assertEqual(before, path.stat().st_mtime_ns)

    def test_preserves_credentials_downloads_categories_comments_and_crlf(self):
        self.data.mkdir()
        path = self.data / "sabnzbd.ini"
        content = (
            "# native setup\r\n[misc]\r\n"
            "api_key = keep-example-key\r\n"
            "download_dir = /downloads/incomplete\r\n"
            "complete_dir = /downloads/complete\r\n"
            "host = 127.0.0.1\r\nport = 8080\r\nurl_base = /old\r\n"
            "host_whitelist = existing.example.invalid\r\n"
            "[servers]\r\n[[example]]\r\npassword = keep-example-password\r\n"
            "[categories]\r\n[[movies]]\r\ndir = movies\r\n"
        )
        path.write_bytes(content.encode())
        path.chmod(0o640)
        original_owner = path.stat().st_uid, path.stat().st_gid
        settings.configure_sabnzbd(self.config)
        expected = (
            content.replace("host = 127.0.0.1", "host = 0.0.0.0")
            .replace("port = 8080", "port = 8085")
            .replace("url_base = /old", "url_base = /sabnzbd")
        )
        self.assertEqual(expected.encode(), path.read_bytes())
        self.assertEqual(0o640, path.stat().st_mode & 0o777)
        self.assertEqual(original_owner, (path.stat().st_uid, path.stat().st_gid))

    def test_failed_atomic_replacement_leaves_original_and_no_temporary_config(self):
        self.data.mkdir()
        path = self.data / "sabnzbd.ini"
        original = b"[misc]\napi_key = keep-example-key\n"
        path.write_bytes(original)
        with (
            patch.object(os, "replace", side_effect=OSError("unavailable")),
            self.assertRaises(OSError),
        ):
            settings.configure_sabnzbd(self.config)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual([path], list(self.data.iterdir()))

    def test_rejects_symlinks_overlapping_runtime_external_ini_and_bad_ports(self):
        for config in (
            {**self.config, "config_file": str(self.root / "external.ini")},
            {**self.config, "runtime_dir": str(self.data / "runtime")},
            {**self.config, "config_dir": "/"},
            {**self.config, "config_dir": None},
            *({**self.config, "port": value} for value in (True, 0, 65536, "bad", 1.5)),
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(settings.SABnzbdConfigurationError),
            ):
                settings.sabnzbd_launch_config(config)
        self.data.mkdir()
        target = self.root / "original.ini"
        target.write_text("preserve")
        (self.data / "sabnzbd.ini").symlink_to(target)
        with self.assertRaises(settings.SABnzbdConfigurationError):
            settings.configure_sabnzbd(self.config)
        self.assertEqual("preserve", target.read_text())

    def test_native_download_or_admin_paths_cannot_overlap_replaceable_runtime(self):
        self.data.mkdir()
        path = self.data / "sabnzbd.ini"
        for field in ("download_dir", "complete_dir", "admin_dir", "log_dir"):
            original = f'[misc]\n{field} = "{self.root}/runtime/state"\n'
            path.write_text(original)
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(settings.SABnzbdConfigurationError, "overlaps"),
            ):
                settings.configure_sabnzbd(self.config)
            self.assertEqual(original, path.read_text())

    def test_native_category_storage_cannot_enter_the_runtime(self):
        self.data.mkdir()
        path = self.data / "sabnzbd.ini"
        for value in (str(self.root / "runtime/movies"), "../../../runtime/movies"):
            original = f'[misc]\ncomplete_dir = Downloads/complete\n[categories]\n[[movies]]\ndir = "{value}"\n'
            path.write_text(original)
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(settings.SABnzbdConfigurationError, "overlaps"),
            ):
                settings.configure_sabnzbd(self.config)
            self.assertEqual(original, path.read_text())

    def test_missing_native_ini_with_backup_does_not_bootstrap_empty_settings(self):
        self.data.mkdir()
        backup = self.data / "sabnzbd.ini.bak"
        backup.write_text("[misc]\napi_key = keep-example-key\n")
        with self.assertRaisesRegex(
            settings.SABnzbdConfigurationError, "backup exists"
        ):
            settings.configure_sabnzbd(self.config)
        self.assertFalse((self.data / "sabnzbd.ini").exists())
        self.assertEqual("[misc]\napi_key = keep-example-key\n", backup.read_text())

    def test_duplicate_sections_or_managed_fields_are_not_silently_rewritten(self):
        self.data.mkdir()
        path = self.data / "sabnzbd.ini"
        for original in ("[misc]\n[misc]\n", "[misc]\nport = 1\nport = 2\n"):
            path.write_text(original)
            with self.assertRaises(settings.SABnzbdConfigurationError):
                settings.configure_sabnzbd(self.config)
            self.assertEqual(original, path.read_text())


if __name__ == "__main__":
    unittest.main()
