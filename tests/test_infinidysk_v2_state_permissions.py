import ast
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from utils import infinidysk_v2_state_permissions as permissions


class InfiniDyskStatePermissionsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.config = Path(self.temporary.name) / "config"
        self.config.mkdir(mode=0o700)
        self.migrations = self.config / "migrations"
        self.migrations.mkdir(mode=0o755)
        self.root = self.migrations / "infinidysk-v2"
        self.root.mkdir(mode=0o700)
        self.uid, self.gid = os.geteuid(), os.getegid()
        self.managed_uid = 1000 if self.uid == 0 else self.uid
        self.managed_gid = 1000 if self.uid == 0 else self.gid
        self.metadata = [self.root]
        for name in ("jobs", "previews", "queue-checks"):
            path = self.root / name
            path.mkdir(mode=0o700)
            self.metadata.append(path)
        plan = {
            "protocol": 1,
            "job_type": "infinidysk_v1_to_v2",
            "plan_fingerprint": "c" * 64,
        }
        self.job = self.root / "jobs" / ("a" * 32 + ".json")
        self.write(
            self.job,
            {
                "protocol": 1,
                "job_type": "infinidysk_v1_to_v2",
                "job_id": "a" * 32,
                "mode": "cutover",
                "status": "recovery_required",
                "plan_fingerprint": "c" * 64,
                "plan": plan,
            },
        )
        self.write(
            self.root / "previews" / ("b" * 64 + ".json"),
            {"plan": plan, "expires_at": 100, "used_for_start": True},
        )
        self.write(
            self.root / "preview-task.json",
            {
                "task_id": "d" * 32,
                "status": "completed",
                "options": {},
                "options_fingerprint": "e" * 64,
            },
        )
        backups = self.root / "backups" / ("a" * 32)
        backups.mkdir(parents=True)
        self.backup = backups / "db.sqlite"
        self.backup.write_bytes(b"retained original database")
        self.scratch = self.root / "queue-checks" / "retained-scratch.sqlite"
        self.scratch.write_bytes(b"interrupted private database copy")

    def write(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)
        self.metadata.append(path)

    def repair(self):
        return permissions.repair_infinidysk_v2_state(
            self.config, self.uid, self.gid, self.managed_uid, self.managed_gid
        )

    def snapshot(self, path):
        info = path.lstat()
        return (
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            path.read_bytes() if path.is_file() else None,
        )

    def test_controller_state_is_idempotent_and_leaves_payloads_untouched(self):
        paths = [*self.metadata, self.migrations, self.backup, self.scratch]
        before = {path: self.snapshot(path) for path in paths}
        with patch.object(permissions.os, "fchown") as chown:
            for _ in range(2):
                success, error = self.repair()
                self.assertTrue(success, error)
        chown.assert_not_called()
        self.assertEqual(before, {path: self.snapshot(path) for path in paths})

    def test_absent_history_does_not_reject_ordinary_shared_config(self):
        shared = Path(self.temporary.name) / "shared-config"
        shared.mkdir()
        shared.chmod(0o777)
        for with_wrapper in (False, True):
            if with_wrapper:
                (shared / "migrations").mkdir(mode=0o777)
            self.assertEqual(
                (True, None),
                permissions.repair_infinidysk_v2_state(
                    shared, self.uid, self.gid, self.managed_uid, self.managed_gid
                ),
            )

    def test_known_group_writable_config_does_not_change_metadata_policy(self):
        self.config.chmod(0o775)
        self.migrations.chmod(0o775)
        self.assertEqual((True, None), self.repair())
        self.assertEqual(0o775, stat.S_IMODE(self.migrations.stat().st_mode))
        (self.root / "jobs").chmod(0o770)
        self.assertFalse(self.repair()[0])

    def test_count_and_total_byte_limits_apply_before_mutation(self):
        for field, limit in (("MAX_RECORDS", 1), ("MAX_TOTAL_BYTES", 1)):
            with (
                self.subTest(field=field),
                patch.object(permissions, field, limit),
                patch.object(permissions.os, "fchown") as chown,
            ):
                self.assertFalse(self.repair()[0])
            chown.assert_not_called()

    @unittest.skipUnless(os.geteuid() == 0, "Actual ownership repair needs root")
    def test_ineffective_chown_and_late_wrapper_swap_cannot_report_success(self):
        for path in self.metadata:
            os.chown(path, self.managed_uid, self.managed_gid)
        with patch.object(permissions.os, "fchown"):
            self.assertFalse(self.repair()[0])
        actual = os.fchown

        def swap_wrapper(descriptor, uid, gid):
            actual(descriptor, uid, gid)
            if os.readlink(f"/proc/self/fd/{descriptor}").endswith(
                "/preview-task.json"
            ):
                self.migrations.rename(self.config / "retained-migrations")

        with patch.object(permissions.os, "fchown", side_effect=swap_wrapper):
            self.assertFalse(self.repair()[0])

    @unittest.skipUnless(
        os.geteuid() == 0, "Actual legacy service ownership needs root"
    )
    def test_service_owned_records_repair_before_strict_read_across_reboots(self):
        for path in [self.migrations, *self.metadata, self.backup, self.scratch]:
            os.chown(path, self.managed_uid, self.managed_gid)
        payloads = {
            path: self.snapshot(path)
            for path in (self.migrations, self.backup, self.scratch)
        }
        original = {
            path: (stat.S_IMODE(path.stat().st_mode), path.read_bytes())
            for path in self.metadata
            if path.is_file()
        }
        # Exercise the real production reader without importing its controller
        # singleton/configuration or writing into the development runtime.
        source = (
            Path(__file__).resolve().parents[1] / "utils/infinidysk_v2_migration.py"
        )
        tree = ast.parse(source.read_text())
        manager = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "InfiniDyskV2MigrationManager"
        )
        reader = next(
            node
            for node in manager.body
            if isinstance(node, ast.FunctionDef) and node.name == "_read"
        )
        path_function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_path"
        )
        namespace = {
            "os": os,
            "stat": stat,
            "json": json,
            "Path": Path,
            "MAX_STATE_BYTES": permissions.MAX_RECORD_BYTES,
            "InfiniDyskV2MigrationError": RuntimeError,
        }
        exec(  # noqa: S102 - isolated production methods from trusted repository source
            compile(
                ast.Module(body=[path_function, reader], type_ignores=[]),
                str(source),
                "exec",
            ),
            namespace,
        )
        with self.assertRaisesRegex(RuntimeError, "identity or permissions"):
            namespace["_read"](None, self.job)
        for _ in range(2):
            success, error = self.repair()
            self.assertTrue(success, error)
            self.assertEqual(
                "recovery_required", namespace["_read"](None, self.job)["status"]
            )
            for path in self.metadata:
                self.assertEqual(
                    (self.uid, self.gid), (path.stat().st_uid, path.stat().st_gid)
                )
        self.assertEqual(payloads, {path: self.snapshot(path) for path in payloads})
        self.assertEqual(
            original,
            {
                path: (stat.S_IMODE(path.stat().st_mode), path.read_bytes())
                for path in original
            },
        )

    def test_complete_preflight_rejects_bad_record_without_changing_any_owner(self):
        for raw in (
            b"{}",
            b'{"job_id":1,"job_id":2}',
            b'{"value":NaN}',
            b"[]",
            b"not JSON",
        ):
            with self.subTest(raw=raw):
                self.job.write_bytes(raw)
                with patch.object(permissions.os, "fchown") as chown:
                    success, error = self.repair()
                self.assertFalse(success)
                self.assertIn("Preserve all records and backups", error)
                chown.assert_not_called()

    def test_links_shared_modes_and_unexpected_names_are_refused(self):
        for kind in ("symlink", "hardlink", "mode", "special", "unexpected"):
            with self.subTest(kind=kind):
                original = self.job.read_bytes()
                other = self.root / "jobs" / "unexpected.json"
                if kind == "symlink":
                    self.job.unlink()
                    self.job.symlink_to(self.backup)
                elif kind == "hardlink":
                    os.link(self.job, other)
                elif kind == "mode":
                    self.job.chmod(0o640)
                elif kind == "special":
                    self.job.chmod(0o4600)
                else:
                    other.write_text("{}")
                with patch.object(permissions.os, "fchown") as chown:
                    self.assertFalse(self.repair()[0])
                chown.assert_not_called()
                other.unlink(missing_ok=True)
                if self.job.is_symlink():
                    self.job.unlink()
                    self.job.write_bytes(original)
                self.job.chmod(0o600)

    def test_mounted_metadata_leaf_is_refused_before_changes(self):
        actual = permissions._mount_id

        def mount_id(descriptor):
            value = actual(descriptor)
            return (
                value + 1
                if os.readlink(f"/proc/self/fd/{descriptor}").endswith("/previews")
                else value
            )

        with (
            patch.object(permissions, "_mount_id", side_effect=mount_id),
            patch.object(permissions.os, "fchown") as chown,
        ):
            self.assertFalse(self.repair()[0])
        chown.assert_not_called()

    @unittest.skipUnless(os.geteuid() == 0, "Actual foreign ownership needs root")
    def test_unrelated_uid_or_gid_is_never_adopted_on_a_later_boot(self):
        for uid, gid in ((12345, self.gid), (self.uid, 12345)):
            os.chown(self.job, uid, gid)
            for _ in range(2):
                with patch.object(permissions.os, "fchown") as chown:
                    self.assertFalse(self.repair()[0])
                chown.assert_not_called()
                self.assertEqual(
                    (uid, gid), (self.job.stat().st_uid, self.job.stat().st_gid)
                )

    def test_missing_state_is_not_created_and_linked_ancestors_are_refused(self):
        missing = self.config / "other"
        missing.mkdir()
        self.assertEqual(
            (True, None),
            permissions.repair_infinidysk_v2_state(
                missing, self.uid, self.gid, self.managed_uid, self.managed_gid
            ),
        )
        self.assertFalse((missing / "migrations").exists())
        alias = Path(self.temporary.name) / "alias"
        alias.symlink_to(self.config, target_is_directory=True)
        self.assertFalse(
            permissions.repair_infinidysk_v2_state(
                alias, self.uid, self.gid, self.managed_uid, self.managed_gid
            )[0]
        )


if __name__ == "__main__":
    unittest.main()
