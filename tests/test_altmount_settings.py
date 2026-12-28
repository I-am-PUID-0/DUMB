import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from utils import altmount_settings
from utils.integration_ownership import fingerprint, write_ownership


class FakeConfigManager:
    def __init__(self, data):
        self.data = data

    def get(self, key, default=None):
        return self.data.get(key, default)


class AltMountSettingsTests(unittest.TestCase):
    def test_yaml_sync_preserves_timestamp_text_and_native_types(self):
        stamp = "2025-03-04T05:06:07.123456789+05:30"
        utc = "2025-03-04T05:06:07Z"
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            config = {"config_file": str(path), "env": {"ALTMOUNT_API_KEY": "A" * 33}}
            for sync in (
                altmount_settings.sync_altmount_managed_config,
                lambda cfg: altmount_settings._sync_altmount_config(cfg, []),
            ):
                with self.subTest(sync=sync):
                    path.write_text(
                        f"providers:\n  - last_speed_test_time: {stamp}\n"
                        "    enabled: false\n    priority: 2\n"
                        f"history: [{utc}, '{stamp}', null]\n"
                    )
                    sync(config)
                    rendered = yaml.safe_load(path.read_text())
                    self.assertEqual(
                        rendered["providers"],
                        [
                            {
                                "last_speed_test_time": stamp,
                                "enabled": False,
                                "priority": 2,
                            }
                        ],
                    )
                    self.assertEqual(rendered["history"], [utc, stamp, None])
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    with patch.object(
                        altmount_settings, "atomic_write_private_text"
                    ) as write:
                        sync(config)
                        write.assert_not_called()

    def test_managed_sync_repairs_only_legacy_provider_times_even_without_other_edits(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            config = {"config_file": str(path), "config_dir": tmpdir}
            altmount_settings.write_altmount_default_config(config)
            legacy = "2025-03-04 05:06:07.123456-04:00"
            path.write_text(
                path.read_text().replace(
                    "providers: []",
                    f"providers:\n  - last_speed_test_time: {legacy}\n"
                    f"    name: '{legacy}'\n"
                    "  - last_speed_test_time: 2025-03-04 05:06:07+00:00\n"
                    "  - last_speed_test_time: '2025-02-30 12:34:56+01:00'\n"
                    "  - last_speed_test_time: null\n"
                    f"unrelated:\n  last_speed_test_time: '{legacy}'",
                )
            )
            altmount_settings.sync_altmount_managed_config(config)
            rendered = yaml.safe_load(path.read_text())
            providers = rendered["providers"]
            self.assertEqual(
                providers[0]["last_speed_test_time"], "2025-03-04T05:06:07.123456-04:00"
            )
            self.assertEqual(providers[0]["name"], legacy)
            self.assertEqual(
                providers[1]["last_speed_test_time"], "2025-03-04T05:06:07+00:00"
            )
            self.assertEqual(
                providers[2]["last_speed_test_time"], "2025-02-30 12:34:56+01:00"
            )
            self.assertIsNone(providers[3]["last_speed_test_time"])
            self.assertEqual(rendered["unrelated"]["last_speed_test_time"], legacy)
            with patch.object(altmount_settings, "atomic_write_private_text") as write:
                altmount_settings.sync_altmount_managed_config(config)
                write.assert_not_called()

    def test_altmount_loader_stays_safe_and_does_not_change_global_yaml_types(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.yaml"
            path.write_text("unsupported: !unknown value\n")
            with self.assertRaises(yaml.YAMLError):
                altmount_settings._load_yaml(str(path))
            stamp = "2025-03-04T05:06:07Z"
            self.assertNotIsInstance(yaml.safe_load(stamp), str)

    def test_collect_arr_entries_filters_enabled_altmount_instances(self):
        fake_config = FakeConfigManager(
            {
                "sonarr": {
                    "instances": {
                        "Usenet": {
                            "enabled": True,
                            "core_service": "altmount",
                            "port": 8990,
                            "config_file": "/sonarr/config.xml",
                            "instance_name": "Usenet",
                        },
                        "InfiniDysk": {
                            "enabled": True,
                            "core_service": "infinidysk",
                            "port": 8991,
                        },
                    }
                },
                "radarr": {"instances": {}},
                "lidarr": {"instances": {}},
                "whisparr": {"instances": {}},
            }
        )

        with (
            patch.object(altmount_settings, "CONFIG_MANAGER", fake_config),
            patch.object(
                altmount_settings, "_parse_arr_api_key", return_value="arr-token"
            ),
        ):
            entries = altmount_settings._collect_arr_entries()

        self.assertEqual(
            entries,
            [
                {
                    "service": "sonarr",
                    "name": "sonarr:Usenet",
                    "host": "http://127.0.0.1:8990",
                    "token": "arr-token",
                }
            ],
        )

    def test_sync_altmount_config_enables_sabnzbd_and_arr_instances(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_file = Path(tmpdir) / "config.yaml"
            config_file.write_text(
                yaml.safe_dump(
                    {
                        "api": {"prefix": "/api", "key_override": "old"},
                        "sabnzbd": {"enabled": False, "categories": []},
                        "arrs": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            config = {
                "config_file": str(config_file),
                "env": {"ALTMOUNT_API_KEY": "A" * 33},
            }
            entries = [
                {
                    "service": "radarr",
                    "name": "radarr:Usenet",
                    "host": "http://127.0.0.1:7879",
                    "token": "radarr-token",
                }
            ]

            with patch.object(altmount_settings.logger, "info") as log_info:
                altmount_settings._sync_altmount_config(config, entries)

            rendered = yaml.safe_load(config_file.read_text(encoding="utf-8"))
            self.assertEqual(rendered["api"]["key_override"], "A" * 33)
            self.assertTrue(rendered["sabnzbd"]["enabled"])
            categories = {
                category["name"]: category
                for category in rendered["sabnzbd"]["categories"]
            }
            self.assertEqual("radarr", categories["movies"]["type"])
            self.assertEqual("radarr", categories["radarr:Usenet"]["type"])
            self.assertEqual("radarr:Usenet", categories["radarr:Usenet"]["name"])
            self.assertTrue(rendered["arrs"]["enabled"])
            self.assertEqual(
                rendered["arrs"]["radarr_instances"],
                [
                    {
                        "name": "radarr:Usenet",
                        "url": "http://127.0.0.1:7879",
                        "api_key": "radarr-token",
                        "enabled": True,
                    }
                ],
            )
            log_info.assert_called_once_with(
                "Updated AltMount Arr integration config at %s",
                str(config_file),
            )

    def test_sync_altmount_config_prunes_only_stale_dumb_managed_arr_instances(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_file = Path(tmpdir) / "config.yaml"
            config_file.write_text(
                yaml.safe_dump(
                    {
                        "arrs": {
                            "enabled": True,
                            "radarr_instances": [
                                {
                                    "name": "radarr:Old",
                                    "url": "http://127.0.0.1:7878",
                                    "api_key": "old",
                                    "enabled": True,
                                },
                                {
                                    "name": "Remote Radarr",
                                    "url": "https://radarr.example.invalid",
                                    "api_key": "custom",
                                    "enabled": True,
                                },
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            config = {
                "config_file": str(config_file),
                "env": {"ALTMOUNT_API_KEY": "A" * 33},
            }
            entries = [
                {
                    "service": "radarr",
                    "name": "radarr:Current",
                    "host": "http://127.0.0.1:7879",
                    "token": "current",
                }
            ]

            write_ownership(
                str(config_file) + ".dumb-arr-links.json",
                {
                    "radarr": {
                        "radarr:Old": {
                            "fingerprint": fingerprint(
                                {
                                    "name": "radarr:Old",
                                    "url": "http://127.0.0.1:7878",
                                    "api_key": "old",
                                }
                            )
                        }
                    }
                },
            )
            altmount_settings._sync_altmount_config(config, entries)

            rendered = yaml.safe_load(config_file.read_text(encoding="utf-8"))
            instances = rendered["arrs"]["radarr_instances"]
            self.assertEqual(
                [item["name"] for item in instances],
                ["Remote Radarr", "radarr:Current"],
            )

    def test_patch_altmount_arr_integration_prunes_stale_entries_when_none_linked(
        self,
    ):
        config = {"enabled": True}
        with (
            patch.object(
                altmount_settings.CONFIG_MANAGER,
                "get",
                return_value=config,
            ),
            patch.object(altmount_settings, "_collect_arr_entries", return_value=[]),
            patch.object(altmount_settings, "_sync_altmount_config") as sync_config,
        ):
            success, error = altmount_settings.patch_altmount_arr_integration()

        self.assertTrue(success, error)
        sync_config.assert_called_once_with(config, [])


if __name__ == "__main__":
    unittest.main()
