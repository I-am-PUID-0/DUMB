from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from utils.chaptarr_settings import (
    ChaptarrConfigurationError,
    chaptarr_launch_config,
    chaptarr_paths,
    prepare_chaptarr_configuration,
)


class ChaptarrSettingsTests(unittest.TestCase):
    def test_conversion_tool_discovery_is_idempotent_without_changing_operator_policy(
        self,
    ):
        original_path = "/operator/bin:/opt/chaptarr-tools/bin:/usr/bin:/bin:"
        config = {"env": {"PATH": original_path, "OPERATOR_SETTING": "preserve"}}
        with patch(
            "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
        ):
            launch = chaptarr_launch_config(config)
            repeated = chaptarr_launch_config({"env": launch["env"]})
        self.assertEqual(
            "/opt/chaptarr-tools/bin:/operator/bin:/usr/bin:/bin", launch["env"]["PATH"]
        )
        self.assertEqual(launch["env"]["PATH"], repeated["env"]["PATH"])
        self.assertEqual(original_path, config["env"]["PATH"])
        self.assertEqual("preserve", launch["env"]["OPERATOR_SETTING"])
        self.assertNotIn("convertToQualityId", launch)

    def test_launch_uses_private_runtime_and_preserves_operator_credentials(self):
        state_root = self.enterContext(
            tempfile.TemporaryDirectory(prefix="dumb-chaptarr-launch-")
        )
        config = {
            "config_dir": str(Path(state_root) / "config"),
            "port": 9876,
            "env": {
                "Chaptarr__Auth__ApiKey": "operator-test-key",
                "Chaptarr__Server__UrlBase": "/incorrect",
                "Chaptarr__Server__Port": "1",
                "Chaptarr__Update__Automatically": "true",
            },
        }
        with patch(
            "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
        ):
            launch = chaptarr_launch_config(config)
        self.assertEqual(
            [
                "/opt/chaptarr/dotnet/dotnet",
                "/opt/chaptarr/Chaptarr.dll",
                "-nobrowser",
                f"-data={state_root}/config",
            ],
            launch["command"],
        )
        self.assertEqual("/chaptarr", launch["env"]["Chaptarr__Server__UrlBase"])
        self.assertEqual("9876", launch["env"]["Chaptarr__Server__Port"])
        self.assertEqual("false", launch["env"]["Chaptarr__Update__Automatically"])
        self.assertEqual("Script", launch["env"]["Chaptarr__Update__Mechanism"])
        self.assertEqual(
            "/usr/bin/false", launch["env"]["Chaptarr__Update__ScriptPath"]
        )
        self.assertEqual("operator-test-key", launch["env"]["Chaptarr__Auth__ApiKey"])
        self.assertEqual("/incorrect", config["env"]["Chaptarr__Server__UrlBase"])
        self.assertEqual("info", launch["env"]["Chaptarr__Log__Level"])
        self.assertEqual("info", launch["env"]["Chaptarr__Log__ConsoleLevel"])

    def test_first_launch_does_not_require_installed_runtime_or_build_tools(self):
        with patch(
            "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
        ) as which:
            chaptarr_launch_config({})
        self.assertEqual(
            ["ffmpeg", "ffprobe"], [call.args[0] for call in which.call_args_list]
        )

    def test_path_guards_reject_system_credentials_and_overlapping_state(self):
        for config in (
            {"runtime_dir": "relative"},
            {"runtime_dir": "/"},
            {"config_dir": "/etc/dumb/credentials/chaptarr"},
            {"config_dir": "/run/dumb/chaptarr"},
            {"config_dir": "/var/lib/dumb/credentials/chaptarr"},
            {"config_dir": "/opt/chaptarr/config"},
            {"runtime_dir": "/chaptarr/config/bin"},
            {"config_dir": "/data/../config"},
            {"config_dir": "/config"},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(ChaptarrConfigurationError),
            ):
                chaptarr_paths(config)

    def test_resolved_alias_cannot_hide_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "runtime").mkdir()
            (root / "alias").symlink_to(root / "runtime", target_is_directory=True)
            with self.assertRaises(ChaptarrConfigurationError):
                chaptarr_paths(
                    {
                        "runtime_dir": str(root / "runtime"),
                        "config_dir": str(root / "alias/state"),
                    }
                )

    def test_invalid_ports_and_missing_media_tools_fail(self):
        for port in (True, 0, 65536, "wrong", None):
            with self.subTest(port=port), self.assertRaises(ChaptarrConfigurationError):
                chaptarr_launch_config({"port": port})
        with (
            patch("utils.chaptarr_settings.shutil.which", return_value=None),
            self.assertRaisesRegex(ChaptarrConfigurationError, "ffmpeg"),
        ):
            chaptarr_launch_config({})

    def test_config_preparation_creates_only_private_leaf(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "namespace/config"
            with (
                patch(
                    "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
                ),
                patch("utils.chaptarr_settings._require_local_state"),
                patch("utils.chaptarr_settings.os.fchown") as chown,
            ):
                launch = prepare_chaptarr_configuration({"config_dir": str(state)}, {})
            self.assertEqual(str(state), launch["config_dir"])
            self.assertEqual(0o700, state.stat().st_mode & 0o777)
            chown.assert_not_called()
            self.assertFalse((root / "namespace/logs").exists())

    def test_config_preparation_rejects_symlink_leaf_without_touching_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "native-credentials"
            target.mkdir()
            (target / "secret").write_text("preserve")
            (root / "config").symlink_to(target, target_is_directory=True)
            with (
                patch(
                    "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
                ),
                patch("utils.chaptarr_settings.os.fchown") as chown,
                self.assertRaises(ChaptarrConfigurationError),
            ):
                prepare_chaptarr_configuration({"config_dir": str(root / "config")}, {})
            chown.assert_not_called()
            self.assertEqual("preserve", (target / "secret").read_text())

    def test_only_declared_data_alias_is_followed_and_child_links_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "data"
            (data / "chaptarr").mkdir(parents=True)
            alias = root / "chaptarr"
            alias.symlink_to(data / "chaptarr", target_is_directory=True)
            with (
                patch("utils.chaptarr_settings.MANAGED_STATE_ALIAS", alias),
                patch(
                    "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
                ),
                patch("utils.chaptarr_settings._require_local_state"),
            ):
                prepare_chaptarr_configuration(
                    {"config_dir": str(alias / "config")}, {"data_root": str(data)}
                )
                with self.assertRaises(ChaptarrConfigurationError):
                    prepare_chaptarr_configuration(
                        {"config_dir": str(alias / "config")},
                        {"data_root": str(root / "wrong")},
                    )
                target = root / "credentials"
                target.mkdir()
                (data / "chaptarr/config").rmdir()
                (data / "chaptarr/config").symlink_to(target, target_is_directory=True)
                with self.assertRaises(ChaptarrConfigurationError):
                    prepare_chaptarr_configuration(
                        {"config_dir": str(alias / "config")}, {"data_root": str(data)}
                    )

    def test_unsafe_parent_and_populated_wrong_owner_never_get_chowned(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = root / "shared"
            shared.mkdir()
            shared.chmod(0o777)
            owned = root / "owned"
            owned.mkdir()
            (owned / "chaptarr.db").write_text("preserve")
            with (
                patch(
                    "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
                ),
                patch("utils.chaptarr_settings._require_local_state"),
                patch("utils.chaptarr_settings.os.fchown") as chown,
            ):
                with self.assertRaises(ChaptarrConfigurationError):
                    prepare_chaptarr_configuration(
                        {"config_dir": str(shared / "config")}, {}
                    )
                self.assertFalse((shared / "config").exists())
                with self.assertRaisesRegex(
                    ChaptarrConfigurationError, "contains state"
                ):
                    prepare_chaptarr_configuration(
                        {"config_dir": str(owned)},
                        {"puid": os.geteuid() + 1, "pgid": os.getegid()},
                    )
                chown.assert_not_called()
                self.assertEqual("preserve", (owned / "chaptarr.db").read_text())

    def test_existing_correctly_owned_state_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "config"
            state.mkdir(mode=0o750)
            (state / "chaptarr.db").write_text("preserve")
            with (
                patch(
                    "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
                ),
                patch("utils.chaptarr_settings._require_local_state"),
                patch("utils.chaptarr_settings.os.fchown") as chown,
                patch("utils.chaptarr_settings.os.fchmod") as chmod,
            ):
                prepare_chaptarr_configuration({"config_dir": str(state)}, {})
            chown.assert_not_called()
            chmod.assert_not_called()
            self.assertEqual("preserve", (state / "chaptarr.db").read_text())

    def test_remote_filesystem_refusal_precedes_directory_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "missing/config"
            with (
                patch(
                    "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
                ),
                patch(
                    "utils.chaptarr_settings._require_local_state",
                    side_effect=ChaptarrConfigurationError("local storage required"),
                ),
                self.assertRaisesRegex(ChaptarrConfigurationError, "local storage"),
            ):
                prepare_chaptarr_configuration({"config_dir": str(state)}, {})
            self.assertFalse(state.parent.exists())

    def test_native_log_level_maps_warning_and_rejects_unknown(self):
        with patch(
            "utils.chaptarr_settings.shutil.which", return_value="/usr/bin/tool"
        ):
            self.assertEqual(
                "warn",
                chaptarr_launch_config({"log_level": "WARNING"})["env"][
                    "Chaptarr__Log__ConsoleLevel"
                ],
            )
            with self.assertRaisesRegex(ChaptarrConfigurationError, "log_level"):
                chaptarr_launch_config({"log_level": "unknown"})


if __name__ == "__main__":
    unittest.main()
