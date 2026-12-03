"""Owned-directory creation proofs with synthetic host permission rewrites."""

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from utils import installation_backup as backup


class PrivateDirectoryCreationTests(unittest.TestCase):
    @contextmanager
    def parent(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                yield path, descriptor
            finally:
                os.close(descriptor)

    def mkdir_with_reported_mode(self, mode):
        original = os.mkdir

        def create(name, requested_mode=0o777, **kwargs):
            self.assertEqual(requested_mode, 0o700)
            original(name, requested_mode, **kwargs)
            os.chmod(name, mode, dir_fd=kwargs["dir_fd"])

        return create

    def test_new_owned_read_search_directory_is_hardened_before_validation(self):
        for mode in (0o755, 0o2755):
            with self.subTest(mode=oct(mode)), self.parent() as (parent, descriptor):
                parent_mode = parent.stat().st_mode
                with patch.object(
                    backup.os, "mkdir", side_effect=self.mkdir_with_reported_mode(mode)
                ):
                    with backup._owned_child(
                        descriptor, "installation-backups"
                    ) as root:
                        info = os.fstat(root)
                        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
                        self.assertEqual(
                            (info.st_uid, info.st_gid), (os.geteuid(), os.getegid())
                        )
                self.assertEqual(parent.stat().st_mode, parent_mode)

    def test_existing_read_search_directory_is_not_authorized_by_creation(self):
        with self.parent() as (parent, descriptor):
            child = parent / "installation-backups"
            child.mkdir(mode=0o755)
            child.chmod(0o755)
            payload = child / "active.json"
            payload.write_bytes(b'{"retained":"private-value"}')
            payload.chmod(0o600)
            with (
                patch.object(backup.os, "fchmod") as permissions,
                patch.object(backup.os, "fchown") as ownership,
                self.assertRaises(backup.InstallationBackupError),
            ):
                with backup._owned_child(descriptor, child.name):
                    self.fail("Existing shared state must use the full boot preflight")
            permissions.assert_not_called()
            ownership.assert_not_called()
            self.assertEqual(stat.S_IMODE(child.stat().st_mode), 0o755)
            self.assertEqual(payload.read_bytes(), b'{"retained":"private-value"}')

    def test_new_writable_or_special_directory_is_not_hardened(self):
        for mode in (0o775, 0o707, 0o2777, 0o1755, 0o4755):
            with self.subTest(mode=oct(mode)), self.parent() as (_, descriptor):
                with (
                    patch.object(
                        backup.os,
                        "mkdir",
                        side_effect=self.mkdir_with_reported_mode(mode),
                    ),
                    patch.object(backup.os, "fchmod") as permissions,
                    patch.object(backup.os, "fchown") as ownership,
                    self.assertRaises(backup.InstallationBackupError),
                ):
                    with backup._owned_child(descriptor, "installation-backups"):
                        self.fail("Writable or special directory was accepted")
                permissions.assert_not_called()
                ownership.assert_not_called()

    def test_new_foreign_owner_is_not_adopted(self):
        with self.parent() as (_, descriptor):
            controller_uid = os.geteuid() + 1
            with (
                patch.object(
                    backup.os, "mkdir", side_effect=self.mkdir_with_reported_mode(0o755)
                ),
                patch.object(backup.os, "geteuid", return_value=controller_uid),
                patch.object(backup.os, "fchmod") as permissions,
                patch.object(backup.os, "fchown") as ownership,
                self.assertRaises(backup.InstallationBackupError),
            ):
                with backup._owned_child(descriptor, "installation-backups"):
                    self.fail("Foreign-owned state was accepted")
            permissions.assert_not_called()
            ownership.assert_not_called()

    def test_new_directory_must_actually_enforce_private_permissions(self):
        with self.parent() as (_, descriptor):
            with (
                patch.object(
                    backup.os, "mkdir", side_effect=self.mkdir_with_reported_mode(0o755)
                ),
                patch.object(backup.os, "fchmod") as permissions,
                self.assertRaises(backup.InstallationBackupError),
            ):
                with backup._owned_child(descriptor, "installation-backups"):
                    self.fail("A storage-side no-op chmod was accepted")
            permissions.assert_called_once()

    def test_inherited_group_repair_must_actually_change_the_new_directory(self):
        with self.parent() as (_, descriptor):
            controller_gid = os.getegid() + 1
            with (
                patch.object(backup.os, "getegid", return_value=controller_gid),
                patch.object(backup.os, "fchown") as ownership,
                self.assertRaises(backup.InstallationBackupError),
            ):
                with backup._owned_child(descriptor, "installation-backups"):
                    self.fail("An ineffective group repair was accepted")
            ownership.assert_called_once()

    def test_new_directory_mount_is_rechecked_after_hardening(self):
        with self.parent() as (_, descriptor):
            original_mode = os.fchmod
            original_mount = backup._private_directory_mount_id
            changed = False

            def change_mount(opened, mode):
                nonlocal changed
                original_mode(opened, mode)
                changed = True

            with (
                patch.object(backup.os, "fchmod", side_effect=change_mount),
                patch.object(
                    backup,
                    "_private_directory_mount_id",
                    side_effect=lambda opened: original_mount(opened) + int(changed),
                ),
                self.assertRaises(backup.InstallationBackupError),
            ):
                with backup._owned_child(descriptor, "installation-backups"):
                    self.fail("A changed mount was accepted")

    def test_replaced_created_directory_is_never_accepted(self):
        with self.parent() as (parent, descriptor):
            child = parent / "installation-backups"
            replacement_identity = []
            original = os.fchmod
            original_mkdir = os.mkdir

            def replace_after_chmod(opened, mode):
                original(opened, mode)
                child.rename(parent / "retained-created-directory")
                original_mkdir(child, 0o700)
                replacement_identity.append(child.stat().st_ino)

            with (
                patch.object(
                    backup.os, "mkdir", side_effect=self.mkdir_with_reported_mode(0o755)
                ),
                patch.object(
                    backup.os, "fchmod", side_effect=replace_after_chmod
                ) as change,
                self.assertRaises(backup.InstallationBackupError),
            ):
                with backup._owned_child(descriptor, child.name):
                    self.fail("The created directory was replaced before use")
            change.assert_called_once()
            self.assertEqual(child.stat().st_ino, replacement_identity[0])
            self.assertEqual(stat.S_IMODE(child.stat().st_mode), 0o700)

    def test_real_admitted_installation_lease_still_blocks_after_directory_repair(self):
        from tests.test_installation_backup import ManagerTests
        from utils import user_management

        fixture = ManagerTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        preview = fixture.manager.preview({"destination_id": "fixture"})
        self.assertTrue(preview["ready"], preview["blockers"])
        request = fixture.manager._validated_request(
            "backup",
            {
                "preview_token": preview["preview_token"],
                "confirmation": preview["confirmation_text"],
                "acknowledgements": {
                    "downtime": True,
                    "secrets": True,
                    "external_state": True,
                },
            },
        )
        with patch.object(threading.Thread, "start"):
            admitted = fixture.manager._admit("backup", request)
        fixture.manager._worker = None
        root = fixture.manager.state_root
        paths = [
            root / "active.json",
            root / "jobs" / (admitted["job"]["job_id"] + ".json"),
        ]
        retained = {path: path.read_bytes() for path in paths}
        root.chmod(0o755)
        (root / "jobs").chmod(0o2755)
        success, error = user_management._repair_private_controller_tree(
            str(root), os.geteuid(), os.getegid(), os.geteuid(), os.getegid()
        )
        self.assertTrue(success, error)
        self.assertEqual({path: path.read_bytes() for path in paths}, retained)
        recovered = backup.InstallationBackupManager(
            fixture.config, fixture.handler, storage=fixture.storage
        )
        with (
            patch.object(backup, "_MANAGER", recovered),
            patch.object(backup, "_BOOT_HOLD", None),
        ):
            recovered.initialize_controller()
            self.assertTrue(recovered.has_blocking_job())
            self.assertIsNotNone(backup.installation_backup_blocker())
            self.assertEqual(recovered.status()["job"]["status"], "recovery_required")
        self.assertEqual(paths[0].read_bytes(), retained[paths[0]])
        self.assertEqual(fixture.handler.events, [])


if __name__ == "__main__":
    unittest.main()
