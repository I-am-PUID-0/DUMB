import unittest
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from utils import setup as dumb_setup
from utils.navidrome_settings import NavidromeConfigurationError


class NavidromeSetupTests(unittest.TestCase):
    def test_custom_database_on_network_filesystem_is_rejected(self):
        data_dir = "/local/navidrome/data"
        database_path = Path("/network/navidrome/navidrome.db")
        launch = {
            "data_dir": data_dir,
            "runtime_dir": "/local/navidrome/runtime",
            "music_folder": "/local/music",
            "env": {},
        }

        for network_filesystem in ("nfs4", "smbfs", "fuse.sshfs"):
            with self.subTest(filesystem=network_filesystem):

                def filesystem_type(path):
                    return (
                        network_filesystem
                        if path == str(database_path.parent)
                        else "ext4"
                    )

                with (
                    patch.object(
                        dumb_setup, "navidrome_launch_config", return_value=launch
                    ),
                    patch.object(
                        dumb_setup,
                        "navidrome_database_path",
                        return_value=database_path,
                    ),
                    patch(
                        "utils.user_management._filesystem_type",
                        side_effect=filesystem_type,
                    ),
                ):
                    with self.assertRaisesRegex(
                        NavidromeConfigurationError, "local filesystem"
                    ):
                        dumb_setup._navidrome_launch_configuration({})

    def test_database_path_inside_runtime_is_rejected_before_update_can_replace_it(
        self,
    ):
        runtime_dir = "/local/navidrome/runtime"
        launch = {
            "data_dir": "/local/navidrome/data",
            "runtime_dir": runtime_dir,
            "music_folder": "/local/music",
            "env": {},
        }
        database_path = Path(runtime_dir) / "navidrome.db"

        with (
            patch.object(dumb_setup, "navidrome_launch_config", return_value=launch),
            patch.object(
                dumb_setup, "navidrome_database_path", return_value=database_path
            ),
        ):
            with self.assertRaisesRegex(
                NavidromeConfigurationError, "separate from its application runtime"
            ):
                dumb_setup._navidrome_launch_configuration({})

    @unittest.skipIf(
        os.name == "nt", "symlink creation may require Windows developer mode"
    )
    def test_database_symlink_checks_the_target_filesystem(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            local = root / "local"
            network = root / "network"
            local.mkdir()
            network.mkdir()
            database_link = local / "navidrome.db"
            database_link.symlink_to(network / "navidrome.db")
            launch = {
                "data_dir": str(local / "data"),
                "runtime_dir": str(root / "runtime"),
                "music_folder": str(root / "music"),
                "env": {},
            }

            def filesystem_type(path):
                return "nfs4" if path == str(network.resolve()) else "ext4"

            with (
                patch.object(
                    dumb_setup, "navidrome_launch_config", return_value=launch
                ),
                patch.object(
                    dumb_setup, "navidrome_database_path", return_value=database_link
                ),
                patch(
                    "utils.user_management._filesystem_type",
                    side_effect=filesystem_type,
                ),
            ):
                with self.assertRaisesRegex(
                    NavidromeConfigurationError, "local filesystem"
                ):
                    dumb_setup._navidrome_launch_configuration({})


if __name__ == "__main__":
    unittest.main()
