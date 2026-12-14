import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from utils.jellyfin import JellyfinInstaller


class JellyfinInstallerTests(unittest.TestCase):
    def test_repository_setup_does_not_require_add_apt_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            runner = Mock()
            installer = JellyfinInstaller(system_root=temporary, runner=runner)
            installer.download_and_install_jellyfin_gpg_key = Mock()
            installer._prepare_repository()
            commands = [item.args[0] for item in runner.call_args_list]
            self.assertFalse(
                any(command[0] == "add-apt-repository" for command in commands)
            )
            self.assertEqual(commands[0][0], "apt-get")
            self.assertIn("Acquire::AllowInsecureRepositories=false", commands[0])
            source = Path(
                temporary, "etc/apt/sources.list.d/jellyfin.sources"
            ).read_text()
            self.assertIn("URIs: https://repo.jellyfin.org/", source)
            self.assertIn("Signed-By:", source)

    def test_pinned_install_rejects_conflicting_explicit_target(self):
        config = Mock()
        config.get.side_effect = lambda key: (
            {"pinned_version": "10.11.10+ubu2604"} if key == "jellyfin" else {}
        )
        installer = JellyfinInstaller(
            config_manager=config, runtime_state=Mock(read=Mock(return_value=None))
        )
        installer._prepare_packages = Mock()
        success, error = installer.install_jellyfin_server("10.11.11+ubu2604")
        self.assertFalse(success)
        self.assertIn("pin", error)
        installer._prepare_packages.assert_not_called()


if __name__ == "__main__":
    unittest.main()
