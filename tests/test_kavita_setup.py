import unittest
from unittest import mock

from utils import setup as dumb_setup
from utils.kavita_settings import KavitaConfigurationError


class KavitaSetupTests(unittest.TestCase):
    def test_remote_sqlite_storage_is_rejected_before_install(self):
        config = {
            "enabled": True,
            "runtime_dir": "/tmp/kavita-runtime",
            "data_dir": "/tmp/kavita-data",
            "port": 5000,
        }
        with (
            mock.patch.object(dumb_setup.CONFIG_MANAGER, "get", return_value=config),
            mock.patch(
                "utils.user_management._filesystem_type", return_value="nfs4"
            ),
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


if __name__ == "__main__":
    unittest.main()
