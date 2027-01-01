"""Synthetic controller state only. No mounted installation paths."""

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from utils import controller_storage as storage


class ControllerStorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.root = self.base / "config"
        self.root.mkdir(mode=0o700)
        self.auth = self.root / "users.json"
        self.enterContext(patch.object(storage, "CONFIG_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(self.auth)))

    def test_unsafe_custom_ancestors_are_not_fixed_or_followed(self):
        self.assertFalse(storage.check_auth_storage(self.auth, initialize=True))
        self.auth.touch(mode=0o600)
        self.assertTrue(storage.check_auth_storage(self.auth))
        self.root.chmod(0o777)
        with self.assertRaises(PermissionError):
            storage.check_auth_storage(self.auth, initialize=True)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o777)
        self.root.chmod(0o700)
        alias = self.base / "alias"
        alias.symlink_to(self.root)
        with self.assertRaises(OSError):
            storage.check_auth_storage(alias / "users.json")
        self.auth.unlink()
        with self.assertRaises(PermissionError):
            storage.check_auth_storage(self.auth)
        self.auth.symlink_to(self.base / "absent")
        with self.assertRaises(PermissionError):
            storage.check_auth_storage(self.auth, initialize=True)

    def test_override_cannot_repurpose_settings_or_controller_subtrees(self):
        for name in (*storage.PRIVATE_FILES, *storage.CONTROLLER_OWNED_CONFIG_ENTRIES):
            leaf = self.root / name / "accounts.json"
            with self.subTest(name=name), self.assertRaises(PermissionError):
                storage.check_auth_storage(leaf, initialize=True)
            self.assertFalse(leaf.parent.exists())
        for name in ("dumb_config.json", ".env", "dumb_config.json.bak"):
            with self.subTest(name=name), self.assertRaises(PermissionError):
                storage.check_auth_storage(self.root / name, initialize=True)

    def test_only_the_selected_direct_override_joins_private_leaf_repair(self):
        override = self.root / "accounts.json"
        other = self.root / "application.json"
        external = self.base / "external.json"
        nested = self.root / "isolated" / "auth.json"
        nested.parent.mkdir()
        for path in (override, other, external, nested):
            path.write_bytes(b"unchanged")
            path.chmod(0o644)

        for path in (external, nested, override):
            with (
                self.subTest(path=path.name),
                patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(path)),
            ):
                # Use an already compliant root so this also runs in unprivileged CI.
                self.root.chmod(0o710)
                storage.prepare_controller_storage(12345, os.getegid() or 12345)
                self.assertEqual(
                    stat.S_IMODE(path.stat().st_mode),
                    0o600 if path == override else 0o644,
                )
                self.assertEqual(path.read_bytes(), b"unchanged")
                self.assertEqual(stat.S_IMODE(other.stat().st_mode), 0o644)
                self.assertFalse(self.auth.exists())

    @unittest.skipUnless(os.geteuid() == 0, "requires disposable ownership fixtures")
    def test_existing_direct_auth_override_survives_boot_and_restore(self):
        uid = gid = 12345
        override = self.root / "accounts.json"
        staged = self.base / "staged"
        staged.mkdir()
        with patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(override)):
            for folder in (self.root, staged):
                path = folder / override.name
                path.write_bytes(b'{"enabled":true,"users":[]}')
                os.chown(path, uid, gid)
                path.chmod(0o640)
                os.chown(folder, uid, gid)
            saved = override.read_bytes()
            storage.prepare_controller_storage(uid, gid)
            storage.prepare_controller_storage(uid, gid)
            storage.secure_restore(
                [{"path": str(self.root), "kind": "directory", "id": "staged"}],
                self.base,
                {"puid": uid, "pgid": gid},
            )
            for folder in (self.root, staged):
                path = folder / override.name
                self.assertTrue(storage.check_auth_storage(path))
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(
                    (path.stat().st_uid, stat.S_IMODE(path.stat().st_mode)), (0, 0o600)
                )
                self.assertFalse((folder / self.auth.name).exists())

    def test_direct_override_rejects_links_and_preserves_original(self):
        override = self.root / "accounts.json"
        target = self.base / "outside.json"
        target.write_bytes(b"untouched")
        target.chmod(0o644)
        override.symlink_to(target)
        self.root.chmod(0o710)
        with (
            patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(override)),
            self.assertRaises(PermissionError),
        ):
            storage.prepare_controller_storage(12345, os.getegid() or 12345)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        self.assertEqual(target.read_bytes(), b"untouched")

    def test_nested_override_is_not_generic_service_data(self):
        override = self.root / "private" / "accounts" / "custom.json"
        with patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(override)):
            self.assertIn("private", storage.reserved_entries(self.root))
            self.assertTrue(storage.protected_path(override))
            self.assertTrue(storage.protected_path(self.auth))
            self.assertTrue(storage.protected_path(self.root))
            self.assertFalse(storage.protected_path(self.root / "service"))
            self.assertFalse(storage.check_auth_storage(override, initialize=True))
            override.touch(mode=0o600)
            self.assertTrue(storage.check_auth_storage(override))
            override.parent.parent.chmod(0o777)
            with self.assertRaises(PermissionError):
                storage.check_auth_storage(override)

    def test_nested_override_rejected_in_staging_before_publication(self):
        auth = self.root / "private" / "custom.json"
        staged = self.base / "staged"
        staged.mkdir()
        copied = staged / "config" / "private"
        copied.mkdir(parents=True)
        (copied / auth.name).touch(mode=0o600)
        copied.chmod(0o777)
        with (
            patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(auth)),
            self.assertRaises(PermissionError),
        ):
            storage.secure_restore(
                [{"path": str(self.base), "kind": "directory", "id": "staged"}],
                self.base,
                {},
            )
        self.assertFalse(auth.exists())

    def test_no_implicit_ownership_transfer_or_malformed_identity(self):
        for uid in (0, None, -1, True, os.geteuid(), 2**32 - 1):
            with self.subTest(uid=uid), self.assertRaises(PermissionError):
                storage.prepare_controller_storage(uid, 12345)
        self.auth.touch(mode=0o600)
        os.link(self.auth, self.base / "extra")
        with self.assertRaises(PermissionError):
            storage.check_auth_storage(self.auth)

    @unittest.skipUnless(os.geteuid() == 0, "requires disposable ownership fixtures")
    def test_boot_and_restored_metadata_isolate_the_shared_identity(self):
        uid = gid = 12345
        self.base.chmod(0o711)
        os.chown(self.root, uid, gid)
        self.root.chmod(0o777)
        app = self.root / "app"
        app.mkdir(mode=0o700)
        os.chown(app, uid, gid)
        for name in storage.PRIVATE_FILES:
            path = self.root / name
            path.write_bytes(b"unchanged")
            os.chown(path, uid, gid)
            path.chmod(0o666)
        storage.prepare_controller_storage(uid, gid)
        storage.prepare_controller_storage(uid, gid)
        self.assertEqual(self.root.stat().st_uid, 0)
        for name in storage.PRIVATE_FILES:
            p = self.root / name
            self.assertEqual(p.read_bytes(), b"unchanged")
            self.assertEqual(
                (p.stat().st_uid, stat.S_IMODE(p.stat().st_mode)), (0, 0o600)
            )
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-S",
                "-c",
                "import os,sys; r=sys.argv[1]; assert os.access(r,os.X_OK) and not os.access(r,os.W_OK); "
                "assert os.access(r+'/app',os.W_OK); "
                "assert not any(os.access(r+'/'+p,m) for p in sys.argv[2:] for m in (os.R_OK,os.W_OK))",
                str(self.root),
                *storage.PRIVATE_FILES,
            ],
            user=uid,
            group=gid,
            extra_groups=[],
            env={},
            check=True,
            timeout=5,
        )
        staged = self.base / "staged"
        staged.mkdir()
        other = staged / self.auth.name
        other.write_bytes(b"archive")
        for entry in (staged, other):
            os.chown(entry, uid, gid)
            entry.chmod(0o777 if entry == staged else 0o666)
        storage.secure_restore(
            [{"path": str(self.root), "kind": "directory", "id": "staged"}],
            self.base,
            {"puid": uid, "pgid": gid},
        )
        self.assertTrue(storage.check_auth_storage(other))
        self.assertEqual(other.read_bytes(), b"archive")
        self.assertEqual(self.auth.read_bytes(), b"unchanged")
        self.assertFalse(staged.stat().st_mode & 0o022)

    @unittest.skipUnless(os.geteuid() == 0, "requires disposable ownership fixtures")
    def test_foreign_or_mounted_legacy_leaf_is_preserved(self):
        self.auth.write_bytes(b"original")
        for uid in (12346, 12345):
            os.chown(self.auth, uid, uid)
            real = storage._mount_id

            def mount(fd):
                return real(fd) + int(os.path.samestat(os.fstat(fd), self.auth.stat()))

            with (
                patch.object(storage, "_mount_id", mount),
                self.assertRaises(PermissionError),
            ):
                storage.prepare_controller_storage(12345, 12345)
            self.assertEqual(self.auth.stat().st_uid, uid)
            self.assertEqual(self.auth.read_bytes(), b"original")
