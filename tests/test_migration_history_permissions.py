import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from utils import migration_history_permissions as permissions


class MigrationHistoryPermissionsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "arr-postgres-migration"
        self.root.mkdir(mode=0o700)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir(mode=0o700)
        self.uid, self.gid = os.geteuid(), os.getegid()

    def job(self, identifier="a" * 32, status="completed", mode=0o644):
        path = self.jobs / f"{identifier}.json"
        path.write_text(
            json.dumps(
                {"job_id": identifier, "status": status, "rollback_available": True}
            ),
            encoding="utf-8",
        )
        path.chmod(mode)
        return path

    def harden(self):
        return permissions.harden_legacy_migration_history(
            self.root, self.uid, self.gid
        )

    def test_terminal_legacy_history_becomes_readable_without_changing_bytes_or_owner(
        self,
    ):
        files = [
            self.job(),
            self.job("b" * 32, "failed_rolled_back"),
            self.job("c" * 32, "rolled_back"),
        ]
        before = {
            path: (path.read_bytes(), path.stat().st_uid, path.stat().st_gid)
            for path in files
        }
        ok, error = self.harden()
        self.assertTrue(ok, error)
        for path in files:
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertEqual(
                before[path],
                (path.read_bytes(), path.stat().st_uid, path.stat().st_gid),
            )
        with patch.object(permissions.os, "fchmod") as change:
            self.assertEqual((True, None), self.harden())
        change.assert_not_called()

    def test_all_legacy_records_are_validated_before_any_permissions_change(self):
        accepted = self.job()
        for invalid in ("running", "failed", "interrupted", "rollback_failed"):
            with self.subTest(status=invalid):
                rejected = self.job("b" * 32, invalid)
                ok, error = self.harden()
                self.assertFalse(ok)
                self.assertIn("recovery state", error)
                self.assertEqual(0o644, stat.S_IMODE(accepted.stat().st_mode))
                self.assertEqual(0o644, stat.S_IMODE(rejected.stat().st_mode))

    def test_unknown_or_malformed_record_is_retained_without_any_changes(self):
        accepted = self.job()
        rejected = self.job("b" * 32)
        for raw in (b"not-json", b"[]", b'{"job_id":"wrong","status":"completed"}'):
            with self.subTest(raw=raw):
                rejected.write_bytes(raw)
                ok, _ = self.harden()
                self.assertFalse(ok)
                self.assertEqual(0o644, stat.S_IMODE(accepted.stat().st_mode))

    def test_writable_shared_or_special_permissions_are_never_adopted(self):
        path = self.job()
        for mode in (0o664, 0o666, 0o640, 0o4644):
            with self.subTest(mode=mode):
                path.chmod(mode)
                ok, _ = self.harden()
                self.assertFalse(ok)
                self.assertEqual(mode, stat.S_IMODE(path.stat().st_mode))

    def test_symlinks_and_hardlinks_are_not_followed(self):
        outside = Path(self.temporary.name) / "outside"
        outside.write_text('{"status":"completed"}')
        outside.chmod(0o644)
        path = self.jobs / ("a" * 32 + ".json")
        path.symlink_to(outside)
        self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE(outside.stat().st_mode))
        path.unlink()
        path = self.job()
        os.link(path, outside.with_name("linked"))
        self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))

    def test_jobs_symlink_or_nonprivate_parent_refuses_without_changes(self):
        path = self.job()
        self.root.chmod(0o755)
        self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))
        self.root.chmod(0o700)
        destination = self.jobs.with_name("retained-jobs")
        self.jobs.rename(destination)
        self.jobs.symlink_to(destination)
        self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE((destination / path.name).stat().st_mode))

    def test_foreign_controller_tree_is_not_adopted_as_legacy_history(self):
        path = self.job()
        for _ in range(2):
            ok, _ = permissions.harden_legacy_migration_history(
                self.root, self.uid + 1, self.gid
            )
            self.assertFalse(ok)
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))

    def test_mount_boundary_fails_before_any_change(self):
        path = self.job()
        with patch.object(permissions, "_mount_id", side_effect=[1, 1, 2]):
            self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))

    def test_root_mount_boundary_is_checked_against_parent(self):
        path = self.job()
        with patch.object(permissions, "_mount_id", side_effect=[1, 2]):
            self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))

    def test_record_replacement_during_preflight_is_rejected(self):
        path = self.job()
        original = path.read_bytes()
        mount_id = permissions._mount_id
        calls = 0

        def observe(descriptor):
            nonlocal calls
            calls += 1
            if calls == 4:
                replacement = self.jobs / "replacement"
                replacement.write_bytes(original)
                replacement.chmod(0o644)
                replacement.replace(path)
            return mount_id(descriptor)

        with patch.object(permissions, "_mount_id", side_effect=observe):
            self.assertFalse(self.harden()[0])
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))


if __name__ == "__main__":
    unittest.main()
