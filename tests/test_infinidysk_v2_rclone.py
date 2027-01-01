"""Prepared native starts must not persist a modified v1 mount or replay credentials."""

import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import infinidysk_v2_rclone as native


class PreparedRcloneTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "media"
        self.target.mkdir()
        self.remote = self.root / "rclone.conf"
        self.contents = (
            "[media]\ntype = webdav\nurl = http://127.0.0.1:8181/\n"
            "vendor = other\nuser = fixture\npass = fixture-obscured\n"
        )
        self.remote.write_text(self.contents)
        self.service = {
            "enabled": True,
            "runtime_generation": "2",
            "mount_backend": "rclone",
            "mount_path": str(self.target),
            "frontend_port": 3333,
            "backend_port": 8181,
        }
        self.instance = {
            "enabled": True,
            "process_name": "rclone InfiniDysk",
            "suppress_logging": True,
            "key_type": "infinidysk",
            "mount_name": "media",
            "mount_dir": str(self.root),
            "config_dir": str(self.root),
            "config_file": str(self.remote),
            "wait_for_url": [
                {"url": "http://127.0.0.1:8181/", "auth": {"password": "old-private"}}
            ],
            "command": [
                "rclone",
                "mount",
                "media:",
                str(self.target),
                f"--config={self.remote}",
                "--dir-cache-time=1w",
                "--links=false",
                "--vfs-cache-max-age=1w",
                "--cache-dir",
                str(self.root / "custom cache"),
                "--rc",
                "--rc-addr",
                "127.0.0.1:5572",
                "--rc-pass=fixture-rc",
                "--vfs-cache-max-size=17G",
                "--no-modtime",
            ],
        }
        self.config = {
            "infinidysk": self.service,
            "rclone": {"instances": {"owner": self.instance}},
            "puid": os.geteuid(),
            "pgid": os.getegid(),
        }

    def launch(self):
        return native.prepared_rclone_launch(
            self.config, "owner", self.instance, self.instance["command"]
        )

    def test_prepared_start_retargets_only_managed_fields_without_touching_saved_state(
        self,
    ):
        before = copy.deepcopy(self.config)
        command, wait = self.launch()
        self.assertEqual(command[:5], self.instance["command"][:5])
        self.assertEqual(command[5:-4], self.instance["command"][7:])
        self.assertEqual(
            command[-4:],
            [
                "--devname=media:",
                "--webdav-url=http://127.0.0.1:3333/",
                "--links",
                "--dir-cache-time=20s",
            ],
        )
        self.assertEqual(
            wait["wait_for_url"], [{"url": "http://127.0.0.1:3333/healthz"}]
        )
        self.assertNotIn("old-private", str(wait))
        self.assertNotIn("fixture-obscured", str(command))
        self.assertEqual(self.config, before)
        self.assertEqual(self.remote.read_text(), self.contents)

    def test_pruned_and_native_waits_and_split_options_use_one_canonical_command(self):
        self.instance["command"][4:7] = [
            "--config",
            str(self.remote),
            "--dir-cache-time",
            "7d",
            "--links",
        ]
        self.instance.pop("wait_for_url")
        first, wait = self.launch()
        self.instance["wait_for_url"] = wait["wait_for_url"]
        self.remote.write_text(self.contents.replace(":8181/", ":3333/"))
        self.assertEqual(self.launch()[0], first)
        self.assertEqual(first.count("--links"), 1)
        self.assertNotIn("7d", first)

    def test_ambiguous_owner_remote_command_wait_or_occupied_path_is_refused(self):
        saved = copy.deepcopy(self.instance)
        for changes in (
            {"zurg_enabled": True},
            {"decypharr_enabled": True},
            {"enabled": False},
            {"command": ["rclone", "mount", "foreign:", str(self.target)]},
            {"command": [*saved["command"], "--config=another.conf"]},
            {"command": [*saved["command"], "--webdav-url=https://example.invalid/"]},
            {"command": [*saved["command"], "--webdav-pass=fixture-private"]},
            {"command": [*saved["command"], "--", "extra"]},
            {"command": [*saved["command"], "--copy-links"]},
            {"command": [*saved["command"], "--devname=foreign:"]},
            {"command": [*saved["command"], "--log-file"]},
            {"command": [*saved["command"], "--log-file="]},
            {"command": [*saved["command"], "--log-file", "--no-traverse"]},
            {"wait_for_url": [{"url": "https://example.invalid/"}]},
        ):
            with self.subTest(fields=list(changes)):
                self.instance.update(changes)
                with self.assertRaisesRegex(ValueError, native.REFUSED):
                    self.launch()
                self.instance.clear()
                self.instance.update(saved)
        self.config["rclone"]["instances"]["another"] = dict(self.instance)
        with self.assertRaises(ValueError):
            self.launch()
        del self.config["rclone"]["instances"]["another"]
        (self.target / "keep").touch()
        with self.assertRaises(ValueError):
            self.launch()

    def test_foreign_and_unreadable_remote_fail_without_disclosing_private_rows(self):
        for data in (
            self.contents.replace("webdav", "local"),
            self.contents.replace(":8181/", ":9999/"),
            self.contents.replace("pass =", "unknown ="),
            self.contents + "pass = fixture-private\n",
            "malformed fixture-private",
        ):
            self.remote.write_text(data)
            with self.assertRaises(ValueError) as error:
                self.launch()
            self.assertEqual(str(error.exception), native.REFUSED)
        self.remote.unlink()
        self.remote.symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            self.launch()

    def test_changed_mount_or_conflicting_environment_after_wait_blocks_launch(self):
        saved = copy.deepcopy(self.instance)
        command, waits = self.launch()

        def verify(environment):
            native.verify_prepared_rclone(
                self.config, "owner", saved, command, waits, environment
            )

        verify({"RCLONE_CONFIG_OTHER_USER": "independent"})
        for key in ("RCLONE_CONFIG_MEDIA_URL", "RCLONE_WEBDAV_PASS", "RCLONE_DAEMON"):
            with self.assertRaises(ValueError):
                verify({key: "fixture-private"})
        self.service["frontend_port"] += 1
        with self.assertRaises(ValueError):
            verify({})
        self.service["frontend_port"] -= 1
        self.instance["command"].append("--no-checksum")
        with self.assertRaises(ValueError):
            verify({})

    def test_keep_both_literal_and_normalized_remote_overrides_out_of_prepared_launch(
        self,
    ):
        selected = self.root / "media-one"
        self.target.rename(selected)
        self.instance.update(mount_name="media-one")
        self.service.update(mount_path=str(selected))
        self.instance["command"][2:4] = ["media-one:", str(selected)]
        self.remote.write_text(self.contents.replace("[media]", "[media-one]"))
        command, waits = self.launch()
        for key in ("RCLONE_CONFIG_MEDIA-ONE_USER", "RCLONE_CONFIG_MEDIA_ONE_PASS"):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, native.REFUSED),
            ):
                native.verify_prepared_rclone(
                    self.config,
                    "owner",
                    self.instance,
                    command,
                    waits,
                    {key: "fixture"},
                )

    def test_only_major_owner_can_check_delivery_with_disabled_source(self):
        from utils.infinidysk_migration_admission import v2_migration_owner

        self.service["enabled"] = False
        before = copy.deepcopy(self.config)
        with self.assertRaises(ValueError):
            self.launch()
        with v2_migration_owner("postgres"), self.assertRaises(ValueError):
            self.launch()
        with v2_migration_owner("major"):
            command, waits = self.launch()
            self.assertIn("--dir-cache-time=20s", command)
            self.assertEqual(
                waits["wait_for_url"], [{"url": "http://127.0.0.1:3333/healthz"}]
            )
            native.verify_prepared_rclone(
                self.config, "owner", self.instance, command, waits, {}
            )
            with (
                patch.dict(self.instance, enabled=False),
                self.assertRaises(ValueError),
            ):
                self.launch()
        self.assertEqual(before, self.config)
        with self.assertRaises(ValueError):
            self.launch()

    def test_legacy_and_unrelated_mounts_are_untouched(self):
        self.service["runtime_generation"] = "1"
        self.assertEqual(self.launch(), (self.instance["command"], self.instance))
        self.service["runtime_generation"] = "2"
        self.instance["key_type"] = "realdebrid"
        self.assertEqual(self.launch(), (self.instance["command"], self.instance))

    def test_fresh_login_is_obscured_via_stdin_and_only_used_by_prepared_child(self):
        from utils import infinidysk_v2_runtime as runtime

        self.service["v2_data_dir"] = str(self.root / "fresh")
        before = copy.deepcopy(self.config)
        auth = runtime.native_auth(self.service, create=True)
        with (
            patch.object(native.shutil, "which", return_value="/usr/bin/rclone"),
            patch.object(
                native.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, b"fixture-obscured-native\n"
                ),
            ) as obscure,
        ):
            launch = native.prepared_webdav_environment(self.config)
        self.assertEqual(
            launch,
            {
                "RCLONE_WEBDAV_USER": auth["webdav_username"],
                "RCLONE_WEBDAV_PASS": "fixture-obscured-native",
            },
        )
        self.assertEqual(obscure.call_args.args[0], ["/usr/bin/rclone", "obscure", "-"])
        self.assertEqual(
            obscure.call_args.kwargs["input"], auth["webdav_password"].encode()
        )
        self.assertEqual(obscure.call_args.kwargs["env"], {})
        self.assertEqual(obscure.call_args.kwargs["timeout"], 5)
        self.assertEqual(self.config, before)
        self.assertEqual(self.remote.read_text(), self.contents)

    def test_imported_credentials_stay_in_the_retained_file_and_ambiguous_input_fails_closed(
        self,
    ):
        with (
            patch(
                "utils.infinidysk_v2_runtime.read_native_credentials",
                return_value={"webdav_password": None},
            ) as read,
            patch.object(native.shutil, "which", return_value="/usr/bin/rclone"),
            patch.object(native.subprocess, "run") as obscure,
        ):
            self.assertEqual(native.prepared_webdav_environment(self.config), {})
            for value in (
                {},
                {"webdav_password": ""},
                {"webdav_username": "invalid\n", "webdav_password": "private"},
            ):
                read.return_value = value
                with self.assertRaisesRegex(ValueError, native.REFUSED):
                    native.prepared_webdav_environment(self.config)
            obscure.assert_not_called()
            read.return_value = {
                "webdav_username": "fixture",
                "webdav_password": "fixture-private",
            }
            for failure in (
                OSError("fixture-private"),
                subprocess.TimeoutExpired(["rclone"], 5),
            ):
                obscure.side_effect = failure
                with self.assertRaises(ValueError) as error:
                    native.prepared_webdav_environment(self.config)
                self.assertEqual(str(error.exception), native.REFUSED)
        self.assertEqual(self.remote.read_text(), self.contents)

    def test_actual_prepared_process_uses_adapted_argv_and_no_legacy_auth(self):
        # Older discovery suites install permanent setup/process stubs. Load
        # this integration in a clean interpreter rather than reusing them.
        if os.environ.get("DUMB_RCLONE_LAUNCH_TEST") != "1":
            case = f"tests.{Path(__file__).stem}.{type(self).__name__}.{self._testMethodName}"
            result = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", case],
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "DUMB_RCLONE_LAUNCH_TEST": "1"},
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return
        from utils import processes, setup

        handler = object.__new__(processes.ProcessHandler)
        logger = Mock()
        with patch.object(processes.ProcessHandler, "_write_startup_state"):
            handler.init_attributes(logger)
        manager = Mock(config=self.config)
        manager.get.side_effect = self.config.get
        manager.get_instance.return_value = self.instance
        manager.find_key_for_process.return_value = "rclone", "owner"
        expected, waits = self.launch()
        before = copy.deepcopy(self.config)
        with (
            patch.object(processes, "CONFIG_MANAGER", manager),
            patch.object(
                native,
                "prepared_webdav_environment",
                return_value={
                    "RCLONE_WEBDAV_USER": "fixture-username",
                    "RCLONE_WEBDAV_PASS": "fixture-hidden-password",
                },
            ) as credentials,
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
            patch.object(processes, "wait_for_urls", return_value=(True, None)) as wait,
            patch.object(setup, "setup_project") as installer,
            patch.object(setup, "configure_project") as configure,
            patch.object(
                processes.subprocess, "Popen", side_effect=RuntimeError("fixture stop")
            ) as spawn,
            patch.object(processes, "notify_event"),
        ):
            success, error = handler.start_prepared_process(
                self.instance["process_name"]
            )
        self.assertFalse(success)
        self.assertIn("fixture stop", error)
        installer.assert_not_called()
        configure.assert_not_called()
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[0], waits["wait_for_url"])
        spawn.assert_called_once()
        credentials.assert_called_once_with(manager)
        self.assertEqual(
            spawn.call_args.kwargs["env"]["RCLONE_WEBDAV_PASS"],
            "fixture-hidden-password",
        )
        self.assertEqual(
            spawn.call_args.kwargs["env"]["RCLONE_WEBDAV_USER"], "fixture-username"
        )
        self.assertNotIn("fixture-hidden-password", str(logger.mock_calls))
        self.assertNotIn("fixture-hidden-password", str(os.environ))
        self.assertEqual(spawn.call_args.args[0], expected)
        self.assertEqual(self.config, before)
        manager.save_config.assert_not_called()
        for secret in ("old-private", "fixture-obscured", "fixture-rc"):
            self.assertNotIn(secret, str(logger.mock_calls))
