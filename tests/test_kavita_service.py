import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from utils import kavita_settings as settings


class KavitaSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-kavita-settings-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "runtime"),
            "data_dir": str(self.root / "data"),
            "port": 5000,
        }

    def test_launch_uses_managed_paths_and_removes_listener_overrides(self):
        launch = settings.kavita_launch_config(
            {
                **self.config,
                "env": {
                    "ASPNETCORE_URLS": "http://0.0.0.0:9999",
                    "ASPNETCORE_ENVIRONMENT": "Development",
                    "KAVITA_CUSTOM": "kept",
                },
            }
        )
        self.assertEqual(launch["port"], 5000)
        self.assertEqual(launch["config_dir"], self.config["runtime_dir"])
        self.assertEqual(launch["command"], [str(self.root / "runtime" / "Kavita")])
        self.assertEqual(launch["env"], {"KAVITA_CUSTOM": "kept"})

    def test_invalid_ports_and_overlapping_storage_paths_are_rejected(self):
        for port in (0, 65536, True, "invalid"):
            with (
                self.subTest(port=port),
                self.assertRaises(settings.KavitaConfigurationError),
            ):
                settings.kavita_launch_config({**self.config, "port": port})

        with self.assertRaisesRegex(settings.KavitaConfigurationError, "separate"):
            settings.kavita_paths(
                {**self.config, "data_dir": str(self.root / "runtime" / "data")}
            )
        with self.assertRaises(settings.KavitaConfigurationError):
            settings.kavita_paths({**self.config, "data_dir": str(self.root)})

    def test_appsettings_updates_managed_values_and_preserves_user_settings(self):
        appsettings = settings.kavita_appsettings_path(self.config["data_dir"])
        appsettings.parent.mkdir(parents=True)
        appsettings.write_text(
            json.dumps(
                {
                    "TokenKey": "private-key",
                    "BaseUrl": "/old/",
                    "Port": 1234,
                    "Cache": 75,
                    "Logging": {"LogLevel": {"Default": "Warning"}},
                }
            ),
            encoding="utf-8",
        )

        owner_before = appsettings.stat()
        if os.name == "nt":
            self.assertTrue(
                settings.sync_kavita_appsettings(self.config["data_dir"], 5100)
            )
        else:
            with mock.patch.object(
                settings.os, "fchown", wraps=os.fchown
            ) as preserve_owner:
                self.assertTrue(
                    settings.sync_kavita_appsettings(self.config["data_dir"], 5100)
                )
            preserve_owner.assert_called_once()
            self.assertEqual(
                preserve_owner.call_args.args[1:],
                (owner_before.st_uid, owner_before.st_gid),
            )
            self.assertEqual(
                (appsettings.stat().st_uid, appsettings.stat().st_gid),
                (owner_before.st_uid, owner_before.st_gid),
            )
        saved = json.loads(appsettings.read_text(encoding="utf-8"))
        self.assertEqual(saved["BaseUrl"], "/kavita/")
        self.assertEqual(saved["Port"], 5100)
        self.assertEqual(saved["TokenKey"], "private-key")
        self.assertEqual(saved["Cache"], 75)
        self.assertEqual(saved["Logging"]["LogLevel"]["Default"], "Warning")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(appsettings.stat().st_mode), 0o600)

    def test_malformed_appsettings_is_preserved_and_first_run_template_is_managed(self):
        appsettings = settings.kavita_appsettings_path(self.config["data_dir"])
        appsettings.parent.mkdir(parents=True)
        original = "{invalid json"
        appsettings.write_text(original, encoding="utf-8")
        with self.assertRaises(settings.KavitaConfigurationError):
            settings.sync_kavita_appsettings(self.config["data_dir"], 5100)
        self.assertEqual(appsettings.read_text(encoding="utf-8"), original)

        template = self.root / "appsettings-init.json"
        template.write_text(
            json.dumps({"TokenKey": "first-run-secret", "Port": 5000, "BaseUrl": "/"}),
            encoding="utf-8",
        )
        settings.configure_kavita_first_run_template(template, 5200)
        configured = json.loads(template.read_text(encoding="utf-8"))
        self.assertEqual(configured["TokenKey"], "first-run-secret")
        self.assertEqual(configured["Port"], 5200)
        self.assertEqual(configured["BaseUrl"], "/kavita/")

    def test_seed_private_settings_without_moving_runtime_template(self):
        template = self.root / "appsettings-init.json"
        template.write_text('{"TokenKey":"initial"}', encoding="utf-8")
        data = self.root / "data"
        settings.sync_kavita_appsettings(data, 5100, self.root)
        target = data / "appsettings.json"
        self.assertTrue(template.is_file())
        self.assertEqual(json.loads(target.read_text())["Port"], 5100)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        target.write_text('{"TokenKey":"existing"}', encoding="utf-8")
        settings.sync_kavita_appsettings(data, 5200, self.root)
        self.assertEqual(json.loads(target.read_text())["TokenKey"], "existing")

    def test_first_run_template_requires_upstream_secret(self):
        template = self.root / "appsettings-init.json"
        template.write_text(json.dumps({"Port": 5000}), encoding="utf-8")
        with self.assertRaisesRegex(settings.KavitaConfigurationError, "unexpected"):
            settings.configure_kavita_first_run_template(template, 5100)

    @unittest.skipIf(
        os.name == "nt", "symlink creation may require Windows developer mode"
    )
    def test_persistent_data_path_rejects_symlink_components(self):
        target = self.root / "target"
        target.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(
            settings.KavitaConfigurationError, "symbolic links"
        ):
            settings.validate_kavita_storage_paths(
                {**self.config, "data_dir": str(linked / "kavita")}
            )

    def test_data_directory_is_created_private_and_existing_public_mode_is_rejected(
        self,
    ):
        if os.name == "nt":
            self.skipTest("Kavita data permissions are enforced on POSIX hosts")

        data_dir = settings.ensure_private_kavita_data_dir(self.config)
        self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)

        data_dir.chmod(0o755)
        with self.assertRaisesRegex(
            settings.KavitaConfigurationError, "accessible to group or other"
        ):
            settings.ensure_private_kavita_data_dir(self.config)

    def test_defaults_keep_kavita_optional_and_schema_validated(self):
        defaults = json.loads(
            Path("utils/dumb_config.json").read_text(encoding="utf-8")
        )
        schema = json.loads(
            Path("utils/dumb_config_schema.json").read_text(encoding="utf-8")
        )
        config = defaults["kavita"]
        self.assertFalse(config["enabled"])
        self.assertEqual(config["port"], 5000)
        self.assertEqual(config["runtime_dir"], "/opt/kavita")
        self.assertEqual(config["data_dir"], "/data/kavita")
        self.assertIn("kavita", schema["required"])
        properties = schema["properties"]["kavita"]["properties"]
        self.assertNotIn("branch", properties)
        self.assertNotIn("commit_sha", properties)


if __name__ == "__main__":
    unittest.main()
