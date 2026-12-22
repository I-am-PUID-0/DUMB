"""Filesystem preflight must not walk remote aliases or overstate access."""

import copy
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from utils.arrangement_preflight import _probe, storage_checks


class StoragePathSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o711)

    def no_remote_metadata(self, remote, path):
        original = Path.lstat
        touched = []

        def guarded(candidate, *args, **kwargs):
            touched.append(str(candidate))
            if str(candidate) == str(remote) or str(candidate).startswith(
                str(remote) + "/"
            ):
                raise AssertionError("remote metadata touched")
            return original(candidate, *args, **kwargs)

        with (
            patch("utils.arrangement_preflight.Path.lstat", guarded),
            patch(
                "utils.arrangement_preflight.os.statvfs",
                side_effect=AssertionError("remote statvfs"),
            ),
            patch(
                "utils.arrangement_preflight.os.path.realpath",
                side_effect=AssertionError("unbounded realpath"),
            ),
        ):
            result = _probe(
                str(path),
                12345,
                12345,
                False,
                [("/", "overlay"), (str(remote), "fuse.rclone")],
            )
        self.assertIsNone(result["accessible"])
        self.assertEqual(result["filesystem"], "fuse.rclone")
        return touched

    def test_symlink_alias_child_mount_is_classified_before_metadata(self):
        real = self.root / "real"
        real.mkdir(mode=0o755)
        (real / "remote").mkdir()
        (self.root / "alias").symlink_to(real, target_is_directory=True)
        touched = self.no_remote_metadata(
            real / "remote", self.root / "alias/remote/library"
        )
        self.assertNotIn(str(self.root / "alias/remote"), touched)

    def test_relative_symlink_and_dotdot_keep_canonical_mount_identity(self):
        real = self.root / "real"
        (real / "inner").mkdir(parents=True, mode=0o755)
        (real / "remote").mkdir()
        (self.root / "alias").symlink_to("real/inner", target_is_directory=True)
        self.no_remote_metadata(real / "remote", self.root / "alias/../remote/library")

    def test_absolute_symlink_to_remote_never_traverses_target(self):
        remote = self.root / "remote"
        remote.mkdir()
        (self.root / "alias").symlink_to(
            str(remote / "nested"), target_is_directory=True
        )
        self.no_remote_metadata(remote, self.root / "alias/library")

    def test_execute_only_ancestors_allow_writable_final_directory(self):
        ancestor = self.root / "searchable"
        ancestor.mkdir(mode=0o711)
        final = ancestor / "config"
        final.mkdir()
        final.chmod(0o777)
        result = _probe(str(final), 12345, 12345, True, [("/", "overlay")])
        self.assertTrue(result["present"])
        self.assertTrue(result["accessible"])

    def test_readonly_filesystem_never_reports_writable_even_for_root(self):
        final = self.root / "config"
        final.mkdir(mode=0o777)
        capacity = types.SimpleNamespace(
            f_bavail=100000, f_frsize=4096, f_flag=os.ST_RDONLY
        )
        with patch("utils.arrangement_preflight.os.statvfs", return_value=capacity):
            result = _probe(str(final), 0, 0, True, [("/", "overlay")])
        self.assertFalse(result["accessible"])
        self.assertIn("read-only", result["reason"])

    def test_missing_directory_uses_nearest_writable_ancestor_without_creating_it(self):
        self.root.chmod(0o777)
        absent = self.root / "missing/child"
        result = _probe(str(absent), 12345, 12345, True, [("/", "overlay")])
        self.assertFalse(result["present"])
        self.assertTrue(result["accessible"])
        self.assertFalse((self.root / "missing").exists())

    def test_installer_creation_preserves_service_search_and_controller_write_checks(
        self,
    ):
        service_owner = (os.geteuid() + 10000, os.getegid() + 10000)
        missing = self.root / "new-runtime/config"
        result = _probe(
            str(missing),
            *service_owner,
            True,
            [("/", "overlay")],
            create_owner=(0, 0),
        )
        self.assertTrue(result["accessible"])
        self.assertFalse(missing.exists())
        no_controller_write = _probe(
            str(missing),
            *service_owner,
            True,
            [("/", "overlay")],
            create_owner=service_owner,
        )
        self.assertFalse(no_controller_write["accessible"])
        self.root.chmod(0o777)
        cannot_assign_owner = _probe(
            str(missing),
            *service_owner,
            True,
            [("/", "overlay")],
            create_owner=(os.geteuid() + 20000, os.getegid() + 20000),
        )
        self.assertFalse(cannot_assign_owner["accessible"])
        self.assertIn("cannot assign", cannot_assign_owner["reason"])
        self.root.chmod(0o700)
        no_service_search = _probe(
            str(missing),
            *service_owner,
            True,
            [("/", "overlay")],
            create_owner=(os.geteuid(), os.getegid()),
        )
        self.assertFalse(no_service_search["accessible"])

    def test_installer_creation_cannot_override_a_readonly_filesystem(self):
        capacity = types.SimpleNamespace(
            f_bavail=100000, f_frsize=4096, f_flag=os.ST_RDONLY
        )
        with patch("utils.arrangement_preflight.os.statvfs", return_value=capacity):
            result = _probe(
                str(self.root / "new-runtime"),
                os.geteuid() + 10000,
                os.getegid() + 10000,
                True,
                [("/", "overlay")],
                create_owner=(os.geteuid(), os.getegid()),
            )
        self.assertFalse(result["accessible"])
        self.assertIn("read-only", result["reason"])

    def test_planned_application_read_checks_only_existing_ancestor_search(self):
        missing = self.root / "new-application"
        args = (str(missing), 12345, 12345, False, [("/", "overlay")])
        self.assertFalse(_probe(*args)["accessible"])
        self.assertTrue(_probe(*args, read_after_create=True)["accessible"])
        self.assertFalse(missing.exists())
        self.root.chmod(0o700)
        self.assertFalse(_probe(*args, read_after_create=True)["accessible"])

    def test_planned_application_read_still_requires_existing_directory_read(self):
        application = self.root / "application"
        application.mkdir(mode=0o111)
        result = _probe(
            str(application),
            12345,
            12345,
            False,
            [("/", "overlay")],
            read_after_create=True,
        )
        self.assertFalse(result["accessible"])

    def test_planned_application_read_does_not_weaken_explicit_writes(self):
        capacity = types.SimpleNamespace(
            f_bavail=100000, f_frsize=4096, f_flag=os.ST_RDONLY
        )
        with patch("utils.arrangement_preflight.os.statvfs", return_value=capacity):
            result = _probe(
                str(self.root / "new-application"),
                0,
                0,
                True,
                [("/", "overlay")],
                read_after_create=True,
            )
        self.assertFalse(result["accessible"])
        self.assertIn("read-only", result["reason"])

    def test_symlink_cycle_has_a_bounded_metadata_budget(self):
        (self.root / "loop").symlink_to("loop", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            _probe(str(self.root / "loop/child"), 0, 0, False, [("/", "overlay")])


class BazarrStoragePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o711)
        self.install = self.root / "application"
        self.install.mkdir(mode=0o755)
        self.data = self.root / "runtime-data"
        self.config = {
            "puid": os.geteuid() + 10000,
            "pgid": os.getegid() + 10000,
            "bazarr": {
                "enabled": False,
                "config_dir": str(self.install),
                "config_file": str(self.data / "config/config.yaml"),
                "command": ["python", "bazarr.py", "--config", str(self.data)],
            },
        }

    def checks(self):
        return storage_checks(
            {"services": [{"id": "bazarr", "service_key": "bazarr"}]},
            {"optional_services": ["bazarr"]},
            self.config,
            self.config,
            mounts=[("/", "overlay")],
        )

    def test_installer_owned_bazarr_tree_does_not_require_service_write_access(self):
        before = copy.deepcopy(self.config)
        with patch("os.chown", side_effect=AssertionError("preflight changed owner")):
            checks = {item["path"]: item for item in self.checks()}
        self.assertTrue(checks[str(self.install)]["ok"])
        self.assertIs(checks[str(self.data)]["ok"], os.geteuid() == 0)
        self.assertFalse(checks[str(self.data)]["present"])
        self.assertFalse(self.data.exists())
        self.assertEqual(self.config, before)

    def test_existing_bazarr_runtime_data_still_requires_service_write_access(self):
        self.data.mkdir(mode=0o755)
        checks = {item["path"]: item for item in self.checks()}
        self.assertIs(checks[str(self.data)]["ok"], False)
        self.assertTrue(checks[str(self.data)]["present"])

    def test_existing_bazarr_application_must_remain_readable_by_the_service(self):
        self.install.chmod(0o700)
        checks = {item["path"]: item for item in self.checks()}
        installation = checks[str(self.install)]
        self.assertIs(installation["ok"], False)
        self.assertTrue(installation["present"])
        self.assertTrue(installation["critical"])
        self.assertIn("read/search", installation["detail"])
        self.assertEqual(len(checks), 2)

    def test_missing_bazarr_application_uses_installer_creation_permissions(self):
        self.install.rmdir()
        checks = {item["path"]: item for item in self.checks()}
        self.assertIs(checks[str(self.install)]["ok"], True)
        self.assertFalse(checks[str(self.install)]["present"])
        self.assertFalse(self.install.exists())

    def test_unavailable_bazarr_service_access_metadata_stays_unknown(self):
        def probe(path, uid, gid, write, mounts, **kwargs):
            if path == str(self.install) and not write:
                raise OSError("metadata unavailable")
            return _probe(path, uid, gid, write, mounts, **kwargs)

        with patch("utils.arrangement_preflight._probe", side_effect=probe):
            checks = {item["path"]: item for item in self.checks()}
        self.assertIsNone(checks[str(self.install)]["ok"])
        self.assertIn("could not be checked", checks[str(self.install)]["detail"])

    def test_bazarr_default_runtime_data_is_checked_separately_from_installation(self):
        self.config["bazarr"]["command"] = ["python", "bazarr.py"]
        calls = []

        def probe(path, *args, **kwargs):
            calls.append(path)
            return {"present": None, "accessible": None, "reason": "Unverified"}

        with patch("utils.arrangement_preflight._probe", side_effect=probe):
            checks = self.checks()
        self.assertIn("/bazarr/data", calls)
        self.assertEqual(len(checks), 2)
        self.assertTrue(all(item["ok"] is None for item in checks))


class ApplicationStoragePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o711)
        self.install = self.root / "application"
        self.install.mkdir(mode=0o755)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o755)
        self.logs = self.root / "logs"
        self.logs.mkdir(mode=0o777)
        self.logs.chmod(0o777)
        self.service_owner = (os.geteuid() + 10000, os.getegid() + 10000)

    def config(self, key):
        block = {
            "enabled": False,
            "config_dir": str(self.install),
            "config_file": str(self.state / "settings.json"),
            "log_file": str(self.logs / "service.log"),
        }
        if key == "cli_debrid":
            block["env"] = {
                "USER_CONFIG": str(self.state / "config"),
                "USER_LOGS": str(self.logs),
                "USER_DB_CONTENT": str(self.state / "database"),
            }
        return {
            "puid": self.service_owner[0],
            "pgid": self.service_owner[1],
            "data_root": str(self.root / "persistent"),
            key: block,
        }

    def checks(self, key, config, *, root_controller=True):
        payload = (
            {"core_services": [{"name": key}]}
            if key == "cli_debrid"
            else {"optional_services": [key]}
        )
        if root_controller:
            with (
                patch("utils.arrangement_preflight.os.geteuid", return_value=0),
                patch("utils.arrangement_preflight.os.getegid", return_value=0),
            ):
                records = storage_checks(
                    {"services": [{"id": key, "service_key": key}]},
                    payload,
                    config,
                    config,
                    mounts=[("/", "overlay")],
                )
        else:
            records = storage_checks(
                {"services": [{"id": key, "service_key": key}]},
                payload,
                config,
                config,
                mounts=[("/", "overlay")],
            )
        return {record["path"]: record for record in records}

    def test_optional_installers_and_existing_private_state(self):
        for key in ("kavita", "navidrome", "kometa"):
            with self.subTest(key=key):
                config = self.config(key)
                config[key].update(
                    runtime_dir=str(self.install), data_dir=str(self.state)
                )
                if key == "navidrome":
                    config[key]["config_dir"] = str(self.state / "config")
                checks = self.checks(key, config)
                self.assertTrue(checks[str(self.install)]["ok"])
                self.assertFalse(checks[str(self.state)]["ok"])

    def test_navidrome_requires_existing_but_not_writable_music_folder(self):
        config = self.config("navidrome")
        folder = self.root / "music"
        config["navidrome"]["music_folder"] = str(folder)
        missing = self.checks("navidrome", config)[str(folder)]
        self.assertTrue(missing["critical"])
        self.assertFalse(missing["ok"])
        self.assertFalse(folder.exists())
        folder.mkdir(mode=0o555)
        self.assertTrue(self.checks("navidrome", config)[str(folder)]["ok"])

    def writable_state(self, key):
        self.state.chmod(0o777)
        if key == "cli_debrid":
            for name in ("config", "database"):
                directory = self.state / name
                directory.mkdir(exist_ok=True)
                directory.chmod(0o777)

    def test_root_owned_programs_do_not_require_service_write_access(self):
        original_lstat = Path.lstat

        def root_owned(path, *args, **kwargs):
            info = original_lstat(path, *args, **kwargs)
            if path == self.install:
                return types.SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_gid=0)
            return info

        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                self.writable_state(key)
                before = copy.deepcopy(config)
                with patch("utils.arrangement_preflight.Path.lstat", root_owned):
                    checks = self.checks(key, config)
                self.assertTrue(checks[str(self.install)]["ok"])
                self.assertTrue(
                    checks[str(self.install)]["label"].startswith(
                        "Application installation:"
                    )
                )
                self.assertTrue(all(record["ok"] is True for record in checks.values()))
                self.assertEqual(before, config)

    def test_custom_state_and_log_paths_are_checked_separately(self):
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                self.writable_state(key)
                checks = self.checks(key, config)
                expected = {str(self.install), str(self.state)}
                if key == "cli_debrid":
                    expected |= {
                        str(self.state / "config"),
                        str(self.state / "database"),
                        str(self.logs),
                    }
                self.assertEqual(expected, set(checks))

    def test_clyde_default_trailing_slashes_do_not_duplicate_state_checks(self):
        config = self.config("cli_debrid")
        self.writable_state("cli_debrid")
        config["cli_debrid"]["config_file"] = str(self.state / "config/settings.json")
        for key, value in config["cli_debrid"]["env"].items():
            config["cli_debrid"]["env"][key] = value + "/"
        checks = self.checks("cli_debrid", config)
        self.assertEqual(
            {
                str(self.install),
                str(self.state / "config"),
                str(self.state / "database"),
                str(self.logs),
            },
            set(checks),
        )

    def test_controller_stdout_log_is_not_service_configuration_storage(self):
        self.writable_state("zilean")
        original = os.statvfs
        capacity = types.SimpleNamespace(f_bavail=64 * 1024, f_frsize=1024, f_flag=0)

        def small_log(path):
            return capacity if Path(path) == self.logs else original(path)

        with patch("utils.arrangement_preflight.os.statvfs", side_effect=small_log):
            checks = self.checks("zilean", self.config("zilean"))
        self.assertNotIn(str(self.logs), checks)
        self.assertTrue(all(record["ok"] is True for record in checks.values()))

    def test_small_configuration_filesystems_remain_blocked(self):
        original = os.statvfs
        capacity = types.SimpleNamespace(f_bavail=64 * 1024, f_frsize=1024, f_flag=0)

        def small_state(path):
            return capacity if Path(path) == self.state else original(path)

        for key in ("cli_debrid", "zilean"):
            with (
                self.subTest(service=key),
                patch(
                    "utils.arrangement_preflight.os.statvfs", side_effect=small_state
                ),
            ):
                self.writable_state(key)
                checks = self.checks(key, self.config(key))
                self.assertFalse(checks[str(self.state)]["ok"])
                self.assertIn("128 MiB", checks[str(self.state)]["detail"])

    def test_existing_unwritable_state_still_blocks(self):
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                checks = self.checks(key, config)
                self.assertTrue(checks[str(self.install)]["ok"])
                self.assertFalse(checks[str(self.state)]["ok"])
                self.assertTrue(checks[str(self.state)]["critical"])

    def test_missing_state_leaves_in_precreated_native_application_are_planned(self):
        data = self.install / "data"
        data.mkdir(mode=0o755)
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                cfg = config[key]
                cfg["config_file"] = str(data / "config/settings.json")
                cfg["log_file"] = str(data / "logs/service.log")
                if key == "cli_debrid":
                    cfg["env"] = {
                        "USER_CONFIG": str(data / "config"),
                        "USER_LOGS": str(data / "logs"),
                        "USER_DB_CONTENT": str(data / "database"),
                    }
                checks = self.checks(key, config)
                self.assertTrue(all(record["ok"] is True for record in checks.values()))
                self.assertNotIn(str(data), checks)
                self.assertFalse((data / "config").exists())
                self.assertFalse((data / "logs").exists())

    def test_existing_application_must_remain_readable_by_service(self):
        self.install.chmod(0o700)
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                checks = self.checks(key, self.config(key))
                self.assertFalse(checks[str(self.install)]["ok"])
                self.assertIn("read/search", checks[str(self.install)]["detail"])

    def test_missing_application_cannot_hide_an_unsearchable_service_ancestor(self):
        parent = self.root / "private-programs"
        parent.mkdir(mode=0o700)
        missing = parent / "application"
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                config[key]["config_dir"] = str(missing)
                self.writable_state(key)
                checks = self.checks(key, config)
                self.assertFalse(checks[str(missing)]["ok"])
                self.assertIn("read/search", checks[str(missing)]["detail"])
                self.assertFalse(missing.exists())

    def test_missing_application_needs_service_search_not_parent_listing_or_write(self):
        parent = self.root / "searchable-programs"
        parent.mkdir(mode=0o711)
        missing = parent / "application"
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                config[key]["config_dir"] = str(missing)
                self.writable_state(key)
                checks = self.checks(key, config)
                self.assertTrue(checks[str(missing)]["ok"])
                self.assertFalse(checks[str(missing)]["present"])
                self.assertFalse(missing.exists())

    def test_readonly_storage_still_blocks_even_for_controller(self):
        capacity = types.SimpleNamespace(
            f_bavail=100000, f_frsize=4096, f_flag=os.ST_RDONLY
        )
        for key in ("cli_debrid", "zilean"):
            with (
                self.subTest(service=key),
                patch("utils.arrangement_preflight.os.statvfs", return_value=capacity),
            ):
                self.writable_state(key)
                checks = self.checks(key, self.config(key))
                self.assertTrue(
                    all(record["ok"] is False for record in checks.values())
                )

    def test_nonroot_controller_cannot_assign_missing_state_to_different_user(self):
        if os.geteuid() == 0:
            self.skipTest("requires an unprivileged controller")
        for key in ("cli_debrid", "zilean"):
            with self.subTest(service=key):
                config = self.config(key)
                config[key]["config_file"] = str(self.state / "missing/settings.json")
                checks = self.checks(key, config, root_controller=False)
                self.assertTrue(checks[str(self.install)]["ok"])
                self.assertFalse(checks[str(self.state / "missing")]["ok"])
                self.assertIn(
                    "cannot assign", checks[str(self.state / "missing")]["detail"]
                )

    def test_clyde_relative_state_needs_service_access_without_installer_exemption(
        self,
    ):
        config = self.config("cli_debrid")
        config["cli_debrid"]["env"]["USER_CONFIG"] = "relative/config"
        checks = self.checks("cli_debrid", config)
        relative = checks[str(self.install / "relative/config")]
        self.assertFalse(relative["ok"])
        self.assertFalse((self.install / "relative").exists())

    def test_preview_never_changes_ownership_or_modes(self):
        for key in ("cli_debrid", "zilean"):
            with (
                self.subTest(service=key),
                patch("os.chown") as chown,
                patch("os.chmod") as chmod,
            ):
                self.checks(key, self.config(key))
                chown.assert_not_called()
                chmod.assert_not_called()
