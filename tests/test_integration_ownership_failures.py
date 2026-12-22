"""Fail-closed ownership checks for generated integration configuration."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from utils import neutarr_settings, profilarr_settings


class NeutArrOwnershipFailureTests(unittest.TestCase):
    def test_failed_chown_does_not_replace_existing_private_configuration(self):
        with tempfile.TemporaryDirectory(prefix="dumb-neutarr-owner-") as directory:
            config_root = Path(directory)
            path = config_root / "radarr.json"
            original = b'{"instances": [{"name": "existing"}]}\n'
            path.write_bytes(original)

            with (
                mock.patch.object(
                    neutarr_settings,
                    "_setting",
                    side_effect=lambda name: {"puid": 1000, "pgid": 1000}.get(name),
                ),
                mock.patch.object(
                    neutarr_settings,
                    "chown_single",
                    return_value=(False, "ownership denied"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "ownership denied"):
                    neutarr_settings._save_app_json(
                        str(config_root),
                        "radarr",
                        {"instances": [{"name": "replacement"}]},
                    )

            self.assertEqual(original, path.read_bytes())
            self.assertEqual([], list(config_root.glob(".radarr.*")))


class ProfilarrOwnershipFailureTests(unittest.TestCase):
    def test_config_chown_failure_stops_before_database_migration(self):
        with tempfile.TemporaryDirectory(prefix="dumb-profilarr-owner-") as directory:
            instance = {
                "process_name": "Profilarr",
                "config_dir": directory,
                "core_services": ["sonarr"],
            }
            database_setup = mock.Mock(return_value=(True, None))
            with (
                mock.patch.object(
                    profilarr_settings,
                    "_setting",
                    side_effect=lambda name: {"puid": 1000, "pgid": 1000}.get(name),
                ),
                mock.patch.object(
                    profilarr_settings, "detect_profilarr_layout", return_value="v1"
                ),
                mock.patch.object(
                    profilarr_settings, "get_core_services", return_value=["sonarr"]
                ),
                mock.patch.object(
                    profilarr_settings, "_ensure_profilarr_db", database_setup
                ),
                mock.patch.object(
                    profilarr_settings,
                    "chown_single",
                    return_value=(False, "config ownership denied"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "config ownership denied"):
                    profilarr_settings.sync_profilarr_arr_configs(instance)

            database_setup.assert_not_called()

    def test_repo_chown_failure_is_not_ignored(self):
        with (
            mock.patch.object(
                profilarr_settings.os,
                "stat",
                return_value=SimpleNamespace(st_uid=1, st_gid=1),
            ),
            mock.patch.object(
                profilarr_settings,
                "chown_recursive",
                return_value=(False, "repo denied"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "repo denied"):
                profilarr_settings._ensure_repo_ownership("/repo", 1000, 1000)

    def test_config_database_chown_failure_is_not_ignored(self):
        with tempfile.TemporaryDirectory(
            prefix="dumb-profilarr-db-owner-"
        ) as directory:
            config_root = Path(directory)
            (config_root / "db").mkdir()
            with (
                mock.patch.object(
                    profilarr_settings,
                    "chown_single",
                    return_value=(True, None),
                ),
                mock.patch.object(
                    profilarr_settings,
                    "chown_recursive",
                    return_value=(False, "database ownership denied"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "database ownership denied"):
                    profilarr_settings._ensure_config_ownership(
                        str(config_root), 1000, 1000
                    )


if __name__ == "__main__":
    unittest.main()
