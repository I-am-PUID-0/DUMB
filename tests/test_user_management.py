import importlib
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, mock_open, patch


def _install_stubs():
    config_loader = types.ModuleType("utils.config_loader")
    config_loader.CONFIG_MANAGER = types.SimpleNamespace(
        get=lambda key, default=None: {"puid": 1000, "pgid": 1000}.get(key, default)
    )
    sys.modules["utils.config_loader"] = config_loader

    global_logger = types.ModuleType("utils.global_logger")
    global_logger.logger = types.SimpleNamespace(
        debug=lambda *args, **kwargs: None,
        error=lambda *args, **kwargs: None,
        info=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
    )
    sys.modules["utils.global_logger"] = global_logger


_install_stubs()
sys.modules.pop("utils.user_management", None)
user_management = importlib.import_module("utils.user_management")


class UserManagementSecurityTests(unittest.TestCase):
    def test_gpu_membership_adds_only_missing_existing_groups(self):
        render = Mock(gr_gid=109, gr_mem=[])
        video = Mock(gr_gid=44, gr_mem=["DUMB"])
        with (
            patch.object(user_management.os.path, "isdir", return_value=True),
            patch.object(
                user_management.pwd, "getpwnam", return_value=Mock(pw_gid=1000)
            ),
            patch.object(user_management.grp, "getgrnam", side_effect=[render, video]),
            patch.object(user_management.subprocess, "run") as run,
        ):
            user_management.ensure_gpu_group_membership("DUMB")
        run.assert_called_once_with(["usermod", "-aG", "render", "DUMB"], check=True)

    def test_gpu_membership_skips_missing_device_and_missing_groups(self):
        for device in (False, True):
            with (
                patch.object(user_management.os.path, "isdir", return_value=device),
                patch.object(
                    user_management.pwd, "getpwnam", return_value=Mock(pw_gid=1000)
                ),
                patch.object(user_management.grp, "getgrnam", side_effect=KeyError),
                patch.object(user_management.subprocess, "run") as run,
            ):
                user_management.ensure_gpu_group_membership("DUMB")
            run.assert_not_called()

    def test_existing_user_rechecks_config_ownership_on_startup(self):
        values = {
            "dumb": {"log_dir": "/log"},
            "rclone": {
                "instances": {"remote": {"enabled": True, "mount_dir": "/rclone"}}
            },
        }
        with (
            patch.object(
                user_management,
                "config",
                types.SimpleNamespace(
                    get=lambda key, default=None: values.get(key, default)
                ),
            ),
            patch.object(user_management.grp, "getgrgid"),
            patch.object(
                user_management.pwd,
                "getpwnam",
                return_value=types.SimpleNamespace(pw_uid=1000, pw_gid=1000),
            ),
            patch.object(user_management.os.path, "exists", return_value=True),
            patch.object(user_management.os, "makedirs") as ensure_directory,
            patch.object(
                user_management.os,
                "stat",
                return_value=types.SimpleNamespace(st_uid=2000, st_gid=2000),
            ),
            patch.object(user_management.os, "chown"),
            patch.object(
                user_management, "ensure_gpu_group_membership"
            ) as reconcile_groups,
            patch.object(
                user_management, "chown_recursive", return_value=(True, None)
            ) as recursive_chown,
            patch.object(
                user_management, "chown_single", return_value=(True, None)
            ) as mount_directory_chown,
            patch.object(
                user_management,
                "chown_startup_directory",
                return_value=(True, None),
            ) as startup_chown,
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(user_management, "migrate_symlinks") as migrate,
        ):
            user_management.create_system_user()
            user_management.create_system_user()

        self.assertEqual(reconcile_groups.call_count, 2)
        self.assertEqual(
            sum(
                call.args == ("/home/DUMB",) and call.kwargs == {"exist_ok": True}
                for call in ensure_directory.call_args_list
            ),
            2,
        )
        self.assertEqual(
            sum(
                call.args == ("/log", 1000, 1000)
                for call in recursive_chown.call_args_list
            ),
            2,
        )
        self.assertEqual(startup_chown.call_count, 2)
        self.assertEqual(migrate.call_count, 2)
        rclone_calls = [
            call
            for call in mount_directory_chown.call_args_list
            if call.args[0] == "/rclone"
        ]
        self.assertEqual(len(rclone_calls), 2)
        self.assertEqual(
            [call.args for call in rclone_calls],
            [("/rclone", 1000, 1000), ("/rclone", 1000, 1000)],
        )
        self.assertFalse(
            any(call.args[0] == "/rclone" for call in recursive_chown.call_args_list)
        )

    def test_existing_user_with_changed_ids_fails_with_actionable_error(self):
        for puid, pgid in ((1001, 1000), (1000, 1002), (1001, 1002)):
            with self.subTest(puid=puid, pgid=pgid):
                with (
                    patch.object(user_management.grp, "getgrgid") as group_lookup,
                    patch.object(
                        user_management.pwd,
                        "getpwnam",
                        return_value=types.SimpleNamespace(pw_uid=puid, pw_gid=pgid),
                    ),
                    patch.object(user_management, "ensure_gpu_group_membership"),
                    patch.object(user_management.os, "makedirs") as makedirs,
                    patch.object(user_management.os, "chown") as os_chown,
                    patch.object(user_management, "chown_recursive") as recursive_chown,
                    patch.object(
                        user_management, "chown_startup_directory"
                    ) as startup_chown,
                    patch("builtins.open", mock_open()) as open_file,
                    self.assertRaisesRegex(
                        ValueError,
                        rf"DUMB.*{puid}:{pgid}.*PUID/PGID.*1000:1000",
                    ),
                ):
                    user_management.create_system_user()

                group_lookup.assert_not_called()
                makedirs.assert_not_called()
                os_chown.assert_not_called()
                recursive_chown.assert_not_called()
                startup_chown.assert_not_called()
                open_file.assert_not_called()

    def test_config_ownership_failure_aborts_user_startup(self):
        values = {"dumb": {"log_dir": "/log"}, "rclone": {"instances": {}}}
        with (
            patch.object(
                user_management,
                "config",
                types.SimpleNamespace(
                    get=lambda key, default=None: values.get(key, default)
                ),
            ),
            patch.object(user_management.grp, "getgrgid"),
            patch.object(
                user_management.pwd,
                "getpwnam",
                return_value=types.SimpleNamespace(pw_uid=1000, pw_gid=1000),
            ),
            patch.object(user_management.os, "makedirs"),
            patch.object(user_management.os, "chown"),
            patch.object(
                user_management.os,
                "stat",
                return_value=types.SimpleNamespace(st_uid=1000, st_gid=1000),
            ),
            patch.object(user_management, "ensure_gpu_group_membership"),
            patch.object(user_management, "chown_recursive", return_value=(True, None)),
            patch.object(
                user_management,
                "chown_startup_directory",
                return_value=(False, "config ownership denied"),
            ),
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(user_management, "migrate_symlinks") as migrate,
            self.assertRaisesRegex(RuntimeError, "config ownership denied"),
        ):
            user_management.create_system_user()

        migrate.assert_not_called()

    def test_required_managed_directory_ownership_failure_aborts_startup(self):
        values = {"dumb": {"log_dir": "/log"}, "rclone": {"instances": {}}}
        with (
            patch.object(
                user_management,
                "config",
                types.SimpleNamespace(
                    get=lambda key, default=None: values.get(key, default)
                ),
            ),
            patch.object(user_management.grp, "getgrgid"),
            patch.object(
                user_management.pwd,
                "getpwnam",
                return_value=types.SimpleNamespace(pw_uid=1000, pw_gid=1000),
            ),
            patch.object(user_management.os, "makedirs"),
            patch.object(user_management.os, "chown"),
            patch.object(
                user_management.os,
                "stat",
                return_value=types.SimpleNamespace(st_uid=1000, st_gid=1000),
            ),
            patch.object(user_management, "ensure_gpu_group_membership"),
            patch.object(
                user_management,
                "chown_recursive",
                return_value=(False, "log ownership denied"),
            ),
            patch.object(
                user_management,
                "chown_startup_directory",
                return_value=(True, None),
            ) as config_chown,
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(user_management, "migrate_symlinks") as migrate,
            self.assertRaisesRegex(RuntimeError, "log ownership denied"),
        ):
            user_management.create_system_user()

        config_chown.assert_not_called()
        migrate.assert_not_called()

    def test_existing_user_reconciles_gpu_groups_on_startup(self):
        config = {"dumb": {"log_dir": "/log"}, "rclone": {"instances": {}}}
        mounted_paths = {"/zurg", "/log"}
        ownership_events = []

        def record_makedirs(path, **kwargs):
            ownership_events.append(("mkdir", path))

        def record_single_chown(path, user_id, group_id):
            ownership_events.append(("chown", path))
            return True, None

        def record_recursive_chown(path, user_id, group_id, **kwargs):
            ownership_events.append(("recursive", path, kwargs))
            return True, None

        with (
            patch.object(user_management.grp, "getgrgid"),
            patch.object(
                user_management.pwd,
                "getpwnam",
                return_value=Mock(
                    pw_uid=user_management.user_id, pw_gid=user_management.group_id
                ),
            ),
            patch.object(user_management, "config", config),
            patch.object(user_management.os, "makedirs", side_effect=record_makedirs),
            patch.object(user_management, "_mounted_paths", return_value=mounted_paths),
            patch.object(
                user_management, "chown_single", side_effect=record_single_chown
            ),
            patch.object(
                user_management, "chown_recursive", side_effect=record_recursive_chown
            ),
            patch.object(
                user_management, "chown_startup_directory", return_value=(True, None)
            ) as ownership,
            patch.object(user_management, "ensure_gpu_group_membership") as reconcile,
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(user_management, "migrate_symlinks"),
        ):
            user_management.create_system_user()
        reconcile.assert_called_once_with("DUMB")
        ownership.assert_called_once()
        self.assertIn(("chown", "/mnt/debrid"), ownership_events)
        self.assertLess(
            ownership_events.index(("mkdir", "/mnt/debrid")),
            ownership_events.index(("chown", "/mnt/debrid")),
        )
        self.assertNotIn(("chown", "/zurg"), ownership_events)
        log_recursive_event = next(
            event for event in ownership_events if event[:2] == ("recursive", "/log")
        )
        self.assertLess(
            ownership_events.index(("chown", "/log")),
            ownership_events.index(log_recursive_event),
        )
        self.assertEqual(
            log_recursive_event[2], {"allow_mounted_root_descendants": True}
        )

    def test_chown_recursive_can_repair_descendants_of_mounted_log_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "mounted-logs"
            nested = root / "nested"
            nested.mkdir(parents=True)
            record = nested / "service.log"
            record.write_text("log", encoding="utf-8")

            with (
                patch.object(
                    user_management, "_mounted_paths", return_value={str(root)}
                ),
                patch.object(user_management, "get_dynamic_workers", return_value=1),
                patch.object(
                    user_management, "chown_single", return_value=(True, None)
                ) as change_owner,
            ):
                uid = getattr(os, "geteuid", lambda: 1000)()
                gid = getattr(os, "getegid", lambda: 1000)()
                success, error = user_management.chown_recursive(
                    str(root),
                    uid,
                    gid,
                    allow_mounted_root_descendants=True,
                )

        self.assertTrue(success, error)
        self.assertEqual(
            {call.args[0] for call in change_owner.call_args_list},
            {str(root), str(nested), str(record)},
        )

    def _symlink_migration_calls(
        self,
        *,
        legacy_identity,
        config_dir,
        runtime_generation="1",
        recovery_pending=False,
    ):
        config = types.SimpleNamespace(
            get=lambda key, default=None: {
                "data_root": "/data",
                "infinidysk": {
                    "config_dir": config_dir,
                    "runtime_generation": runtime_generation,
                },
            }.get(key, default),
            uses_legacy_infinidysk_identity=lambda: legacy_identity,
        )
        migrate = Mock()
        with (
            patch.object(user_management, "config", config),
            patch.object(user_management, "is_mount", return_value=True),
            patch.object(user_management, "cleanup_broken_symlinks"),
            patch.object(
                user_management,
                "_major_migration_recovery_pending",
                return_value=recovery_pending,
            ),
            patch.object(user_management, "migrate_and_symlink", migrate),
            patch.object(user_management.os.path, "lexists", return_value=False),
            patch.object(user_management.os.path, "exists", return_value=False),
        ):
            user_management.migrate_symlinks()
        return [call.args for call in migrate.call_args_list]

    def test_fresh_install_creates_only_canonical_infinidysk_root(self):
        calls = self._symlink_migration_calls(
            legacy_identity=False, config_dir="/infinidysk"
        )

        self.assertIn(("/infinidysk", "/data/infinidysk"), calls)
        self.assertNotIn(("/nzbdav", "/data/nzbdav"), calls)
        self.assertNotIn(("/cli_debrid/data", "/data/cli_debrid"), calls)

    def test_native_generation_reboot_does_not_recreate_legacy_source(self):
        calls = self._symlink_migration_calls(
            legacy_identity=False, config_dir="/infinidysk", runtime_generation="2"
        )
        self.assertNotIn(("/infinidysk", "/data/infinidysk"), calls)
        self.assertNotIn(("/nzbdav", "/data/nzbdav"), calls)
        self.assertIn(("/plex", "/data/plex"), calls)

    def test_interrupted_major_recovery_preserves_both_legacy_namespaces(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                calls = self._symlink_migration_calls(
                    legacy_identity=legacy,
                    config_dir="/nzbdav" if legacy else "/infinidysk",
                    recovery_pending=True,
                )
                self.assertNotIn(("/infinidysk", "/data/infinidysk"), calls)
                self.assertNotIn(("/nzbdav", "/data/nzbdav"), calls)
                self.assertIn(("/plex", "/data/plex"), calls)

    def test_cli_guard_precedes_broken_link_cleanup_and_other_migrations(self):
        with (
            patch.object(user_management, "is_mount", return_value=True),
            patch.object(
                user_management,
                "_prepare_managed_cli_runtime",
                side_effect=RuntimeError("refused CLI redirect"),
            ),
            patch.object(user_management, "cleanup_broken_symlinks") as cleanup,
            patch.object(user_management, "migrate_and_symlink") as migrate,
        ):
            with self.assertRaisesRegex(RuntimeError, "refused CLI redirect"):
                user_management.migrate_symlinks()
        cleanup.assert_not_called()
        migrate.assert_not_called()

    def test_cli_early_guard_skips_fresh_roots_and_disabled_cli_with_custom_battery(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            for cli, battery in (
                ({"enabled": True, "config_dir": str(Path(tmp, "not-installed"))}, {}),
                (
                    {"enabled": False, "config_dir": tmp},
                    {
                        "enabled": True,
                        "config_dir": tmp,
                        "command": ["python", "operator_battery.py"],
                    },
                ),
                ({"enabled": True, "config_dir": tmp}, "invalid"),
            ):
                values = {"cli_debrid": cli, "cli_battery": battery}
                with (
                    patch.object(
                        user_management,
                        "config",
                        types.SimpleNamespace(
                            get=lambda key, default=None: values.get(key, default)
                        ),
                    ),
                    patch.object(
                        user_management, "prepare_cli_debrid_runtime"
                    ) as prepare,
                ):
                    user_management._prepare_managed_cli_runtime()
                prepare.assert_not_called()

    def test_new_user_uses_guarded_cli_preparation_instead_of_broad_cli_chown(self):
        values = {"dumb": {"log_dir": "/log"}, "rclone": {"instances": {}}}
        with (
            patch.object(
                user_management,
                "config",
                types.SimpleNamespace(
                    get=lambda key, default=None: values.get(key, default)
                ),
            ),
            patch.object(user_management.grp, "getgrgid"),
            patch.object(user_management.pwd, "getpwnam", side_effect=KeyError),
            patch.object(user_management.os.path, "exists", return_value=True),
            patch.object(user_management.os, "makedirs"),
            patch.object(user_management.os, "chown"),
            patch.object(
                user_management.os,
                "stat",
                return_value=types.SimpleNamespace(st_uid=1000, st_gid=1000),
            ),
            patch("builtins.open", mock_open()),
            patch.object(user_management, "ensure_gpu_group_membership"),
            patch.object(
                user_management,
                "_generate_user_password",
                return_value="example-test-password",
            ),
            patch.object(
                user_management, "_hash_user_password", return_value="example-test-hash"
            ),
            patch.object(user_management, "_set_user_password"),
            patch.object(
                user_management, "chown_recursive", return_value=(True, None)
            ) as broad_chown,
            patch.object(
                user_management, "chown_startup_directory", return_value=(True, None)
            ),
            patch.object(
                user_management, "_prepare_managed_cli_runtime"
            ) as cli_prepare,
            patch.object(user_management, "migrate_symlinks"),
        ):
            user_management.create_system_user()
        cli_prepare.assert_called_once()
        self.assertFalse(
            any(
                str(call.args[0]).startswith("/cli_debrid")
                for call in broad_chown.call_args_list
            )
        )

    def test_legacy_install_does_not_create_an_unused_canonical_root(self):
        calls = self._symlink_migration_calls(
            legacy_identity=True, config_dir="/nzbdav"
        )

        self.assertIn(("/nzbdav", "/data/nzbdav"), calls)
        self.assertNotIn(("/infinidysk", "/data/infinidysk"), calls)

    def test_dynamic_workers_use_all_available_cpus_on_local_filesystem(self):
        with (
            patch.object(user_management, "_available_cpu_count", return_value=128),
            patch.object(user_management, "_filesystem_type", return_value="ext4"),
        ):
            self.assertEqual(user_management.get_dynamic_workers("/config"), 128)

    def test_dynamic_workers_cap_network_filesystems(self):
        for filesystem_type in ("nfs4", "cifs", "fuse.rclone"):
            with self.subTest(filesystem_type=filesystem_type):
                with (
                    patch.object(
                        user_management, "_available_cpu_count", return_value=128
                    ),
                    patch.object(
                        user_management,
                        "_filesystem_type",
                        return_value=filesystem_type,
                    ),
                ):
                    self.assertEqual(
                        user_management.get_dynamic_workers("/mnt/media"), 16
                    )

    def test_controller_path_via_directory_alias_is_not_service_owned(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            root = base / "config"
            root.mkdir()
            (root / "users.json").touch(mode=0o600)
            link = base / "alias"
            link.symlink_to(root)
            with (
                patch.object(user_management.controller_storage, "CONFIG_ROOT", root),
                patch.object(os, "chown") as transfer,
            ):
                for path in (link / "users.json", root):
                    ok, _ = user_management.chown_single(path, os.geteuid() + 1, 12345)
                    self.assertFalse(ok)
                transfer.assert_not_called()

    def test_chown_single_changes_symlink_ownership_without_following_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "target")
            target.touch()
            link = Path(tmp, "link")
            link.symlink_to(target)
            original = link.lstat()
            before = target.stat()
            uid, gid = original.st_uid + 1, original.st_gid + 1

            def verify(anchor, user, group):
                self.assertEqual((user, group), (uid, gid))
                self.assertTrue(os.path.samestat(os.stat(anchor), original))
                self.assertTrue(stat.S_ISLNK(os.stat(anchor).st_mode))

            if os.geteuid() == 0:
                self.assertTrue(user_management.chown_single(link, uid, gid)[0])
                self.assertEqual((link.lstat().st_uid, link.lstat().st_gid), (uid, gid))
            else:
                with (
                    patch.object(
                        user_management.os, "chown", side_effect=verify
                    ) as transfer,
                    self.assertRaisesRegex(RuntimeError, "filesystem kept ownership"),
                ):
                    user_management.chown_single(link, uid, gid)
                transfer.assert_called_once()
            self.assertEqual(before, target.stat())

    def test_chown_single_verifies_requested_ownership_was_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "file")
            path.touch()
            with (
                patch.object(user_management.os, "chown"),
                self.assertRaisesRegex(RuntimeError, "filesystem kept ownership"),
            ):
                user_management.chown_single(path, os.geteuid() + 1, os.getegid() + 1)

    def test_chown_rejects_changed_entry_before_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "original")
            path.touch()
            replacement = Path(tmp, "other")
            replacement.touch()
            real_open = os.open

            def swap(name, flags, **kwargs):
                replacement.replace(path)
                return real_open(name, flags, **kwargs)

            with (
                patch.object(os, "open", side_effect=swap),
                patch.object(os, "chown") as transfer,
            ):
                self.assertFalse(
                    user_management.chown_single(
                        path, os.geteuid() + 1, os.getegid() + 1
                    )[0]
                )
                transfer.assert_not_called()

    def test_chown_recursive_does_not_walk_a_symlink_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "target")
            target.mkdir()
            link = Path(temp_dir, "link")
            link.symlink_to(target, target_is_directory=True)

            with (
                patch.object(
                    user_management, "chown_single", return_value=(True, None)
                ) as single,
                patch.object(user_management.os, "walk") as walk,
            ):
                result = user_management.chown_recursive(str(link), 1000, 1001)

        self.assertEqual(result, (True, None))
        single.assert_called_once_with(str(link), 1000, 1001)
        walk.assert_not_called()

    def test_chown_recursive_bounds_pending_work_for_a_flat_directory(self):
        outstanding = 0
        maximum_outstanding = 0

        class Future:
            def __init__(self):
                self.finished = False

            def result(self):
                nonlocal outstanding
                if not self.finished:
                    outstanding -= 1
                    self.finished = True
                return True, None

        class Executor:
            def __init__(self, max_workers):
                self.max_workers = max_workers

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def submit(self, *_args):
                nonlocal outstanding, maximum_outstanding
                outstanding += 1
                maximum_outstanding = max(maximum_outstanding, outstanding)
                return Future()

        with tempfile.TemporaryDirectory() as temp_dir:
            for index in range(24):
                Path(temp_dir, f"entry-{index:02d}.txt").touch()
            with (
                patch.object(user_management, "get_dynamic_workers", return_value=2),
                patch.object(
                    user_management,
                    "ThreadPoolExecutor",
                    side_effect=lambda max_workers: Executor(max_workers),
                ),
            ):
                success, error = user_management.chown_recursive(temp_dir, 1000, 1001)

        self.assertTrue(success, error)
        self.assertLessEqual(maximum_outstanding, 8)

    def test_chown_recursive_reports_worker_permission_failures(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            Path(temp_dir, "managed.txt").write_text("managed", encoding="utf-8")
            user_id = os.geteuid() + 1000
            group_id = os.getegid() + 1000

            with (
                patch.object(user_management, "get_dynamic_workers", return_value=1),
                patch.object(
                    user_management.os,
                    "chown",
                    side_effect=PermissionError("read-only filesystem"),
                ),
            ):
                success, error = user_management.chown_recursive(
                    temp_dir, user_id, group_id
                )

        self.assertFalse(success)
        self.assertIn("managed.txt", error)
        self.assertIn("read-only filesystem", error)

    def test_chown_recursive_reports_directory_walk_errors(self):
        walk_error = PermissionError("cannot scan managed directory")

        def fail_walk(_directory, followlinks=False, onerror=None):
            onerror(walk_error)
            return iter(())

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(user_management, "get_dynamic_workers", return_value=1),
                patch.object(user_management.os, "walk", side_effect=fail_walk),
                patch.object(
                    user_management, "chown_single", return_value=(True, None)
                ),
            ):
                success, error = user_management.chown_recursive(temp_dir, 1000, 1001)

        self.assertFalse(success)
        self.assertIn("cannot scan managed directory", error)

    def test_validate_managed_user_ids_accepts_positive_ids(self):
        user_management.validate_managed_user_ids(1000, 1000)

    def test_validate_managed_user_ids_rejects_non_positive_ids(self):
        invalid_values = (
            (0, 1000, "PUID=0"),
            (1000, 0, "PGID=0"),
            (-1, 1000, "PUID=-1"),
            (1000, -1, "PGID=-1"),
        )

        for puid, pgid, expected in invalid_values:
            with self.subTest(puid=puid, pgid=pgid):
                with self.assertRaisesRegex(ValueError, expected):
                    user_management.validate_managed_user_ids(puid, pgid)

    def test_create_system_user_rejects_root_ids_before_account_lookup(self):
        with (
            patch.object(user_management, "user_id", 0),
            patch.object(user_management.grp, "getgrgid") as group_lookup,
            self.assertRaisesRegex(ValueError, "PUID=0"),
        ):
            user_management.create_system_user()

        group_lookup.assert_not_called()

    def test_hash_user_password_uses_stdin_without_shell(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append((args, kwargs))
            return types.SimpleNamespace(stdout="$6$hashed\n")

        original_run = user_management.subprocess.run
        user_management.subprocess.run = fake_run
        try:
            hashed = user_management._hash_user_password("raw-password")
        finally:
            user_management.subprocess.run = original_run

        self.assertEqual(hashed, "$6$hashed")
        self.assertEqual(calls[0][0][0], ["openssl", "passwd", "-6", "-stdin"])
        self.assertEqual(calls[0][1]["input"], "raw-password")
        self.assertTrue(calls[0][1]["capture_output"])
        self.assertTrue(calls[0][1]["text"])
        self.assertTrue(calls[0][1]["check"])
        self.assertNotIn("shell", calls[0][1])

    def test_set_user_password_uses_argument_list_without_shell(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append((args, kwargs))
            return types.SimpleNamespace(returncode=0)

        original_run = user_management.subprocess.run
        user_management.subprocess.run = fake_run
        try:
            user_management._set_user_password("dumb", "$6$hashed")
        finally:
            user_management.subprocess.run = original_run

        self.assertEqual(calls[0][0][0], ["usermod", "-p", "$6$hashed", "dumb"])
        self.assertTrue(calls[0][1]["check"])
        self.assertNotIn("shell", calls[0][1])

    def test_generate_user_password_returns_nonempty_random_string(self):
        first = user_management._generate_user_password()
        second = user_management._generate_user_password()

        self.assertIsInstance(first, str)
        self.assertGreaterEqual(len(first), 16)
        self.assertNotEqual(first, second)

    def test_startup_ownership_rechecks_healthy_top_level_tree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            healthy = os.path.join(temp_dir, "healthy")
            os.makedirs(healthy)
            with open(os.path.join(healthy, "nested"), "w", encoding="utf-8") as handle:
                handle.write("data")
            stat_info = os.stat(temp_dir)

            with (
                patch.object(
                    user_management,
                    "_controller_state_mount_id",
                    return_value=42,
                ),
                patch.object(
                    user_management,
                    "_reconcile_managed_config_tree",
                    return_value=(True, None),
                ) as recursive,
            ):
                success, error = user_management.chown_startup_directory(
                    temp_dir, stat_info.st_uid, stat_info.st_gid
                )

            self.assertTrue(success, error)
            recursive.assert_called_once_with(
                healthy, stat_info.st_uid, stat_info.st_gid, 42
            )

    def test_renamed_security_store_is_not_adopted_at_any_depth(self):
        from threading import Event
        from utils import security_storage_marker as marker

        for destination in ("renamed", "service/nested/renamed"):
            with (
                self.subTest(destination=destination),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp)
                private = root / ".dumb-security"
                private.mkdir(mode=0o700)
                (private / marker.SECURITY_MARKER).touch(mode=0o600)
                (private / "history.sqlite3").write_bytes(b"retained")
                target = root / destination
                target.parent.mkdir(parents=True, exist_ok=True)
                private.rename(target)
                (root / "ordinary").touch()
                with (
                    patch.object(marker, "_relocated", Event()),
                    patch.object(user_management, "_chown_config_entry_at") as repair,
                    patch.object(user_management.os, "fchown") as change,
                ):
                    ok, error = user_management.chown_startup_directory(
                        str(root),
                        os.geteuid(),
                        os.getegid(),
                        controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
                    )
                    self.assertTrue(ok, error)
                    self.assertTrue(marker.relocated())
                    repair.assert_not_called()
                    change.assert_not_called()
                    self.assertEqual(
                        (target / "history.sqlite3").read_bytes(), b"retained"
                    )

    def test_security_marker_precedes_controller_dispatch_but_not_canonical_name(self):
        from threading import Event
        from utils import security_storage_marker as marker

        for destination in sorted(user_management.CONTROLLER_OWNED_CONFIG_ENTRIES):
            with (
                self.subTest(destination=destination),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(marker, "_relocated", Event()),
            ):
                root = Path(tmp)
                private = root / ".dumb-security"
                private.mkdir(mode=0o700)
                (private / marker.SECURITY_MARKER).touch(mode=0o600)
                database = private / "history.sqlite3"
                database.write_bytes(b"retained")
                database.chmod(0o600)
                before = database.stat()
                target = private.rename(root / destination)
                with (
                    patch.object(
                        user_management, "_repair_private_controller_tree"
                    ) as legacy,
                    patch.object(
                        user_management, "validate_runtime_installations"
                    ) as strict,
                    patch.object(
                        user_management, "_repair_controller_owned_tree"
                    ) as generic,
                    patch.object(
                        user_management, "repair_infinidysk_v2_state"
                    ) as migration,
                    patch.object(user_management.os, "chown") as chown,
                    patch.object(user_management.os, "fchown") as fchown,
                ):
                    ok, error = user_management.chown_startup_directory(
                        str(root),
                        os.geteuid(),
                        os.getegid(),
                        controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
                    )
                    self.assertTrue(ok, error)
                    for special in (legacy, strict, generic, migration, chown, fchown):
                        special.assert_not_called()
                self.assertEqual(marker.relocated(), destination != ".dumb-security")
                retained = target / database.name
                self.assertEqual(retained.stat(), before)
                self.assertEqual(retained.read_bytes(), b"retained")

    def test_nested_security_store_is_pruned_during_controller_repair(self):
        from threading import Event
        from utils import security_storage_marker as marker

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(marker, "_relocated", Event()),
        ):
            protected = Path(tmp) / "notice-preferences"
            protected.mkdir(mode=0o700)
            nested = protected / "relocated"
            nested.mkdir(mode=0o700)
            (nested / marker.SECURITY_MARKER).touch(mode=0o600)
            # The ordinary controller parser rejects oversized state files.
            # A marked store must not be read by that parser at any depth.
            with (nested / "history.sqlite3").open("wb") as record:
                record.truncate(9 * 1024 * 1024)
            ok, error = user_management.chown_startup_directory(
                tmp,
                os.geteuid(),
                os.getegid(),
                controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
            )
            self.assertTrue(ok, error)
            self.assertTrue(marker.relocated())
            self.assertEqual(
                (nested / "history.sqlite3").stat().st_size, 9 * 1024 * 1024
            )

    def test_recursive_ownership_skips_relocated_security_records(self):
        from threading import Event
        from utils import security_storage_marker as marker

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(marker, "_relocated", Event()),
        ):
            private = Path(tmp) / "renamed"
            private.mkdir(mode=0o700)
            (private / marker.SECURITY_MARKER).touch(mode=0o600)
            (private / "history.sqlite3").touch(mode=0o600)
            with patch.object(user_management.os, "chown") as change:
                ok, error = user_management.chown_recursive(
                    str(tmp), os.geteuid(), os.getegid()
                )
                self.assertTrue(ok, error)
                self.assertTrue(marker.relocated())
                self.assertEqual(
                    user_management.chown_single(
                        private, os.geteuid() + 1, os.getegid()
                    ),
                    (True, None),
                )
                change.assert_not_called()

    def test_marker_never_follows_a_symbolic_link_or_accepts_shared_state(self):
        from utils.security_storage_marker import SECURITY_MARKER, has_security_marker

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            marker = directory / SECURITY_MARKER
            other = directory / "ordinary"
            other.touch(mode=0o600)
            fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
            try:
                marker.symlink_to(other)
                self.assertFalse(has_security_marker(fd))
                marker.unlink()
                os.link(other, marker)
                self.assertFalse(has_security_marker(fd))
                other.unlink()
                self.assertTrue(has_security_marker(fd))
                marker.chmod(0o644)
                self.assertFalse(has_security_marker(fd))
                marker.chmod(0o600)
                directory.chmod(0o755)
                self.assertFalse(has_security_marker(fd))
            finally:
                os.close(fd)

    def test_startup_leaves_install_cache_to_controller_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = Path(temp_dir, ".cache")
            store = cache / "dumb" / "dependencies" / "pnpm"
            store.mkdir(parents=True)
            shared = store / "exec"
            shared.write_bytes(b"runtime")
            os.link(shared, store / "alias")
            sibling = cache / "other"
            sibling.mkdir()
            (sibling / "state").touch()
            with patch.object(user_management, "_chown_config_entry_at") as check:
                success, error = user_management.chown_startup_directory(
                    temp_dir, os.geteuid(), os.getegid()
                )
            self.assertTrue(success, error)
            self.assertEqual([call.args[1] for call in check.call_args_list], ["state"])

    def test_startup_ownership_does_not_traverse_nested_mounts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_root = Path(temp_dir) / "config"
            managed = config_root / "service"
            nested_mount = managed / "external"
            nested_mount.mkdir(parents=True)
            (nested_mount / "state.json").write_text("{}", encoding="utf-8")
            uid, gid = os.geteuid(), os.getegid()

            with patch.object(
                user_management,
                "_controller_state_mount_id",
                side_effect=(10, 10, 10, 11),
            ) as mount_id:
                success, error = user_management.chown_startup_directory(
                    str(config_root), uid, gid
                )

            self.assertTrue(success, error)
            self.assertEqual(mount_id.call_count, 4)

    def test_config_ownership_entry_limit_warns_and_returns_success(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "config"
            root.mkdir()
            for name in ("one", "two", "three"):
                (root / f"{name}.json").write_text("{}", encoding="utf-8")
            uid, gid = os.geteuid(), os.getegid()

            with (
                patch.object(user_management, "MANAGED_CONFIG_MAX_ENTRIES", 2),
                patch.object(
                    user_management, "_controller_state_mount_id", return_value=42
                ),
                patch.object(user_management.logger, "warning") as warning,
            ):
                success, error = user_management._reconcile_managed_config_tree(
                    str(root), uid, gid, 42
                )

        self.assertTrue(success, error)
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[2], 2)

    def test_config_ownership_depth_limit_skips_branch_and_checks_sibling(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "config"
            deep = root / "one" / "two" / "three"
            deep.mkdir(parents=True)
            deep_file = deep / "nested.json"
            deep_file.write_text("{}", encoding="utf-8")
            sibling = root / "sibling.json"
            sibling.write_text("{}", encoding="utf-8")
            uid, gid = os.geteuid(), os.getegid()
            changed = []

            with (
                patch.object(user_management, "MANAGED_CONFIG_MAX_DEPTH", 2),
                patch.object(
                    user_management, "_controller_state_mount_id", return_value=42
                ),
                patch.object(
                    user_management,
                    "_chown_config_entry_at",
                    side_effect=lambda _fd, name, *_args: changed.append(name),
                ),
                patch.object(user_management.logger, "warning") as warning,
            ):
                success, error = user_management._reconcile_managed_config_tree(
                    str(root), uid, gid, 42
                )

        self.assertTrue(success, error)
        self.assertIn(sibling.name, changed)
        self.assertNotIn(deep_file.name, changed)
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[2:], (1, 2))

    @unittest.skipUnless(
        os.geteuid() == 0,
        "Requires root to create a nested owner mismatch",
    )
    def test_startup_ownership_repairs_nested_mismatch_in_healthy_tree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "config"
            root.mkdir()
            healthy = root / "healthy"
            healthy.mkdir()
            nested = healthy / "nested"
            nested.mkdir()
            record = nested / "settings.json"
            record.write_text("{}")
            target_uid = os.geteuid() + 1
            target_gid = os.getegid() + 1
            os.chown(healthy, target_uid, target_gid)
            os.chown(nested, target_uid, target_gid)
            os.chown(record, os.geteuid(), os.getegid())

            success, error = user_management.chown_startup_directory(
                str(root), target_uid, target_gid
            )

            self.assertTrue(success, error)
            self.assertEqual(
                (record.stat().st_uid, record.stat().st_gid), (target_uid, target_gid)
            )

    def test_startup_ownership_reports_root_chown_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(
                user_management,
                "chown_single",
                return_value=(False, "root ownership denied"),
            ):
                success, error = user_management.chown_startup_directory(
                    temp_dir, 1000, 1001
                )

        self.assertFalse(success)
        self.assertEqual(error, "root ownership denied")

    def test_startup_ownership_reports_top_level_file_chown_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            Path(temp_dir, "service-state.json").write_text("{}", encoding="utf-8")

            with patch.object(
                user_management,
                "chown_single",
                side_effect=[(True, None), (False, "file ownership denied")],
            ):
                success, error = user_management.chown_startup_directory(
                    temp_dir, os.geteuid() + 1000, os.getegid() + 1000
                )

        self.assertFalse(success)
        self.assertEqual(error, "file ownership denied")

    def test_startup_ownership_repairs_controller_owned_entry_separately(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            protected = os.path.join(temp_dir, "arr-postgres-migration")
            os.makedirs(protected)
            stat_info = os.stat(temp_dir)

            with (
                patch.object(
                    user_management,
                    "_repair_controller_owned_tree",
                    return_value=(True, None),
                ) as controller_repair,
                patch.object(user_management, "chown_recursive") as managed_repair,
            ):
                success, error = user_management.chown_startup_directory(
                    temp_dir,
                    stat_info.st_uid,
                    stat_info.st_gid,
                    controller_owned_entries={"arr-postgres-migration"},
                    controller_uid=stat_info.st_uid,
                    controller_gid=stat_info.st_gid,
                )

            self.assertTrue(success, error)
            controller_repair.assert_called_once_with(
                protected, stat_info.st_uid, stat_info.st_gid
            )
            managed_repair.assert_not_called()

    def test_startup_migrations_delegate_without_recursively_adopting_backups(self):
        for outcome in ((True, None), (False, "Unsafe migration metadata.")):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root:
                backups = Path(root) / "migrations" / "infinidysk-v2" / "backups"
                backups.mkdir(parents=True)
                database = backups / "retained.sqlite"
                database.write_bytes(b"retained service database")
                before = database.stat(), database.read_bytes()
                info = os.stat(root)
                with (
                    patch.object(
                        user_management,
                        "repair_infinidysk_v2_state",
                        return_value=outcome,
                    ) as migration_repair,
                    patch.object(user_management, "chown_recursive") as recursive,
                    patch.object(
                        user_management, "_repair_controller_owned_tree"
                    ) as generic,
                ):
                    actual = user_management.chown_startup_directory(
                        root,
                        info.st_uid,
                        info.st_gid,
                        controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
                        controller_uid=info.st_uid,
                        controller_gid=info.st_gid,
                    )
                self.assertEqual(actual, outcome)
                migration_repair.assert_called_once_with(
                    root, info.st_uid, info.st_gid, info.st_uid, info.st_gid
                )
                recursive.assert_not_called()
                generic.assert_not_called()
                self.assertEqual(before, (database.stat(), database.read_bytes()))

    def test_controller_owned_tree_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            protected = os.path.join(temp_dir, "arr-postgres-migration")
            os.makedirs(protected)
            os.symlink(temp_dir, os.path.join(protected, "unsafe"))
            stat_info = os.stat(temp_dir)

            success, error = user_management._repair_controller_owned_tree(
                protected, stat_info.st_uid, stat_info.st_gid
            )

            self.assertFalse(success)
            self.assertIn("unsafe link or mount", error)

    def test_controller_startup_hardens_terminal_legacy_migration_history(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            protected = Path(temp_dir) / "arr-postgres-migration"
            protected.mkdir(mode=0o700)
            jobs = protected / "jobs"
            jobs.mkdir(mode=0o700)
            record = jobs / ("a" * 32 + ".json")
            raw = '{"job_id":"' + "a" * 32 + '", "status":"completed"}'
            record.write_text(raw, encoding="utf-8")
            record.chmod(0o644)
            info = protected.stat()

            success, error = user_management._repair_controller_owned_tree(
                str(protected), info.st_uid, info.st_gid
            )

            self.assertTrue(success, error)
            self.assertEqual(0o600, record.stat().st_mode & 0o777)
            self.assertEqual(raw, record.read_text(encoding="utf-8"))

    def test_startup_never_adopts_foreign_migration_history_on_later_boot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            protected = Path(temp_dir) / "arr-postgres-migration"
            protected.mkdir(mode=0o700)
            jobs = protected / "jobs"
            jobs.mkdir(mode=0o700)
            record = jobs / ("a" * 32 + ".json")
            record.write_text(
                '{"job_id":"' + "a" * 32 + '", "status":"completed"}',
                encoding="utf-8",
            )
            record.chmod(0o644)
            original_uid = protected.stat().st_uid
            with patch.object(user_management.os, "chown") as adopt:
                for _ in range(2):
                    success, _ = user_management._repair_controller_owned_tree(
                        str(protected), original_uid + 1, os.getegid()
                    )
                    self.assertFalse(success)
            adopt.assert_not_called()
            self.assertEqual(original_uid, record.stat().st_uid)
            self.assertEqual(0o644, record.stat().st_mode & 0o777)

    def test_setup_legacy_intermediate_repair_preserves_records_across_boots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".dumb-setup"
            root.mkdir(mode=0o700)
            records = {}
            for name in ("connections", "transitions"):
                parent = root / name
                parent.mkdir()
                parent.chmod(0o777)
                leaf = parent / "cleanuparr"
                leaf.mkdir(mode=0o700)
                if name == "transitions":
                    leaf = leaf / "targets"
                    leaf.mkdir(mode=0o700)
                record = leaf / ("a" * 64 + ".json")
                record.write_bytes(b'{"retained":true}')
                record.chmod(0o600)
                records[record] = record.stat().st_ino
            for _ in range(2):
                ok, error = user_management._repair_private_controller_tree(
                    root, os.geteuid(), os.getegid(), 1000, 1000
                )
                self.assertTrue(ok, error)
                for parent in root.iterdir():
                    self.assertEqual(parent.stat().st_mode & 0o7777, 0o700)
                for record, inode in records.items():
                    self.assertEqual(record.stat().st_ino, inode)
                    self.assertEqual(record.read_bytes(), b'{"retained":true}')
                    self.assertEqual(record.stat().st_mode & 0o777, 0o600)

    def test_unsafe_setup_is_preserved_and_unavailable_without_blocking_service_chown(
        self,
    ):
        from utils.private_files import atomic_write_private_text, read_private_text
        from utils.setup_storage import setup_directory

        for unsafe in ("root", "unknown", "nested", "payload", "link"):
            with self.subTest(unsafe=unsafe), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / ".dumb-setup"
                root.mkdir(mode=0o700)
                parent = root / "connections"
                parent.mkdir()
                parent.chmod(0o777)
                record = root / "retained.json"
                record.write_text("{}")
                record.chmod(0o600)
                if unsafe == "root":
                    root.chmod(0o755)
                elif unsafe == "payload":
                    record.chmod(0o644)
                elif unsafe == "link":
                    (parent / "link").symlink_to(record)
                else:
                    bad = (
                        parent / "cleanuparr"
                        if unsafe == "nested"
                        else root / "unknown"
                    )
                    bad.mkdir()
                    bad.chmod(0o777)
                with patch.object(user_management, "chown_recursive") as recursive:
                    ok, error = user_management.chown_startup_directory(
                        temp,
                        os.geteuid(),
                        os.getegid(),
                        controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
                    )
                self.assertTrue(ok, error)
                recursive.assert_not_called()
                self.assertEqual(parent.stat().st_mode & 0o777, 0o777)
                with self.assertRaises(PermissionError):
                    setup_directory(root / "workflows", create=True)
                with self.assertRaises(PermissionError):
                    read_private_text(record)
                with self.assertRaises(PermissionError):
                    atomic_write_private_text(record, "replaced")
                self.assertEqual(record.read_text(), "{}")

    def test_setup_creates_every_private_parent_without_following_links(self):
        from utils.private_files import atomic_write_private_text
        from utils.setup_storage import setup_directory

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".dumb-setup"
            setup_directory(root / "connections")
            self.assertFalse(root.exists())
            mask = os.umask(0)
            try:
                setup_directory(root / "transitions" / "cleanuparr", create=True)
                atomic_write_private_text(
                    root / "connections" / "neutarr" / "record.json", "{}"
                )
            finally:
                os.umask(mask)
            for directory in [root, *root.rglob("*")]:
                if directory.is_dir():
                    self.assertEqual(directory.stat().st_mode & 0o7777, 0o700)
            (root / "workflows").symlink_to(temp)
            with self.assertRaises(OSError):
                setup_directory(root / "workflows" / "outside", create=True)
            self.assertFalse((Path(temp) / "outside").exists())

    def test_backup_registry_repairs_only_protected_directories_after_preflight(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "backup-storage"
            root.mkdir(mode=0o700)
            records = []
            for name in ("profiles", "pending", "artifacts"):
                child = root / name
                child.mkdir()
                child.chmod(0o777)
                receipt = child / "nas.json"
                receipt.write_bytes(b"retained")
                receipt.chmod(0o600)
                records.append(receipt)
            record = records[0]
            profiles = record.parent
            uid, gid = os.geteuid(), os.getegid()

            def repair():
                return user_management._repair_private_controller_tree(
                    str(root), uid, gid, uid, gid
                )

            record.chmod(0o666)
            self.assertFalse(repair()[0])
            self.assertEqual(stat.S_IMODE(profiles.stat().st_mode), 0o777)
            record.chmod(0o600)
            root.chmod(0o777)
            self.assertFalse(repair()[0])
            root.chmod(0o700)
            ok, error = repair()
            self.assertTrue(ok, error)
            for receipt in records:
                self.assertEqual(stat.S_IMODE(receipt.parent.stat().st_mode), 0o700)
                self.assertEqual(receipt.read_bytes(), b"retained")

    def test_private_controller_state_names_are_preserved(self):
        self.assertTrue(
            {".dumb-setup", "installation-backups", "backup-storage"}
            <= user_management.CONTROLLER_OWNED_CONFIG_ENTRIES
        )

    def test_private_controller_sgid_inheritance_is_normalized_after_safe_preflight(
        self,
    ):
        for name in (".dumb-setup", "installation-backups", "backup-storage"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                parent = Path(temporary) / "config"
                parent.mkdir(mode=0o700)
                parent.chmod(0o2700)
                root = parent / name
                root.mkdir(mode=0o700)
                nested = root / "jobs"
                nested.mkdir(mode=0o700)
                record = nested / "retained.json"
                payload = b'{"retained":"private-state"}'
                record.write_bytes(payload)
                record.chmod(0o600)
                self.assertEqual(root.stat().st_mode & 0o7777, 0o2700)
                self.assertEqual(nested.stat().st_mode & 0o7777, 0o2700)
                with patch.object(user_management.os, "fchown") as ownership:
                    ok, message = user_management._repair_private_controller_tree(
                        str(root),
                        os.geteuid(),
                        os.getegid(),
                        os.geteuid(),
                        os.getegid(),
                    )
                self.assertTrue(ok, message)
                ownership.assert_not_called()
                self.assertEqual(root.stat().st_mode & 0o7777, 0o700)
                self.assertEqual(nested.stat().st_mode & 0o7777, 0o700)
                self.assertEqual(record.stat().st_mode & 0o7777, 0o600)
                self.assertEqual(record.read_bytes(), payload)
                self.assertEqual(parent.stat().st_mode & 0o7777, 0o2700)

    def test_private_controller_read_search_directories_are_hardened_after_preflight(
        self,
    ):
        for mode in (0o755, 0o2755):
            with self.subTest(mode=oct(mode)), tempfile.TemporaryDirectory() as temp:
                parent = Path(temp)
                parent_mode = parent.stat().st_mode
                root = parent / "installation-backups"
                root.mkdir(mode=0o700)
                root.chmod(mode)
                nested = root / "jobs"
                nested.mkdir(mode=0o700)
                nested.chmod(mode)
                record = nested / "retained.json"
                payload = b'{"retained":"private-value"}'
                record.write_bytes(payload)
                record.chmod(0o600)
                identities = {
                    path: (path.stat().st_dev, path.stat().st_ino, path.stat().st_uid)
                    for path in (root, nested, record)
                }
                success, error = user_management._repair_private_controller_tree(
                    str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
                )
                self.assertTrue(success, error)
                for path in (root, nested):
                    self.assertEqual(path.stat().st_mode & 0o7777, 0o700)
                self.assertEqual(record.stat().st_mode & 0o7777, 0o600)
                self.assertEqual(record.read_bytes(), payload)
                self.assertEqual(parent.stat().st_mode, parent_mode)
                self.assertEqual(
                    identities,
                    {
                        path: (
                            path.stat().st_dev,
                            path.stat().st_ino,
                            path.stat().st_uid,
                        )
                        for path in (root, nested, record)
                    },
                )

    def test_empty_read_search_controller_directory_can_be_made_private(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            success, error = user_management._repair_private_controller_tree(
                str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
            )
            self.assertTrue(success, error)
            self.assertEqual(root.stat().st_mode & 0o7777, 0o700)
            self.assertEqual(list(root.iterdir()), [])

    def test_writable_directory_refuses_all_changes_after_read_search_parent(self):
        for mode in (0o775, 0o707, 0o2777, 0o1755, 0o4755):
            with self.subTest(mode=oct(mode)), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "installation-backups"
                root.mkdir(mode=0o755)
                root.chmod(0o755)
                nested = root / "jobs"
                nested.mkdir(mode=0o700)
                nested.chmod(mode)
                with (
                    patch.object(user_management.os, "fchown") as ownership,
                    patch.object(user_management.os, "fchmod") as permissions,
                ):
                    success, _ = user_management._repair_private_controller_tree(
                        str(root),
                        os.geteuid(),
                        os.getegid(),
                        os.geteuid(),
                        os.getegid(),
                    )
                self.assertFalse(success)
                ownership.assert_not_called()
                permissions.assert_not_called()
                self.assertEqual(root.stat().st_mode & 0o7777, 0o755)
                self.assertEqual(nested.stat().st_mode & 0o7777, mode)

    def test_private_directory_hardening_must_take_effect_before_success(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            with patch.object(user_management.os, "fchmod") as permissions:
                success, error = user_management._repair_private_controller_tree(
                    str(root),
                    os.geteuid(),
                    os.getegid(),
                    os.geteuid(),
                    os.getegid(),
                )
            self.assertFalse(success)
            self.assertIn("private", error.lower())
            permissions.assert_called_once()
            self.assertEqual(root.stat().st_mode & 0o7777, 0o755)

    def test_directory_hardening_preserves_restricted_owner_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o700)
            root.chmod(0o555)
            success, error = user_management._repair_private_controller_tree(
                str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
            )
            self.assertTrue(success, error)
            self.assertEqual(root.stat().st_mode & 0o7777, 0o500)

    def test_directory_hardening_never_makes_a_shared_payload_acceptable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            record = root / "active.json"
            payload = b'{"retained":"private-value"}'
            record.write_bytes(payload)
            record.chmod(0o640)
            with (
                patch.object(user_management.os, "fchmod") as permissions,
                patch.object(user_management.os, "fchown") as ownership,
            ):
                success, error = user_management._repair_private_controller_tree(
                    str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
                )
            self.assertFalse(success)
            permissions.assert_not_called()
            ownership.assert_not_called()
            self.assertNotIn("private-value", error)
            self.assertEqual(root.stat().st_mode & 0o7777, 0o755)
            self.assertEqual(record.read_bytes(), payload)

    def test_private_controller_ownership_change_must_be_effective(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o700)
            with patch.object(user_management.os, "fchown") as ownership:
                success, error = user_management._repair_private_controller_tree(
                    str(root),
                    os.geteuid() + 1,
                    os.getegid(),
                    os.geteuid(),
                    os.getegid(),
                )
            self.assertFalse(success)
            self.assertIn("verified", error)
            ownership.assert_called_once()
            self.assertEqual(root.stat().st_uid, os.geteuid())

    def test_private_directory_mount_is_rechecked_after_hardening(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            original_mode = os.fchmod
            original_mount = user_management._controller_state_mount_id
            changed = False

            def change_mount(descriptor, mode):
                nonlocal changed
                original_mode(descriptor, mode)
                changed = True

            with (
                patch.object(user_management.os, "fchmod", side_effect=change_mount),
                patch.object(
                    user_management,
                    "_controller_state_mount_id",
                    side_effect=lambda descriptor: original_mount(descriptor)
                    + int(changed),
                ),
            ):
                success, error = user_management._repair_private_controller_tree(
                    str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
                )
            self.assertFalse(success)
            self.assertIn("mount", error.lower())

    def test_controller_root_name_must_still_reference_the_repaired_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            original = os.fchmod
            replacement_inode = []

            def replace_after_chmod(descriptor, mode):
                original(descriptor, mode)
                root.rename(Path(temp) / "retained-private-directory")
                root.mkdir(mode=0o755)
                root.chmod(0o755)
                replacement_inode.append(root.stat().st_ino)

            with patch.object(
                user_management.os, "fchmod", side_effect=replace_after_chmod
            ) as change:
                success, error = user_management._repair_private_controller_tree(
                    str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
                )
            self.assertFalse(success)
            self.assertIn("replaced", error)
            change.assert_called_once()
            self.assertEqual(root.stat().st_ino, replacement_inode[0])
            self.assertEqual(root.stat().st_mode & 0o7777, 0o755)

    def test_sgid_directory_never_authorizes_shared_or_special_payload_repair(self):
        for mode in (0o640, 0o604, 0o2600, 0o4600):
            with (
                self.subTest(mode=oct(mode)),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary) / "installation-backups"
                root.mkdir(mode=0o700)
                root.chmod(0o2700)
                record = root / "active.json"
                payload = b'{"retained":"private-value"}'
                record.write_bytes(payload)
                record.chmod(mode)
                with (
                    patch.object(user_management.os, "fchown") as ownership,
                    patch.object(user_management.os, "fchmod") as permissions,
                ):
                    ok, message = user_management._repair_private_controller_tree(
                        str(root),
                        os.geteuid(),
                        os.getegid(),
                        os.geteuid(),
                        os.getegid(),
                    )
                self.assertFalse(ok)
                self.assertIn(f"mode {mode:04o}", message)
                self.assertNotIn("private-value", message)
                ownership.assert_not_called()
                permissions.assert_not_called()
                self.assertEqual(root.stat().st_mode & 0o7777, 0o2700)
                self.assertEqual(record.stat().st_mode & 0o7777, mode)
                self.assertEqual(record.read_bytes(), payload)

    def test_private_owner_diagnostics_distinguish_uid_from_gid(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "installation-backups"
            root.mkdir(mode=0o700)
            for uid, gid, expected in (
                (os.geteuid() + 1, os.getegid(), "owner UID"),
                (os.geteuid(), os.getegid() + 1, "owner GID"),
            ):
                with (
                    self.subTest(expected=expected),
                    patch.object(user_management.os, "fchown") as ownership,
                ):
                    ok, message = user_management._repair_private_controller_tree(
                        str(root), uid, gid, uid + 1, gid
                    )
                self.assertFalse(ok)
                self.assertIn(expected, message)
                ownership.assert_not_called()

    def test_private_tree_preflight_refuses_unsafe_entries_before_any_chown(self):
        for unsafe in ("symlink", "hardlink", "shared_mode", "special"):
            with self.subTest(unsafe=unsafe), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / ".dumb-setup"
                root.mkdir(mode=0o700)
                record = root / "run-record.json"
                record.write_text('{"retained":true}')
                record.chmod(0o600)
                if unsafe == "symlink":
                    (root / "unsafe").symlink_to(record)
                elif unsafe == "hardlink":
                    os.link(record, root / "unsafe")
                elif unsafe == "shared_mode":
                    record.chmod(0o640)
                else:
                    os.mkfifo(root / "unsafe", 0o600)
                with patch.object(user_management.os, "fchown") as change:
                    ok, message = user_management._repair_private_controller_tree(
                        str(root),
                        os.geteuid() + 1,
                        os.getegid() + 1,
                        os.geteuid(),
                        os.getegid(),
                    )
                self.assertFalse(ok)
                self.assertIn("controller UID", message)
                self.assertIn("Preserve existing records", message)
                change.assert_not_called()
                self.assertEqual(record.read_text(), '{"retained":true}')

    def test_private_tree_foreign_owner_and_mount_identity_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".dumb-setup"
            root.mkdir(mode=0o700)
            record = root / "run-record.json"
            record.write_text("{}")
            record.chmod(0o600)
            with patch.object(user_management.os, "fchown") as change:
                ok, _ = user_management._repair_private_controller_tree(
                    str(root),
                    os.geteuid() + 1,
                    os.getegid(),
                    os.geteuid() + 2,
                    os.getegid(),
                )
                self.assertFalse(ok)
                change.assert_not_called()
            with (
                patch.object(
                    user_management, "_controller_state_mount_id", side_effect=[1, 1, 2]
                ),
                patch.object(user_management.os, "fchown") as change,
            ):
                ok, _ = user_management._repair_private_controller_tree(
                    str(root),
                    os.geteuid(),
                    os.getegid(),
                    os.geteuid(),
                    os.getegid(),
                )
                self.assertFalse(ok)
                change.assert_not_called()

    def test_private_state_never_uses_service_recursive_chown(self):
        for name in (".dumb-setup", "installation-backups", "backup-storage"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                protected = Path(temp) / name
                protected.mkdir(mode=0o700)
                with (
                    patch.object(
                        user_management,
                        "_repair_private_controller_tree",
                        return_value=(True, None),
                    ) as repair,
                    patch.object(user_management, "chown_recursive") as service_chown,
                ):
                    ok, error = user_management.chown_startup_directory(
                        temp,
                        os.geteuid(),
                        os.getegid(),
                        controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
                    )
                self.assertTrue(ok, error)
                repair.assert_called_once_with(
                    str(protected),
                    os.geteuid(),
                    os.getegid(),
                    os.geteuid(),
                    os.getegid(),
                )
                service_chown.assert_not_called()

    @unittest.skipUnless(
        os.geteuid() == 0,
        "Requires root only to create the historical managed-owner fixture",
    )
    def test_recorded_managed_owner_regression_repairs_without_changing_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".dumb-setup"
            root.mkdir(mode=0o700)
            record = root / ("run-" + "a" * 32 + ".json")
            payload = b'{"run_id":"retained","status":"partial"}'
            record.write_bytes(payload)
            record.chmod(0o600)
            os.chown(record, 1001, 1001)
            os.chown(root, 1001, 1001)
            root.chmod(0o2700)
            ok, error = user_management._repair_private_controller_tree(
                str(root), os.geteuid(), os.getegid(), 1001, 1001
            )
            self.assertTrue(ok, error)
            self.assertEqual(root.stat().st_uid, os.geteuid())
            self.assertEqual(root.stat().st_mode & 0o7777, 0o700)
            self.assertEqual(record.stat().st_uid, os.geteuid())
            self.assertEqual(record.read_bytes(), payload)
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)


class SiloDataAliasTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.parent = self.root / "data"
        self.parent.mkdir()
        self.original = self.root / "silo"
        self.target = self.parent / "silo"
        self.uid = os.geteuid()
        self.gid = os.getegid()
        self.patches = [
            patch.object(user_management, "user_id", self.uid),
            patch.object(user_management, "group_id", self.gid),
            patch.object(user_management, "is_mount", return_value=False),
        ]
        for active in self.patches:
            active.start()
            self.addCleanup(active.stop)

    def migrate(self):
        user_management.migrate_and_symlink(
            str(self.original), str(self.target), private_silo=True
        )

    def test_new_leaf_is_private_without_changing_shared_parent(self):
        self.parent.chmod(0o2775)
        self.original.mkdir()
        before = self.parent.stat()
        old_umask = os.umask(0o002)
        try:
            with patch.object(user_management, "chown_recursive") as recursive:
                self.migrate()
        finally:
            os.umask(old_umask)
        self.assertTrue(self.original.is_symlink())
        self.assertEqual(self.original.resolve(), self.target)
        self.assertEqual(self.target.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(
            (self.target.stat().st_uid, self.target.stat().st_gid), (self.uid, self.gid)
        )
        self.assertEqual(self.parent.stat().st_mode, before.st_mode)
        self.assertEqual(
            (self.parent.stat().st_uid, self.parent.stat().st_gid),
            (before.st_uid, before.st_gid),
        )
        recursive.assert_not_called()

    def test_direct_mount_returns_before_any_target_creation_or_copy(self):
        self.original.mkdir()
        record = self.original / ".secret_key"
        record.write_bytes(b"original-private-key")
        with (
            patch.object(user_management, "is_mount", return_value=True),
            patch.object(user_management.shutil, "copytree") as copy,
            patch.object(user_management, "chown_recursive") as recursive,
        ):
            self.migrate()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.original.is_symlink())
        self.assertEqual(record.read_bytes(), b"original-private-key")
        copy.assert_not_called()
        recursive.assert_not_called()

    def test_populated_original_is_preserved_before_target_mutation(self):
        self.original.mkdir()
        key = self.original / ".secret_key"
        key.write_bytes(b"retained-original")
        before = key.stat()
        with self.assertRaisesRegex(RuntimeError, "explicit migration"):
            self.migrate()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.original.is_symlink())
        self.assertEqual(key.read_bytes(), b"retained-original")
        self.assertEqual(
            user_management._controller_state_stamp(key.stat()),
            user_management._controller_state_stamp(before),
        )

    def test_copy_ownership_failure_preserves_original_before_symlink(self):
        self.original.mkdir()
        record = self.original / "library.db"
        record.write_bytes(b"original-library-database")

        with (
            patch.object(
                user_management,
                "chown_recursive",
                side_effect=[(True, None), (False, "fixture ownership failure")],
            ),
            self.assertRaisesRegex(RuntimeError, "fixture ownership failure"),
        ):
            user_management.migrate_and_symlink(str(self.original), str(self.target))

        self.assertTrue(self.original.is_dir())
        self.assertFalse(self.original.is_symlink())
        self.assertEqual(record.read_bytes(), b"original-library-database")
        self.assertTrue(self.target.is_dir())
        self.assertEqual(
            (self.target / "library.db").read_bytes(), b"original-library-database"
        )

    def test_initial_target_ownership_failure_preserves_original(self):
        self.original.mkdir()
        record = self.original / "library.db"
        record.write_bytes(b"original-library-database")

        with (
            patch.object(
                user_management,
                "chown_recursive",
                return_value=(False, "fixture ownership failure"),
            ),
            self.assertRaisesRegex(RuntimeError, "fixture ownership failure"),
        ):
            user_management.migrate_and_symlink(str(self.original), str(self.target))

        self.assertTrue(self.original.is_dir())
        self.assertFalse(self.original.is_symlink())
        self.assertEqual(record.read_bytes(), b"original-library-database")
        self.assertTrue(self.target.is_dir())
        self.assertEqual(list(self.target.iterdir()), [])

    def test_foreign_empty_original_is_not_adopted(self):
        self.original.mkdir()
        with (
            patch.object(user_management, "user_id", self.uid + 1),
            patch.object(user_management.os, "geteuid", return_value=self.uid + 2),
            self.assertRaisesRegex(RuntimeError, "owned empty directory"),
        ):
            self.migrate()
        self.assertTrue(self.original.is_dir())
        self.assertFalse(self.original.is_symlink())
        self.assertFalse(self.target.exists())

    def test_target_symlink_and_unexpected_original_alias_are_preserved(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.target.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            self.migrate()
        self.assertTrue(self.target.is_symlink())
        self.assertFalse(self.original.exists())
        self.target.unlink()
        self.original.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "unexpected state alias"):
            self.migrate()
        self.assertEqual(self.original.resolve(), elsewhere)
        self.assertFalse(self.target.exists())

    def test_existing_owned_target_contents_and_modes_are_not_rewritten(self):
        self.target.mkdir()
        self.target.chmod(0o777)
        key = self.target / ".secret_key"
        key.write_bytes(b"kept-by-launch-validator")
        key.chmod(0o600)
        before = key.stat()
        self.migrate()
        self.assertEqual(self.original.resolve(), self.target)
        self.assertEqual(self.target.stat().st_mode & 0o7777, 0o777)
        self.assertEqual(key.stat(), before)
        self.assertEqual(key.read_bytes(), b"kept-by-launch-validator")
        self.migrate()
        self.assertEqual(self.original.resolve(), self.target)
        self.assertEqual(self.target.stat().st_mode & 0o7777, 0o777)
        self.assertEqual(
            user_management._controller_state_stamp(key.stat()),
            user_management._controller_state_stamp(before),
        )

    def test_other_services_keep_their_existing_creation_mode(self):
        old_umask = os.umask(0o022)
        try:
            with patch.object(
                user_management, "chown_recursive", return_value=(True, None)
            ):
                user_management.migrate_and_symlink(
                    str(self.original), str(self.target)
                )
        finally:
            os.umask(old_umask)
        self.assertEqual(self.target.stat().st_mode & 0o7777, 0o755)

    def test_silo_mapping_failure_does_not_block_later_service_mappings(self):
        configuration = types.SimpleNamespace(
            get=lambda key, default=None: {
                "data_root": str(self.parent),
                "infinidysk": {"runtime_generation": "2"},
            }.get(key, default),
            uses_legacy_infinidysk_identity=lambda: False,
        )

        def migrate(original, target, **kwargs):
            if original == "/silo":
                self.assertEqual(kwargs, {"private_silo": True})
                raise RuntimeError("Silo requires review")
            if original == "/cleanuparr":
                self.assertEqual(kwargs, {"private_cleanuparr": True})
                return
            self.assertEqual(kwargs, {})

        with (
            patch.object(user_management, "config", configuration),
            patch.object(user_management, "is_mount", return_value=True),
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(user_management, "cleanup_broken_symlinks"),
            patch.object(
                user_management, "migrate_and_symlink", side_effect=migrate
            ) as calls,
            patch.object(
                user_management, "_major_migration_recovery_pending", return_value=False
            ),
        ):
            user_management.migrate_symlinks()
        self.assertIn(
            ("/emby", str(self.parent / "emby")),
            [call.args for call in calls.call_args_list],
        )


if __name__ == "__main__":
    unittest.main()
