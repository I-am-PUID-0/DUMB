"""Managed startup recovers dead native mounts without detaching other owners."""

from contextlib import ExitStack
import errno
import fcntl
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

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
        for code in (errno.EPERM, errno.ENOENT, errno.EIO):
            with patch.object(
                recovery.os, "stat", side_effect=OSError(code, "private")
            ):
                with self.assertRaises(ValueError):
                    recovery._require_disconnected(Path("/unused"))
        with patch.object(recovery.os, "stat", return_value=Mock()):
            with self.assertRaises(ValueError):
                recovery._require_disconnected(Path("/unused"))
        with patch.object(
            recovery.os, "stat", side_effect=OSError(errno.ENOTCONN, "dead")
        ):
            recovery._require_disconnected(Path("/unused"))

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
