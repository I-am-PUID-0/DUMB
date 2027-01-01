"""Managed startup recovers dead native mounts without detaching other owners."""

from contextlib import ExitStack
import errno
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import infinidysk_v2_mount_probe as probe
from utils import infinidysk_v2_mount_recovery as recovery
from utils import infinidysk_v2_topology as topology


class NativeMountRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "delivery"
        self.target.mkdir()
        self.data = self.root / "native-data"
        self.data.mkdir()
        self.uid, self.gid = os.geteuid(), os.getegid()
        self.row = {
            "path": str(self.target),
            "filesystem": "fuse",
            "source": "infinidysk",
            "root": "/",
            "mount_id": "123",
            "device": "0:123",
            "options": {f"user_id={self.uid}", f"group_id={self.gid}"},
        }
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.records = self.stack.enter_context(
            patch.object(recovery, "mount_records", return_value=[self.row])
        )
        self.dead = self.stack.enter_context(
            patch.object(recovery, "_require_disconnected")
        )
        self.mount_id = self.stack.enter_context(
            patch.object(recovery, "_fd_mount_id", return_value="123")
        )
        self.detach = self.stack.enter_context(
            patch.object(recovery, "_unmount_native")
        )
        self.verify = self.stack.enter_context(
            patch.object(
                recovery, "validate_native_mount_target", return_value=(True, None)
            )
        )

    def recover(self):
        return recovery.recover_disconnected_native_mount(
            self.target, self.data, self.uid, self.gid
        )

    def test_dead_owned_mount_unmounts_as_owner_and_rechecks_empty_target(self):
        logger = Mock()
        result = recovery.recover_disconnected_native_mount(
            self.target, self.data, self.uid, self.gid, logger=logger
        )
        self.assertEqual(result, (True, None))
        self.detach.assert_called_once_with(self.target, self.uid, self.gid)
        self.assertEqual(self.dead.call_count, 2)
        self.verify.assert_called_once_with(self.target)
        logger.info.assert_called_once()
        info = (self.data / "infinidysk.lock").stat()
        self.assertEqual((info.st_uid, info.st_gid), (self.uid, self.gid))
        # The helper releases the lock; the next native process can acquire it.
        with (self.data / "infinidysk.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_unmounted_directory_never_creates_lock_or_invokes_detach(self):
        self.records.return_value = []
        self.assertEqual(self.recover(), (True, None))
        self.detach.assert_not_called()
        self.dead.assert_not_called()
        self.assertFalse((self.data / "infinidysk.lock").exists())

    def test_healthy_native_mount_remains_mounted(self):
        self.dead.side_effect = ValueError(recovery.RECOVERY_REFUSED)
        self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()

    def test_other_owners_types_and_unproven_identity_are_preserved(self):
        for changes in (
            {"filesystem": "fuse.rclone"},
            {"source": "other"},
            {"root": "/other"},
            {"options": {f"user_id={self.uid + 1}", f"group_id={self.gid}"}},
            {"options": {f"user_id={self.uid}", f"group_id={self.gid + 1}"}},
            {"mount_id": ""},
            {"device": ""},
        ):
            with self.subTest(changes=changes):
                self.records.return_value = [{**self.row, **changes}]
                self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()
        self.dead.assert_not_called()

    def test_nested_and_stacked_mounts_are_preserved(self):
        for rows in (
            [self.row, {**self.row, "mount_id": "124"}],
            [self.row, {**self.row, "path": str(self.target / "child")}],
            [{**self.row, "path": str(self.target / "child")}],
        ):
            self.records.return_value = rows
            self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()

    def test_redirected_parent_or_lock_is_preserved(self):
        link = self.root / "link"
        link.symlink_to(self.root, target_is_directory=True)
        self.target = link / "delivery"
        self.row["path"] = str(self.target)
        self.assertFalse(self.recover()[0])
        self.target = self.root / "delivery"
        self.row["path"] = str(self.target)
        private = self.root / "keep"
        private.write_text("keep")
        (self.data / "infinidysk.lock").symlink_to(private)
        self.assertFalse(self.recover()[0])
        self.assertEqual(private.read_text(), "keep")
        self.detach.assert_not_called()

    def test_native_owner_in_another_process_blocks_recovery_via_shared_lock(self):
        with (self.data / "infinidysk.lock").open("w+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()
        self.dead.assert_not_called()

    def test_changed_mount_id_device_owner_or_pin_prevents_detach(self):
        for changes in (
            {"mount_id": "124"},
            {"device": "0:124"},
            {"source": "other"},
            {"options": {f"user_id={self.uid}", f"group_id={self.gid}", "ro"}},
        ):
            self.records.side_effect = [[self.row], [{**self.row, **changes}]]
            self.assertFalse(self.recover()[0])
        self.records.side_effect = None
        self.mount_id.return_value = "124"
        self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()

    def test_replaced_native_lock_or_directory_prevents_detach(self):
        def replace_lock(_target):
            lock = self.data / "infinidysk.lock"
            lock.unlink()
            lock.touch()

        self.dead.side_effect = replace_lock
        self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()
        self.dead.side_effect = None

        def replace_directory(_target):
            moved = self.data.with_name("moved-data")
            if not moved.exists():
                self.data.rename(moved)
                self.data.mkdir()

        self.dead.side_effect = replace_directory
        self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()

    def test_endpoint_replaced_by_live_mount_before_detach_is_preserved(self):
        self.dead.side_effect = [None, ValueError(recovery.RECOVERY_REFUSED)]
        self.assertFalse(self.recover()[0])
        self.detach.assert_not_called()

    def test_pin_and_mount_identity_checked_again_after_both_probes(self):
        self.mount_id.side_effect = ["123", "456"]
        self.assertEqual(self.recover(), (False, recovery.RECOVERY_REFUSED))
        self.assertEqual(self.dead.call_count, 2)
        self.assertEqual(self.dead.call_args_list[0], self.dead.call_args_list[1])
        self.detach.assert_not_called()
        self.mount_id.side_effect = None
        self.records.side_effect = [
            [self.row],
            [self.row],
            [{**self.row, "device": "0:9"}],
        ]
        self.assertEqual(self.recover(), (False, recovery.RECOVERY_REFUSED))
        self.detach.assert_not_called()

    def test_probe_timeout_releases_pin_without_unmounting(self):
        self.dead.side_effect = [None, subprocess.TimeoutExpired(["probe"], 2)]
        self.assertEqual(self.recover(), (False, recovery.RECOVERY_REFUSED))
        self.detach.assert_not_called()
        with self.assertRaises(OSError) as error:
            os.fstat(self.dead.call_args.args[0])
        self.assertEqual(error.exception.errno, errno.EBADF)

    def test_unreadable_namespace_and_detach_failure_block_startup(self):
        self.records.side_effect = PermissionError("private metadata")
        self.assertEqual(self.recover(), (False, recovery.RECOVERY_REFUSED))
        self.detach.assert_not_called()
        self.records.side_effect = None
        self.detach.side_effect = OSError(errno.EPERM, "private metadata")
        result = self.recover()
        self.assertFalse(result[0])
        self.assertNotIn("private metadata", result[1])

    def test_replacement_or_nonempty_path_after_detach_is_not_reused(self):
        self.verify.return_value = (
            False,
            "Native mount target must be an empty directory",
        )
        self.assertFalse(self.recover()[0])
        self.detach.assert_called_once()


class MountInspectionTests(unittest.TestCase):
    def test_only_enotconn_is_a_disconnected_endpoint(self):
        for code in (errno.EPERM, errno.ENOENT, errno.EIO, errno.ENOTCONN):
            with (
                self.subTest(code=code),
                patch.object(probe.os, "fstat", side_effect=OSError(code, "private")),
                patch.object(probe.os, "open") as directory,
            ):
                self.assertEqual(probe.disconnected(42), code == errno.ENOTCONN)
                directory.assert_not_called()

    def test_cached_root_requires_both_open_and_fresh_lookup_disconnected(self):
        for code in (errno.EPERM, errno.ENOENT, errno.EIO, errno.ENOTCONN):
            with (
                self.subTest(code=code),
                patch.object(probe.os, "fstat"),
                patch.object(
                    probe.os, "open", side_effect=OSError(code, "private")
                ) as directory,
                patch.object(
                    probe.os, "stat", side_effect=OSError(errno.ENOTCONN, "private")
                ) as lookup,
            ):
                self.assertEqual(probe.disconnected(42), code == errno.ENOTCONN)
                directory.assert_called_once_with(
                    ".",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=42,
                )
                if code == errno.ENOTCONN:
                    self.assertRegex(
                        lookup.call_args.args[0], r"^\.dumb-mount-probe-[0-9a-f]{32}$"
                    )
                    self.assertEqual(
                        lookup.call_args.kwargs,
                        {"dir_fd": 42, "follow_symlinks": False},
                    )
                else:
                    lookup.assert_not_called()

    def test_cached_root_with_live_or_ambiguous_lookup_is_preserved(self):
        for error in (None, errno.EPERM, errno.ENOENT, errno.EIO):
            with (
                self.subTest(error=error),
                patch.object(probe.os, "fstat"),
                patch.object(
                    probe.os, "open", side_effect=OSError(errno.ENOTCONN, "private")
                ),
                patch.object(
                    probe.os,
                    "stat",
                    side_effect=OSError(error, "private") if error else None,
                ),
            ):
                self.assertFalse(probe.disconnected(42))

    def test_live_directory_is_closed_without_looking_up_children(self):
        with (
            patch.object(probe.os, "fstat"),
            patch.object(probe.os, "open", return_value=43),
            patch.object(probe.os, "close") as close,
            patch.object(probe.os, "stat") as lookup,
        ):
            self.assertFalse(probe.disconnected(42))
        close.assert_called_once_with(43)
        lookup.assert_not_called()

    def test_real_probe_passes_only_the_pin_and_rejects_a_live_directory(self):
        fd = os.open(".", os.O_PATH | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            with self.assertRaisesRegex(ValueError, "existing mount was preserved"):
                recovery._require_disconnected(fd)
        self.assertEqual(run.call_args.kwargs["pass_fds"], (fd,))
        self.assertEqual(run.call_args.kwargs["timeout"], 2)
        self.assertEqual(run.call_args.kwargs["env"], {})

    def test_failed_missing_or_silent_probe_cannot_authorize_recovery(self):
        for status, output in ((2, b""), (-9, b""), (0, b""), (1, b"disconnected\n")):
            with (
                self.subTest(status=status),
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], status, output),
                ),
            ):
                with self.assertRaises(ValueError):
                    recovery._require_disconnected(42)
        with patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, b"disconnected\n"),
        ):
            recovery._require_disconnected(42)

    def test_read_only_validation_uses_kernel_mounts_before_accessing_dead_root(self):
        with patch.object(
            Path, "is_symlink", side_effect=AssertionError("stat dead root")
        ):
            valid, reason = topology.validate_native_mount_target(
                "/unused/native", [{"path": "/unused/native"}]
            )
        self.assertFalse(valid)
        self.assertIn("occupied", reason)

    def test_mount_parser_retains_owner_and_identity_for_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mountinfo"
            path.write_text(
                "123 1 0:123 / /mnt/native rw shared:12 - fuse infinidysk rw,user_id=1000,group_id=1000\n"
            )
            row = topology.mount_records(path)[0]
        self.assertEqual(row["mount_id"], "123")
        self.assertEqual(row["device"], "0:123")
        self.assertIn("user_id=1000", row["options"])
        self.assertTrue(row["shared"])


if __name__ == "__main__":
    unittest.main()
