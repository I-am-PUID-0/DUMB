import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from utils import kavita_installer, setup as dumb_setup
from utils.kavita_settings import KavitaConfigurationError


class KavitaSetupTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "managed Kavita runtimes require Linux")
    def test_setup_reinstalls_runtime_from_another_host_architecture(self):
        with tempfile.TemporaryDirectory(
            prefix="dumb-kavita-architecture-"
        ) as temp_dir:
            root = Path(temp_dir)
            runtime = root / "runtime"
            data_dir = root / "data"
            runtime.mkdir(mode=0o700)
            data_dir.mkdir(mode=0o700)
            metadata = {
                "repo_owner": kavita_installer.KAVITA_REPO_OWNER,
                "web_base_url": "/kavita/",
                "repo_name": kavita_installer.KAVITA_REPO_NAME,
                "version": "0.9.2",
                "release_tag": "v0.9.2",
                "selector": "v0.9.2",
                "architecture": "x64",
                "asset_name": "kavita-linux-x64.tar.gz",
                "asset_url": (
                    f"https://github.com/{kavita_installer.KAVITA_REPO_OWNER}/"
                    f"{kavita_installer.KAVITA_REPO_NAME}/releases/download/"
                    "v0.9.2/kavita-linux-x64.tar.gz"
                ),
                "digest": "sha256:" + "a" * 64,
                "data_dir": str(data_dir.resolve()),
            }
            (runtime / ".dumb-kavita.json").write_text(json.dumps(metadata))
            (runtime / ".dumb-kavita.json").chmod(0o644)
            (runtime / "version.txt").write_text("0.9.2\n")
            binary_header = bytearray(20)
            binary_header[:6] = b"\x7fELF\x02\x01"
            binary_header[18:20] = (62).to_bytes(2, "little")
            binary = runtime / "Kavita"
            binary.write_bytes(binary_header)
            binary.chmod(0o755)
            (runtime / "wwwroot").mkdir()
            (runtime / "wwwroot" / "index.html").write_text(
                '<html><head><base href="/kavita/"></head></html>'
            )
            (runtime / "LICENSE.txt").write_text("license")
            (runtime / "config").symlink_to(data_dir, target_is_directory=True)
            config = {
                "enabled": True,
                "process_name": "Kavita",
                "runtime_dir": str(runtime),
                "data_dir": str(data_dir),
                "port": 5000,
                "release_version_enabled": True,
                "release_version": "v0.9.2",
            }

            with (
                mock.patch.object(
                    dumb_setup.CONFIG_MANAGER, "get", return_value=config
                ),
                mock.patch(
                    "utils.user_management._filesystem_type", return_value="ext4"
                ),
                mock.patch.object(dumb_setup, "ensure_private_kavita_data_dir"),
                mock.patch.object(dumb_setup, "sync_kavita_appsettings"),
                mock.patch.object(dumb_setup, "_chown_recursive_if_needed"),
                mock.patch.object(
                    kavita_installer,
                    "kavita_architecture",
                    return_value=("arm64", 183),
                ),
                mock.patch.object(
                    dumb_setup,
                    "install_kavita_runtime",
                    side_effect=kavita_installer.KavitaInstallError(
                        "test installer refusal"
                    ),
                ) as install,
            ):
                success, message = dumb_setup.setup_kavita(None)

            self.assertFalse(success)
            self.assertIn("test installer refusal", message)
            install.assert_called_once_with(config, service_uid=None, service_gid=None)

            with (
                mock.patch.object(
                    dumb_setup.CONFIG_MANAGER, "get", return_value=config
                ),
                mock.patch(
                    "utils.user_management._filesystem_type", return_value="ext4"
                ),
                mock.patch.object(dumb_setup, "ensure_private_kavita_data_dir"),
                mock.patch.object(dumb_setup, "sync_kavita_appsettings"),
                mock.patch.object(dumb_setup, "_chown_recursive_if_needed"),
                mock.patch.object(dumb_setup.CONFIG_MANAGER, "save_config"),
                mock.patch.object(
                    kavita_installer,
                    "kavita_architecture",
                    return_value=("x64", 62),
                ),
                mock.patch.object(dumb_setup, "install_kavita_runtime") as install,
            ):
                success, message = dumb_setup.setup_kavita(None)

            self.assertTrue(success, message)
            install.assert_not_called()

    def test_remote_sqlite_storage_is_rejected_before_install(self):
        config = {
            "enabled": True,
            "runtime_dir": "/tmp/kavita-runtime",
            "data_dir": "/tmp/kavita-data",
            "port": 5000,
        }
        with (
            mock.patch.object(dumb_setup.CONFIG_MANAGER, "get", return_value=config),
            mock.patch("utils.user_management._filesystem_type", return_value="nfs4"),
            mock.patch.object(dumb_setup, "install_kavita_runtime") as install,
        ):
            success, message = dumb_setup.setup_kavita(None, install_only=True)

        self.assertFalse(success)
        self.assertIn("local filesystem", message)
        install.assert_not_called()

    def test_existing_runtime_still_checks_data_directory_privacy(self):
        config = {
            "enabled": True,
            "runtime_dir": "/tmp/kavita-runtime",
            "data_dir": "/tmp/kavita-data",
            "port": 5000,
        }
        error = KavitaConfigurationError(
            "Kavita data_dir must not be accessible to group or other users."
        )
        with (
            mock.patch.object(dumb_setup.CONFIG_MANAGER, "get", return_value=config),
            mock.patch("utils.user_management._filesystem_type", return_value="ext4"),
            mock.patch.object(dumb_setup, "kavita_runtime_ready", return_value=True),
            mock.patch.object(
                dumb_setup, "kavita_runtime_matches_selection", return_value=True
            ),
            mock.patch.object(
                dumb_setup,
                "ensure_private_kavita_data_dir",
                side_effect=error,
            ),
            mock.patch.object(dumb_setup, "sync_kavita_appsettings") as sync_settings,
        ):
            success, message = dumb_setup.setup_kavita(None)

        self.assertFalse(success)
        self.assertIn("accessible to group or other users", message)
        sync_settings.assert_not_called()

    @unittest.skipIf(os.name == "nt", "managed ownership and modes are POSIX-specific")
    def test_setup_under_restrictive_umask_rejects_untraversable_config_ancestor(
        self,
    ):
        with tempfile.TemporaryDirectory(prefix="dumb-kavita-umask-") as temp_dir:
            root = Path(temp_dir)
            root.chmod(0o755)
            runtime = root / "new-config-parent" / "runtime"
            data_dir = root / "private-data"
            service_uid = os.geteuid() + 1000
            service_gid = os.getegid() + 1000
            config = {
                "enabled": True,
                "process_name": "Kavita",
                "runtime_dir": str(runtime),
                "data_dir": str(data_dir),
                "port": 5000,
                "release_version_enabled": True,
                "release_version": "v0.9.2",
            }
            values = {"kavita": config, "puid": service_uid, "pgid": service_gid}

            def manager_get(key, default=None):
                return values.get(key, default)

            def check_install_paths(received_config, **kwargs):
                self.assertIs(received_config, config)
                self.assertEqual(kwargs["service_uid"], service_uid)
                self.assertEqual(kwargs["service_gid"], service_gid)
                runtime_path = kavita_installer._safe_runtime_path(received_config)
                self.assertEqual(
                    kavita_installer.kavita_paths(received_config)["config_dir"],
                    str(runtime_path),
                )
                # The installer makes the extracted runtime searchable, but it
                # cannot safely expose an ancestor created as 0700 by this umask.
                runtime_path.mkdir(mode=0o755)
                runtime_path.chmod(0o755)
                self.assertEqual(
                    stat.S_IMODE(runtime_path.parent.stat().st_mode), 0o700
                )
                self.assertFalse(
                    kavita_installer._service_can_traverse(
                        runtime_path, service_uid, service_gid
                    )
                )
                raise kavita_installer.KavitaInstallError(
                    "test: runtime identity cannot traverse its config directory"
                )

            old_umask = os.umask(0o077)
            try:
                with (
                    mock.patch.object(
                        dumb_setup.CONFIG_MANAGER, "get", side_effect=manager_get
                    ),
                    mock.patch(
                        "utils.user_management._filesystem_type", return_value="ext4"
                    ),
                    mock.patch.object(
                        dumb_setup, "kavita_runtime_ready", return_value=False
                    ),
                    mock.patch.object(dumb_setup, "sync_kavita_appsettings"),
                    mock.patch.object(dumb_setup, "_chown_recursive_if_needed"),
                    mock.patch.object(
                        dumb_setup,
                        "install_kavita_runtime",
                        side_effect=check_install_paths,
                    ) as install,
                ):
                    success, message = dumb_setup.setup_kavita(None)
            finally:
                os.umask(old_umask)

            self.assertFalse(success)
            self.assertIn("cannot traverse", message)
            install.assert_called_once()
            self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
