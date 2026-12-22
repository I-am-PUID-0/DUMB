import copy
import io
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from utils.cli_debrid_runtime import cli_battery_is_embedded, cli_mount_backend
from utils.cli_source_capabilities import cli_source_capability, effective_battery_mode
from utils.clyde_runtime import (
    _is_mountpoint,
    _prepare_storage_directory,
    prepare_clyde_launch,
)


class ClydeRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source with spaces"
        for leaf in ("utilities", "engine/cmd/clid-engine", "cli_battery/app", "bin"):
            (self.source / leaf).mkdir(parents=True, exist_ok=True)
        (self.source / "main.py").write_text("pass\n")
        (self.source / "utilities/builtin_engine.py").write_text(
            "def startup(settings=None): pass\n"
            "def control(action): pass\n"
            "def state(): pass\n"
            "def config_path(): pass\n"
            "def cache_dir(settings): pass\n"
            "def mount_path(settings): pass\n"
        )
        (self.source / "engine/go.mod").write_text("module example.invalid/engine\n")
        (self.source / "engine/cmd/clid-engine/main.go").write_text("package main\n")
        (self.source / "cli_battery/app/__init__.py").write_text(
            "from .direct_api import DirectAPI\n"
        )
        (self.source / "cli_battery/app/direct_api.py").write_text(
            "class DirectAPI: pass\n"
        )
        (self.source / "bin/clid-engine").write_text("#!/bin/sh\nexit 0\n")
        (self.source / "bin/clid-engine").chmod(0o755)
        self.config = {
            "repo_owner": "godver3",
            "repo_name": "clyde",
            "config_dir": str(self.source),
            "command": [str(self.source / "venv/bin/python"), "main.py"],
            "config_file": str(self.root / "persistent/config/config.json"),
            "battery_mode": "standalone",
            "env": {
                "USER_CONFIG": str(self.root / "persistent/config"),
                "USER_LOGS": str(self.root / "persistent/logs"),
                "USER_DB_CONTENT": str(self.root / "persistent/db_content"),
                "CLI_DEBRID_PORT": "5017",
                "CLID_ENGINE_MOUNT_PATH": str(self.root / "mount"),
                "CUSTOM_VALUE": "preserve",
            },
        }
        self.control = self.root / "control"

    def prepare(self, **overrides):
        return prepare_clyde_launch(
            {**self.config, **overrides},
            str(self.root / "data"),
            os.geteuid(),
            os.getegid(),
            control_root=self.control,
        )

    def test_current_official_launch_is_isolated_without_changing_saved_choices(self):
        before = copy.deepcopy(self.config)
        command, env = self.prepare()
        self.assertEqual(self.config, before)
        self.assertEqual(command[1:4], ["-m", "supervisor.supervisord", "-n"])
        self.assertEqual(command[-1], str(self.control / "supervisord.conf"))
        self.assertEqual(env["CLID_ENGINE_BIN"], str(self.source / "bin/clid-engine"))
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(self.control))
        self.assertEqual(env["PUID"], str(os.geteuid()))
        self.assertEqual(env["PGID"], str(os.getegid()))
        content = (self.control / "supervisord.conf").read_text()
        self.assertEqual(content.count("[program:"), 2)
        self.assertIn("[program:primary_app]", content)
        self.assertIn("[program:mount_engine]", content)
        self.assertNotIn("phalanx", content)
        self.assertNotIn("secondary_app", content)
        self.assertIn("stopwaitsecs=30", content)
        self.assertIn("stopasgroup=true", content)
        for path in (self.control, *self.control.iterdir()):
            self.assertEqual(path.stat().st_uid, os.geteuid())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)

    def test_missing_data_root_uses_container_default(self):
        command, env = prepare_clyde_launch(
            self.config,
            None,
            os.geteuid(),
            os.getegid(),
            control_root=self.control,
        )

        self.assertIn("supervisor.supervisord", command)
        self.assertEqual(env["CLID_ENGINE_BIN"], str(self.source / "bin/clid-engine"))

    def test_explicit_native_identity_environment_is_preserved(self):
        self.config["env"].update(PUID="1234", PGID="2345")
        _command, env = self.prepare()
        self.assertEqual((env["PUID"], env["PGID"]), ("1234", "2345"))

    def test_custom_commands_forks_and_legacy_source_are_not_wrapped(self):
        for changes in (
            {"command": [str(self.source / "venv/bin/python"), "custom.py"]},
            {"command": ["python", "main.py"]},
            {"repo_owner": "example-owner"},
        ):
            with self.subTest(changes=changes):
                config = {**self.config, **changes}
                command, env = prepare_clyde_launch(
                    config,
                    "/data",
                    os.geteuid(),
                    os.getegid(),
                    control_root=self.control,
                )
                self.assertEqual(command, config["command"])
                self.assertEqual(env, {})
        self.assertFalse(self.control.exists())
        (self.source / "cli_battery/app/__init__.py").write_text(
            "def create_app(): pass\n"
        )
        (self.source / "cli_battery/main.py").write_text("# legacy entry\n")
        command, env = self.prepare(
            release_version_enabled=True, release_version="v0.6.07"
        )
        self.assertEqual(command, self.config["command"])
        self.assertEqual(env, {})

    def test_unlisted_official_commit_uses_verified_installed_controller_contract(self):
        from utils.cli_source_capabilities import cli_source_supports_builtin

        config = {**self.config, "commit_sha": "1" * 40}
        self.assertFalse(cli_source_supports_builtin(config))
        self.assertTrue(cli_source_supports_builtin(config, installed=True))
        command, _env = self.prepare(commit_sha="1" * 40)
        self.assertIn("supervisor.supervisord", command)
        (self.source / "utilities/builtin_engine.py").write_text(
            "def startup(required_argument): pass\n"
        )
        self.assertFalse(cli_source_supports_builtin(config, installed=True))

    def test_missing_engine_does_not_become_successful_partial_installation(self):
        (self.source / "bin/clid-engine").unlink()
        with self.assertRaisesRegex(ValueError, "mount binary"):
            self.prepare()
        self.assertFalse(self.control.exists())

    def test_native_custom_cache_is_preserved_and_prepared(self):
        native = Path(self.config["config_file"])
        native.parent.mkdir(parents=True)
        cache = self.root / "chosen-cache"
        saved = json.dumps(
            {"Built-in Mount": {"enabled": True, "cache_dir": str(cache)}}
        )
        native.write_text(saved)
        self.prepare()
        self.assertTrue(cache.is_dir())
        self.assertEqual(native.read_text(), saved)
        self.assertIn(repr(str(cache)), (self.control / "launch.py").read_text())

    def test_mountpoint_creation_preserves_existing_contents_and_permissions(self):
        self.prepare()
        mount = Path(self.config["env"]["CLID_ENGINE_MOUNT_PATH"])
        self.assertTrue(mount.is_dir())
        mount.chmod(0o711)
        (mount / "retain-media").write_text("keep")
        before = mount.stat()
        self.prepare()
        after = mount.stat()
        self.assertEqual(
            (before.st_uid, before.st_gid, before.st_mode),
            (after.st_uid, after.st_gid, after.st_mode),
        )
        self.assertEqual((mount / "retain-media").read_text(), "keep")
        self.config["env"]["CLID_ENGINE_MOUNT_PATH"] = "/etc"
        with self.assertRaisesRegex(ValueError, "dedicated storage"):
            self.prepare()

    def test_existing_empty_canonical_mountpoint_is_claimed_by_service_user(self):
        mount = self.root / "mnt" / "clid"
        mount.mkdir(parents=True)
        state = {"claimed": False}
        real_stat = os.stat
        original_mode = stat.S_IMODE(real_stat(mount).st_mode)

        def fake_stat(target, *args, **kwargs):
            result = real_stat(target, *args, **kwargs)
            if os.fspath(target) == os.fspath(mount):
                fields = list(result)
                fields[0] = stat.S_IFDIR | 0o755
                fields[4] = 1000 if state["claimed"] else 0
                fields[5] = 1000 if state["claimed"] else 0
                return os.stat_result(fields)
            return result

        def fake_chown(_path, _uid, _gid, **_kwargs):
            state["claimed"] = True

        with (
            patch("utils.clyde_runtime._DEFAULT_CLYDE_MOUNT_PATH", mount),
            patch("utils.clyde_runtime.os.geteuid", return_value=0, create=True),
            patch("utils.clyde_runtime.os.stat", side_effect=fake_stat),
            patch(
                "utils.clyde_runtime.os.chown", side_effect=fake_chown, create=True
            ) as chown,
            patch("utils.clyde_runtime._is_mountpoint", return_value=False),
        ):
            _prepare_storage_directory(mount, 1000, 1000, mount=True, canonical=True)

        chown.assert_called_once_with(mount, 1000, 1000, follow_symlinks=False)
        self.assertTrue(state["claimed"])
        self.assertEqual(stat.S_IMODE(real_stat(mount).st_mode), original_mode)

    def test_canonical_mountpoint_repair_refuses_nonempty_or_mounted_paths(self):
        for mounted in (False, True):
            with self.subTest(mounted=mounted):
                mount = self.root / f"mnt-{mounted}" / "clid"
                mount.mkdir(parents=True)
                if not mounted:
                    (mount / "keep").write_text("preserve")
                real_stat = os.stat

                def fake_stat(target, *args, **kwargs):
                    result = real_stat(target, *args, **kwargs)
                    if os.fspath(target) == os.fspath(mount):
                        fields = list(result)
                        fields[0] = stat.S_IFDIR | 0o755
                        fields[4] = 0
                        fields[5] = 0
                        return os.stat_result(fields)
                    return result

                with (
                    patch("utils.clyde_runtime._DEFAULT_CLYDE_MOUNT_PATH", mount),
                    patch(
                        "utils.clyde_runtime.os.geteuid", return_value=0, create=True
                    ),
                    patch("utils.clyde_runtime.os.stat", side_effect=fake_stat),
                    patch("utils.clyde_runtime.os.chown", create=True) as chown,
                    patch("utils.clyde_runtime._is_mountpoint", return_value=mounted),
                ):
                    message = "already mounted" if mounted else "must be empty"
                    with self.assertRaisesRegex(ValueError, message):
                        _prepare_storage_directory(
                            mount, 1000, 1000, mount=True, canonical=True
                        )

                chown.assert_not_called()
                if not mounted:
                    self.assertEqual((mount / "keep").read_text(), "preserve")

    def test_existing_custom_mountpoint_is_never_reowned(self):
        mount = self.root / "custom-clid"
        mount.mkdir()
        real_stat = os.stat

        def fake_stat(target, *args, **kwargs):
            result = real_stat(target, *args, **kwargs)
            if os.fspath(target) == os.fspath(mount):
                fields = list(result)
                fields[0] = stat.S_IFDIR | 0o755
                fields[4] = 0
                fields[5] = 0
                return os.stat_result(fields)
            return result

        with (
            patch("utils.clyde_runtime.os.geteuid", return_value=0, create=True),
            patch("utils.clyde_runtime.os.stat", side_effect=fake_stat),
            patch("utils.clyde_runtime.os.chown", create=True) as chown,
            patch("utils.clyde_runtime._is_mountpoint", return_value=False),
        ):
            with self.assertRaisesRegex(ValueError, "must be writable"):
                _prepare_storage_directory(
                    mount, 1000, 1000, mount=True, canonical=False
                )

        chown.assert_not_called()

    def test_mountinfo_detects_exact_bind_mount_targets(self):
        mount = Path("/mnt/clid")
        record = "36 25 0:27 / /mnt/clid rw,relatime shared:1 - ext4 /dev/loop0 rw\n"
        with (
            patch("utils.clyde_runtime.os.path.ismount", return_value=False),
            patch("utils.clyde_runtime._mountinfo_escape", return_value="/mnt/clid"),
            patch("utils.clyde_runtime.Path.open", return_value=io.StringIO(record)),
        ):
            self.assertTrue(_is_mountpoint(mount))

    def test_native_cache_cannot_grant_ownership_beneath_system_paths(self):
        self.prepare()
        native = Path(self.config["env"]["USER_CONFIG"]) / "config.json"
        for directory in (
            "/etc/systemd/system/example.service.d",
            "/usr/local/share/example",
            "/opt/other-service/cache",
        ):
            with self.subTest(directory=directory):
                native.write_text(
                    json.dumps(
                        {"Built-in Mount": {"enabled": True, "cache_dir": directory}}
                    )
                )
                with (
                    patch("utils.clyde_runtime.os.mkdir") as mkdir,
                    patch("utils.clyde_runtime.os.chown") as chown,
                ):
                    with self.assertRaisesRegex(ValueError, "protected system"):
                        self.prepare()
                mkdir.assert_not_called()
                chown.assert_not_called()

    def test_existing_native_cache_is_not_reowned_and_unwritable_parent_is_refused(
        self,
    ):
        self.prepare()
        native = Path(self.config["env"]["USER_CONFIG"]) / "config.json"
        cache = self.root / "chosen-cache"
        cache.mkdir(mode=0o755)
        (cache / "retain").write_text("keep")
        native.write_text(
            json.dumps({"Built-in Mount": {"enabled": True, "cache_dir": str(cache)}})
        )
        before = cache.stat()
        with patch("utils.clyde_runtime.os.chown") as chown:
            self.prepare()
        chown.assert_not_called()
        self.assertEqual(
            (cache.stat().st_uid, cache.stat().st_gid, cache.stat().st_mode),
            (before.st_uid, before.st_gid, before.st_mode),
        )
        self.assertEqual((cache / "retain").read_text(), "keep")
        cache.chmod(0o500)
        native.write_text(
            json.dumps(
                {"Built-in Mount": {"enabled": True, "cache_dir": str(cache / "new")}}
            )
        )
        with self.assertRaisesRegex(ValueError, "must be writable"):
            self.prepare()
        self.assertFalse((cache / "new").exists())
        cache.chmod(0o755)

    def test_persistent_engine_fallback_replaces_missing_source_default(self):
        source_engine = self.source / "bin/clid-engine"
        self.config["env"]["CLID_ENGINE_BIN"] = str(source_engine)
        source_engine.unlink()
        persistent_engine = self.root / "data/cli_debrid/bin/clid-engine"
        persistent_engine.parent.mkdir(parents=True)
        persistent_engine.write_text("#!/bin/sh\nexit 0\n")
        persistent_engine.chmod(0o755)

        _command, env = self.prepare()

        self.assertEqual(env["CLID_ENGINE_BIN"], str(persistent_engine))

    def test_disabled_native_engine_does_not_require_missing_binary(self):
        (self.source / "bin/clid-engine").unlink()
        native = Path(self.config["env"]["USER_CONFIG"]) / "config.json"
        native.parent.mkdir(parents=True)
        native.write_text(
            json.dumps(
                {
                    "Built-in Mount": {"enabled": False},
                    "Usenet Provider": {"enabled": False, "provider": "builtin"},
                }
            )
        )

        command, _env = self.prepare()

        self.assertIn("supervisor.supervisord", command)
        self.assertFalse((self.root / "data/cli_debrid/bin/clid-engine").exists())

    def test_disabled_native_engine_does_not_prepare_unused_upstream_cache(self):
        native = Path(self.config["env"]["USER_CONFIG"]) / "config.json"
        native.parent.mkdir(parents=True)
        original = json.dumps(
            {
                "Built-in Mount": {"enabled": False, "cache_dir": "/user/cache/engine"},
                "File Management": {"original_files_path": "/mnt/legacy"},
            }
        )
        native.write_text(original)
        command, _env = self.prepare()
        self.assertIn("supervisor.supervisord", command)
        launcher = (self.control / "launch.py").read_text()
        self.assertNotIn("os.makedirs(", launcher)
        self.assertFalse((self.root / "persistent/db_content/engine-cache").exists())
        self.assertEqual(native.read_text(), original)

    def test_private_control_files_never_follow_links_or_repair_permissions(self):
        self.control.mkdir(mode=0o700)
        target = self.root / "preserve"
        target.write_text("retain")
        (self.control / "launch.py").symlink_to(target)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(target.read_text(), "retain")
        (self.control / "launch.py").unlink()
        self.control.chmod(0o755)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(stat.S_IMODE(self.control.stat().st_mode), 0o755)

    def test_live_socket_is_preserved_and_closed_socket_recovered(self):
        import socket

        self.prepare()
        path = self.control / "supervisor.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen(1)
            with self.assertRaisesRegex(
                ValueError, "active but its saved process does not match"
            ):
                self.prepare()
            self.assertTrue(path.exists())
        self.prepare()
        self.assertFalse(path.exists())

    def test_active_controller_is_not_reconfigured_or_duplicated(self):
        self.prepare()
        content = (self.control / "supervisord.conf").read_bytes()
        (self.control / "supervisor.pid").write_text(str(os.getpid()))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.control / "supervisor.sock"))
            listener.listen()
            with patch(
                "utils.clyde_runtime._clyde_supervisor_process_state",
                return_value=True,
            ):
                with self.assertRaisesRegex(ValueError, "already running"):
                    self.prepare()
        self.assertEqual((self.control / "supervisord.conf").read_bytes(), content)

    def test_reused_pid_and_stale_socket_are_cleared_without_signalling_foreign_pid(
        self,
    ):
        self.prepare()
        pid_file = self.control / "supervisor.pid"
        socket_path = self.control / "supervisor.sock"
        pid_file.write_text(str(os.getpid()))
        stale_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale_socket.bind(str(socket_path))
        stale_socket.close()

        with patch("utils.clyde_runtime.os.kill") as kill:
            command, _env = self.prepare()

        kill.assert_not_called()
        self.assertIn("supervisor.supervisord", command)
        self.assertTrue(Path(f"/proc/{os.getpid()}").exists())
        self.assertFalse(pid_file.exists())
        self.assertFalse(socket_path.exists())

    def test_live_socket_is_preserved_when_pid_belongs_to_another_process(self):
        self.prepare()
        pid_file = self.control / "supervisor.pid"
        socket_path = self.control / "supervisor.sock"
        pid_file.write_text(str(os.getpid()))
        content = (self.control / "supervisord.conf").read_bytes()

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(socket_path))
            listener.listen()
            with self.assertRaisesRegex(ValueError, "socket is active"):
                self.prepare()

        self.assertEqual((self.control / "supervisord.conf").read_bytes(), content)
        self.assertTrue(pid_file.exists())
        self.assertTrue(socket_path.exists())

    def test_untrusted_or_unbounded_pid_state_is_rejected_without_blocking(self):
        self.prepare()
        pid = self.control / "supervisor.pid"
        os.mkfifo(pid, 0o600)
        with self.assertRaises(ValueError):
            self.prepare()
        pid.unlink()
        pid.write_text("1" * 33)
        with self.assertRaises(ValueError):
            self.prepare()

    def test_control_shim_rejects_unrelated_programs_and_global_operations(self):
        self.prepare()
        for args in (("start", "phalanx_db"), ("shutdown",), ("restart", "all")):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(self.control / "control.py"), *args],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("only Clyde", result.stderr)

    def test_command_quoting_and_private_paths_reject_line_injection(self):
        command, _env = self.prepare()
        self.assertEqual(command[0], self.config["command"][0])
        content = (self.control / "supervisord.conf").read_text()
        row = next(line for line in content.splitlines() if line.startswith("command="))
        self.assertEqual(shlex.split(row.removeprefix("command="))[0], command[0])
        self.config["env"]["USER_LOGS"] = str(self.root / "logs\n[program:foreign]")
        with self.assertRaises(ValueError):
            self.prepare()

    def test_mount_auto_distinguishes_new_existing_builtin_and_external(self):
        self.assertEqual(cli_mount_backend(self.config), "builtin")
        native = Path(self.config["config_file"])
        native.parent.mkdir(parents=True)
        for value, expected in (
            ({"File Management": {"original_files_path": "/mnt/legacy"}}, "zurg"),
            ({"Built-in Mount": {"enabled": True}}, "builtin"),
            ({"Built-in Mount": {"run_alongside": True}}, "builtin"),
            ({"Usenet Provider": {"enabled": True, "provider": "nzbdav"}}, "external"),
            ({"Usenet Provider": {"enabled": True, "provider": "builtin"}}, "builtin"),
        ):
            with self.subTest(value=value):
                saved = json.dumps(value)
                native.write_text(saved)
                self.assertEqual(cli_mount_backend(self.config), expected)
                self.assertEqual(native.read_text(), saved)
        native.write_text("not JSON")
        with self.assertRaises(ValueError):
            cli_mount_backend(self.config)
        self.assertEqual(
            cli_mount_backend({**self.config, "mount_backend": "external"}), "external"
        )

    def test_native_user_config_wins_over_the_saved_default_config_file(self):
        obsolete = self.root / "obsolete/config.json"
        obsolete.parent.mkdir()
        obsolete.write_text(json.dumps({"Built-in Mount": {"enabled": True}}))
        native = Path(self.config["env"]["USER_CONFIG"]) / "config.json"
        native.parent.mkdir(parents=True)
        native.write_text(
            json.dumps({"File Management": {"original_files_path": "/mnt/legacy"}})
        )
        self.config["config_file"] = str(obsolete)
        self.assertEqual(cli_mount_backend(self.config), "zurg")

    def test_obsolete_standalone_preference_survives_upgrade_without_a_child(self):
        (self.source / "cli_battery/main.py").write_text("# retained old entry\n")
        self.assertEqual(effective_battery_mode(self.config), "embedded")
        self.assertEqual(self.config["battery_mode"], "standalone")
        downgrade = {
            **self.config,
            "release_version_enabled": True,
            "release_version": "v0.7.28",
        }
        self.assertEqual(effective_battery_mode(downgrade), "embedded")
        self.assertEqual(
            effective_battery_mode(downgrade, installed=False), "standalone"
        )
        self.assertEqual(
            effective_battery_mode({**self.config, "repo_owner": "custom"}),
            "embedded",
        )
        (self.source / "cli_battery/app/__init__.py").write_text(
            "def create_app(): pass\n"
        )
        self.assertEqual(effective_battery_mode(self.config), "standalone")

    def test_installed_fork_battery_authority_does_not_grant_engine_support(self):
        fork = {**self.config, "repo_owner": "example-owner"}
        battery = {
            "enabled": True,
            "config_dir": str(self.source),
            "command": [str(self.source / "venv/bin/python"), "cli_battery/main.py"],
        }
        self.assertIsNone(cli_source_capability(fork)["battery_mode"])
        self.assertEqual(effective_battery_mode(fork), "embedded")
        self.assertEqual(effective_battery_mode(fork, installed=False), "standalone")
        self.assertTrue(cli_battery_is_embedded(fork, battery))
        self.assertFalse(
            cli_battery_is_embedded(
                fork, {**battery, "command": ["python", "operator_battery.py"]}
            )
        )
        command, env = self.prepare(repo_owner="example-owner")
        self.assertEqual(command, self.config["command"])
        self.assertEqual(env, {})
        (self.source / "cli_battery/app/__init__.py").write_text(
            "def create_app(): pass\n"
        )
        (self.source / "cli_battery/main.py").write_text("# standalone fork\n")
        self.assertFalse(cli_battery_is_embedded(fork, battery))
        self.assertEqual(effective_battery_mode(fork), "standalone")

    def test_selected_source_contract_preserves_legacy_pins_and_custom_forks(self):
        for repository in ("cli_debrid", "clyde"):
            for selector in (
                {},
                {"branch_enabled": True, "branch": "dev"},
                {"release_version_enabled": True, "release_version": "latest"},
            ):
                self.assertEqual(
                    cli_source_capability(
                        {**self.config, "repo_name": repository, **selector}
                    )["battery_mode"],
                    "embedded",
                )
        self.assertEqual(
            cli_source_capability(
                {
                    **self.config,
                    "release_version_enabled": True,
                    "release_version": "v0.7.28",
                }
            )["battery_mode"],
            "standalone",
        )
        self.assertIsNone(
            cli_source_capability({**self.config, "repo_owner": "custom"})[
                "battery_mode"
            ]
        )


if __name__ == "__main__":
    unittest.main()
