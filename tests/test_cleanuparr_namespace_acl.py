"""Real inherited-ACL regressions for Cleanuparr's managed namespace."""

import os
from pathlib import Path
import stat
import struct
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from utils import cleanuparr_runtime as runtime
from utils import user_management as users


class CleanuparrNamespaceAclTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-acl-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.data.mkdir(mode=0o755)
        self.data.chmod(0o755)
        self.alias = self.root / "cleanuparr"
        self.alias.mkdir()
        self.namespace = self.data / "cleanuparr"
        self.state = self.namespace / "replacement"
        self.controller = {
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "data_root": str(self.data),
            "postgres": {},
        }
        self.config = {
            "runtime_dir": str(self.root / "program"),
            "config_dir": str(self.alias / "replacement"),
            "port": 11012,
        }
        self.acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, 7, 0xFFFFFFFF) for tag in (1, 4, 32)
        )
        try:
            os.setxattr(self.data, "system.posix_acl_default", self.acl)
        except OSError as error:
            self.skipTest(f"POSIX default ACL fixture unavailable: {error.errno}")
        self.enterContext(
            patch.object(
                runtime,
                "Path",
                side_effect=lambda value, *parts: (
                    self.alias if value == "/cleanuparr" else Path(value, *parts)
                ),
            )
        )
        self.enterContext(patch.object(users, "user_id", self.controller["puid"]))
        self.enterContext(patch.object(users, "group_id", self.controller["pgid"]))
        self.enterContext(patch.object(users, "_filesystem_type", return_value="ext4"))

    def map_namespace(self, *, legacy=False):
        migrate = users.migrate_and_symlink
        original_umask = os.umask(0o022)
        try:
            if legacy:
                migrate(str(self.alias), str(self.namespace))
                self.assertEqual(stat.S_IMODE(self.namespace.stat().st_mode), 0o777)
                return

            def selected(original, target, **kwargs):
                if original == "/cleanuparr":
                    return migrate(str(self.alias), target, **kwargs)

            manager = SimpleNamespace(
                get=lambda key, default=None: {
                    "data_root": str(self.data),
                    "infinidysk": {"runtime_generation": "2"},
                }.get(key, default),
                uses_legacy_infinidysk_identity=lambda: False,
            )
            with (
                patch.object(users, "config", manager),
                patch.object(users, "migrate_and_symlink", side_effect=selected),
                patch.object(
                    users,
                    "is_mount",
                    side_effect=lambda value: str(value) == str(self.data),
                ),
                patch.object(users, "_prepare_managed_cli_runtime"),
                patch.object(users, "cleanup_broken_symlinks"),
                patch.object(users, "_prepare_chaptarr_data_alias"),
                patch.object(
                    users, "_major_migration_recovery_pending", return_value=False
                ),
            ):
                users.migrate_symlinks()
        finally:
            os.umask(original_umask)

    def prepare(self):
        return runtime.prepare_cleanuparr_configuration(self.config, self.controller)

    def assert_private_preparation(self, *, legacy):
        parent = self.data.stat()
        self.map_namespace(legacy=legacy)
        self.assertTrue(self.alias.is_symlink())
        if not legacy:
            self.assertEqual(stat.S_IMODE(self.namespace.stat().st_mode), 0o700)
        before = self.namespace.stat()
        self.prepare()
        for path in (self.namespace, self.state, self.state / "tmp"):
            info = path.stat()
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
            self.assertEqual(
                (info.st_uid, info.st_gid),
                (self.controller["puid"], self.controller["pgid"]),
            )
        after = self.namespace.stat()
        self.assertEqual(
            (before.st_dev, before.st_ino, before.st_uid, before.st_gid),
            (after.st_dev, after.st_ino, after.st_uid, after.st_gid),
        )
        current_parent = self.data.stat()
        self.assertEqual(
            (
                parent.st_dev,
                parent.st_ino,
                parent.st_uid,
                parent.st_gid,
                parent.st_mode,
            ),
            (
                current_parent.st_dev,
                current_parent.st_ino,
                current_parent.st_uid,
                current_parent.st_gid,
                current_parent.st_mode,
            ),
        )
        for path in (self.data, self.namespace):
            self.assertEqual(os.getxattr(path, "system.posix_acl_default"), self.acl)

    def test_real_mapper_creates_private_namespace_despite_inherited_default_acl(self):
        self.assert_private_preparation(legacy=False)

    def test_legacy_empty_shared_namespace_is_hardened_without_changing_parent_acl(
        self,
    ):
        self.assert_private_preparation(legacy=True)

    def assert_legacy_refused(self):
        with self.assertRaises(runtime.CleanuparrConfigurationError):
            self.prepare()
        self.assertFalse(self.state.exists())
        self.assertEqual(stat.S_IMODE(self.namespace.stat().st_mode), 0o777)
        self.assertEqual(os.getxattr(self.data, "system.posix_acl_default"), self.acl)

    def test_populated_sibling_state_and_credentials_are_not_hardened(self):
        self.map_namespace(legacy=True)
        sibling = self.namespace / "existing"
        sibling.mkdir(mode=0o700)
        credential = sibling / "credentials.fixture"
        credential.write_bytes(b"retained fixture")
        credential.chmod(0o600)
        before = credential.stat()
        self.assert_legacy_refused()
        self.assertEqual(credential.read_bytes(), b"retained fixture")
        self.assertEqual(credential.stat().st_ino, before.st_ino)
        self.assertEqual(stat.S_IMODE(sibling.stat().st_mode), 0o700)

    def test_direct_canonical_custom_state_is_not_implicitly_hardened(self):
        self.map_namespace(legacy=True)
        self.config["config_dir"] = str(self.state)
        self.assert_legacy_refused()

    def test_other_custom_namespace_is_not_hardened(self):
        self.map_namespace(legacy=True)
        custom = self.root / "custom"
        custom.mkdir(mode=0o777)
        custom.chmod(0o777)
        self.config["config_dir"] = str(custom / "replacement")
        self.assert_legacy_refused()
        self.assertEqual(stat.S_IMODE(custom.stat().st_mode), 0o777)
        self.assertFalse((custom / "replacement").exists())

    def test_legacy_namespace_requires_exact_service_user_and_group(self):
        self.map_namespace(legacy=True)
        for field in ("puid", "pgid"):
            with self.subTest(field=field):
                original = self.controller[field]
                self.controller[field] = original + 1
                try:
                    self.assert_legacy_refused()
                finally:
                    self.controller[field] = original

    def test_symlinked_namespace_is_never_followed_for_hardening(self):
        self.map_namespace(legacy=True)
        saved = self.data / "operator-namespace"
        self.namespace.rename(saved)
        self.namespace.symlink_to(saved, target_is_directory=True)
        self.assert_legacy_refused()
        self.assertTrue(self.namespace.is_symlink())
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o777)

    def test_separately_mounted_namespace_is_not_implicitly_hardened(self):
        self.map_namespace(legacy=True)
        mount_id = runtime._namespace_mount_id

        def different(descriptor):
            value = mount_id(descriptor)
            return (
                value + 1
                if os.readlink(f"/proc/self/fd/{descriptor}") == str(self.namespace)
                else value
            )

        with patch.object(runtime, "_namespace_mount_id", side_effect=different):
            self.assert_legacy_refused()

    def test_access_and_named_default_acls_require_explicit_review(self):
        self.map_namespace(legacy=True)
        extended = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, 7, identifier)
            for tag, identifier in (
                (1, 0xFFFFFFFF),
                (2, os.geteuid() + 1),
                (4, 0xFFFFFFFF),
                (16, 0xFFFFFFFF),
                (32, 0xFFFFFFFF),
            )
        )
        for attribute in ("system.posix_acl_access", "system.posix_acl_default"):
            with self.subTest(attribute=attribute):
                os.setxattr(self.namespace, attribute, extended)
                try:
                    self.assert_legacy_refused()
                    self.assertEqual(os.getxattr(self.namespace, attribute), extended)
                finally:
                    if attribute == "system.posix_acl_access":
                        os.removexattr(self.namespace, attribute)
                    else:
                        os.setxattr(self.namespace, attribute, self.acl)

    def test_namespace_mount_changed_on_reopen_is_not_adopted(self):
        self.map_namespace(legacy=True)
        mount_id = runtime._namespace_mount_id
        original_namespace = None

        def changed(descriptor):
            nonlocal original_namespace
            value = mount_id(descriptor)
            if os.readlink(f"/proc/self/fd/{descriptor}") == str(self.namespace):
                if original_namespace is None:
                    original_namespace = descriptor
                elif descriptor != original_namespace:
                    return value + 1
            return value

        with patch.object(runtime, "_namespace_mount_id", side_effect=changed):
            self.assert_legacy_refused()

    def test_unknown_namespace_attributes_are_preserved_for_review(self):
        self.map_namespace(legacy=True)
        os.setxattr(self.namespace, "user.fixture", b"retained")
        self.assert_legacy_refused()
        self.assertEqual(os.getxattr(self.namespace, "user.fixture"), b"retained")

    def test_namespace_replacement_during_preflight_is_not_adopted(self):
        self.map_namespace(legacy=True)
        read_acl = runtime._namespace_default_acl
        replaced = False
        saved = self.data / "retained-original"

        def replace(descriptor):
            nonlocal replaced
            result = read_acl(descriptor)
            if not replaced:
                replaced = True
                self.namespace.rename(saved)
                self.namespace.mkdir(mode=0o777)
                (self.namespace / "operator.fixture").write_bytes(b"retained")
            return result

        with patch.object(runtime, "_namespace_default_acl", side_effect=replace):
            self.assert_legacy_refused()
        self.assertTrue(replaced)
        self.assertEqual(
            (self.namespace / "operator.fixture").read_bytes(), b"retained"
        )
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o777)

    def test_entry_appearing_before_hardening_preserves_shared_mode(self):
        self.map_namespace(legacy=True)
        read_acl = runtime._namespace_default_acl
        inserted = False

        def insert(descriptor):
            nonlocal inserted
            result = read_acl(descriptor)
            if not inserted:
                inserted = True
                (self.namespace / "operator.fixture").write_bytes(b"retained")
            return result

        with patch.object(runtime, "_namespace_default_acl", side_effect=insert):
            self.assert_legacy_refused()
        self.assertEqual(
            (self.namespace / "operator.fixture").read_bytes(), b"retained"
        )

    def test_entry_appearing_after_hardening_blocks_further_preparation(self):
        self.map_namespace(legacy=True)
        chmod = os.fchmod

        def insert(descriptor, mode):
            chmod(descriptor, mode)
            if os.readlink(f"/proc/self/fd/{descriptor}") == str(self.namespace):
                (self.namespace / "operator.fixture").write_bytes(b"retained")

        with (
            patch.object(runtime.os, "fchmod", side_effect=insert),
            self.assertRaises(runtime.CleanuparrConfigurationError),
        ):
            self.prepare()
        self.assertEqual(
            (self.namespace / "operator.fixture").read_bytes(), b"retained"
        )
        self.assertEqual(stat.S_IMODE(self.namespace.stat().st_mode), 0o700)
        self.assertFalse(self.state.exists())

    def test_alias_changed_during_preflight_is_not_repaired(self):
        self.map_namespace(legacy=True)
        read_acl = runtime._namespace_default_acl
        changed = False
        outside = self.root / "operator"
        outside.mkdir()

        def replace(descriptor):
            nonlocal changed
            result = read_acl(descriptor)
            if not changed:
                changed = True
                self.alias.unlink()
                self.alias.symlink_to(outside, target_is_directory=True)
            return result

        with patch.object(runtime, "_namespace_default_acl", side_effect=replace):
            self.assert_legacy_refused()
        self.assertEqual(self.alias.resolve(), outside)
        self.assertEqual(list(outside.iterdir()), [])

    def test_repeat_preparation_preserves_existing_private_state(self):
        self.assert_private_preparation(legacy=True)
        credential = self.state / "credentials.fixture"
        credential.write_bytes(b"retained fixture")
        credential.chmod(0o600)
        before = credential.stat()
        self.prepare()
        self.assertEqual(credential.read_bytes(), b"retained fixture")
        self.assertEqual(credential.stat().st_ino, before.st_ino)
        self.assertEqual(stat.S_IMODE(credential.stat().st_mode), 0o600)

    def test_inherited_sgid_is_cleared_only_on_empty_owned_namespace(self):
        self.map_namespace(legacy=True)
        self.namespace.chmod(0o2777)
        self.prepare()
        self.assertEqual(stat.S_IMODE(self.namespace.stat().st_mode), 0o700)
        self.assertEqual(
            os.getxattr(self.namespace, "system.posix_acl_default"), self.acl
        )
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o755)

    def test_parent_unknown_attributes_block_hardening_without_changes(self):
        self.map_namespace(legacy=True)
        os.setxattr(self.data, "user.fixture", b"retained")
        self.assert_legacy_refused()
        self.assertEqual(os.getxattr(self.data, "user.fixture"), b"retained")

    def test_failed_mode_change_never_creates_named_state(self):
        self.map_namespace(legacy=True)
        with patch.object(runtime.os, "fchmod", return_value=None):
            self.assert_legacy_refused()

    @unittest.skipUnless(os.geteuid() == 0, "requires a root controller")
    def test_root_controller_preserves_service_identity_and_private_readability(self):
        self.root.chmod(0o755)
        self.controller.update(puid=1000, pgid=1000)
        with (
            patch.object(users, "user_id", 1000),
            patch.object(users, "group_id", 1000),
        ):
            self.assert_private_preparation(legacy=True)
        marker = self.state / "readability.fixture"
        marker.write_bytes(b"fixture")
        marker.chmod(0o600)
        os.chown(marker, 1000, 1000)
        program = (
            "from pathlib import Path; import sys; "
            "p=Path(sys.argv[1]); assert p.read_bytes()==b'fixture'; "
            "assert (p.parent/'tmp').is_dir()"
        )
        with subprocess.Popen(
            [sys.executable, "-I", "-c", program, str(marker)],
            user=1000,
            group=1000,
            extra_groups=[],
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                _stdout, stderr = process.communicate(timeout=10)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate(timeout=3)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIsNotNone(process.poll())
            with self.assertRaises(ProcessLookupError):
                os.killpg(process.pid, 0)


if __name__ == "__main__":
    unittest.main()
