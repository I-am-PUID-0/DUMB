from dataclasses import replace
import errno
import os
import stat
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils.service_instances import Provider, ServiceInstance
from utils.shared_storage import (
    StorageError,
    StorageInventory,
    StorageLocation,
    StorageView,
)
from utils.storage_paths import CONTROLLER, Namespace
from utils.storage_diagnostics import measure


class StorageDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.src = self.base / "source"
        self.dst = self.base / "target"
        self.src.mkdir()
        self.dst.mkdir()
        self.existing = self.dst / "movie.mkv"
        self.existing.write_bytes(b"untouched")
        self.worker = Namespace(ServiceInstance(Provider.LOCAL, "radarr", "Movies"))
        self.data = StorageInventory(
            (
                StorageLocation(
                    "client",
                    "downloads",
                    "Arrivals",
                    str(self.src),
                    (StorageView(self.worker.instance, str(self.base / "missing")),),
                ),
                StorageLocation(
                    "media",
                    "library",
                    "Movies",
                    str(self.dst),
                    (StorageView(self.worker.instance, str(self.dst)),),
                ),
            )
        )

    def probe(self, namespace=CONTROLLER, active=False):
        return measure(self.data, namespace, "client", "media", allow_write=active)

    def test_read_only_and_implicit_grants_cannot_write(self):
        with (
            patch("os.write", side_effect=AssertionError),
            patch("os.mkdir", side_effect=AssertionError),
            patch("os.link", side_effect=AssertionError),
        ):
            for flag in (False, 1, "yes"):
                result = self.probe(active=flag)
                self.assertEqual(result.source.directory, "verified")
                self.assertEqual(result.destination.write, "unknown")
                self.assertTrue(result.same_device)
                self.assertTrue(result.same_mount)
                self.assertEqual(result.hardlink, "unknown")
                self.assertEqual(result.symlink, "unknown")
        self.assertNotIn(str(self.src), repr(result))

    def test_distinct_missing_blocked_and_unbound_views(self):
        observed = self.probe(self.worker)
        self.assertEqual(observed.source.directory, "missing")
        self.assertEqual(observed.destination.directory, "verified")
        self.assertIsNone(observed.same_mount)
        with self.assertRaises(StorageError):
            self.probe(Namespace(replace(self.worker.instance, key="Other")))
        self.src.rmdir()
        self.src.symlink_to(self.dst, target_is_directory=True)
        self.assertEqual(self.probe(active=True).source.directory, "blocked")
        self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_actual_probes_verify_link_contents_and_cleanup(self):
        observed = self.probe(active=True)
        self.assertTrue(observed.cleanup_complete)
        self.assertEqual(observed.source.write, "verified")
        self.assertEqual(observed.destination.readback, "verified")
        self.assertEqual(observed.hardlink, "verified")
        self.assertEqual(observed.symlink, "verified")
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(list(self.dst.iterdir()), [self.existing])
        self.assertEqual(self.existing.read_bytes(), b"untouched")

    def test_same_device_is_not_proof_of_link_support(self):
        with (
            patch("os.link", side_effect=OSError(errno.EXDEV, "unavailable")),
            patch("utils.storage_diagnostics._mount", side_effect=[1, 2]),
        ):
            observed = self.probe(active=True)
        self.assertTrue(observed.same_device)
        self.assertFalse(observed.same_mount)
        self.assertEqual(observed.hardlink, "unsupported")
        self.assertEqual(observed.symlink, "verified")
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_denied_write_and_failed_readback_do_not_imply_access(self):
        with patch("os.write", side_effect=PermissionError(errno.EACCES, "denied")):
            result = self.probe(active=True)
        self.assertEqual(result.source.write, "blocked")
        self.assertEqual(result.source.readback, "unknown")
        self.assertEqual(result.hardlink, "unknown")
        with patch("os.read", return_value=b"different"):
            result = self.probe(active=True)
        self.assertEqual(result.source.readback, "unknown")
        self.assertEqual(result.hardlink, "unknown")
        self.assertEqual(result.symlink, "unknown")
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_probe_does_not_replace_a_collision_or_remove_it_on_cleanup(self):
        collision = self.src / ".dumb-check-test0"
        collision.write_bytes(b"earlier")
        with patch("secrets.token_hex", return_value="test"):
            result = self.probe(active=True)
        self.assertEqual(result.source.write, "unknown")
        self.assertEqual(collision.read_bytes(), b"earlier")
        self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_cleanup_errors_are_visible_and_remaining_removals_continue(self):
        original = os.unlink

        def remove(name, *args, **kwargs):
            if name.endswith("-soft"):
                raise OSError(errno.EROFS, "read only")
            original(name, *args, **kwargs)

        with patch("os.unlink", side_effect=remove):
            result = self.probe(active=True)
        self.assertFalse(result.cleanup_complete)
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(len(list(self.dst.iterdir())), 2)

    def test_unidentified_new_file_does_not_report_clean(self):
        original = os.fstat

        def fail(fd):
            info = original(fd)
            if stat.S_ISREG(info.st_mode):
                raise OSError(errno.EIO, "cannot identify file")
            return info

        with patch("os.fstat", side_effect=fail):
            result = self.probe(active=True)
        self.assertFalse(result.cleanup_complete)
        self.assertEqual(result.source.write, "unknown")
        self.assertEqual(self.existing.read_bytes(), b"untouched")

    def test_failed_symlink_stat_does_not_report_clean(self):
        original = os.stat

        def fail(name, *args, **kwargs):
            if isinstance(name, str) and name.endswith("-soft"):
                raise OSError(errno.EIO, "cannot identify link")
            return original(name, *args, **kwargs)

        with patch("os.stat", side_effect=fail):
            result = self.probe(active=True)
        self.assertFalse(result.cleanup_complete)
        self.assertEqual(result.symlink, "unknown")
        self.assertEqual(self.existing.read_bytes(), b"untouched")

    def test_replaced_link_is_not_followed_or_unlinked(self):
        original = os.symlink

        def substitute(target, name, **kwargs):
            original(str(self.existing), name, **kwargs)

        with patch("os.symlink", side_effect=substitute):
            result = self.probe(active=True)
        self.assertEqual(result.symlink, "blocked")
        self.assertFalse(result.cleanup_complete)
        (replacement,) = self.dst.glob(".dumb-check-*/probe-soft")
        self.assertEqual(os.readlink(replacement), str(self.existing))
        self.assertEqual(self.existing.read_bytes(), b"untouched")
        self.assertFalse(list(self.src.iterdir()))

    def test_marker_replacement_before_cleanup_is_preserved(self):
        original = os.symlink

        def replace_marker(target, name, **kwargs):
            marker = Path(target)
            marker.rename(marker.with_name("moved"))
            marker.write_bytes(b"unrelated")
            original(target, name, **kwargs)

        with patch("os.symlink", side_effect=replace_marker):
            result = self.probe(active=True)
        self.assertEqual(result.symlink, "blocked")
        self.assertFalse(result.cleanup_complete)
        (marker,) = self.src.glob(".dumb-check-*/marker")
        self.assertEqual(marker.read_bytes(), b"unrelated")
        self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_displaced_scratch_directory_does_not_delete_replacement(self):
        original = os.symlink

        def move_directory(target, name, **kwargs):
            directory = Path(target).parent
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            directory.rename(self.src / "moved")
            directory.mkdir()
            original(target, name, **kwargs)

        with patch("os.symlink", side_effect=move_directory):
            result = self.probe(active=True)
        self.assertFalse(result.cleanup_complete)
        self.assertEqual(result.symlink, "missing")
        self.assertEqual(len(list(self.src.iterdir())), 2)
        self.assertFalse(list((self.src / "moved").iterdir()))
        self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_unprivileged_write_denial_is_scoped_to_one_location(self):
        if os.geteuid() == 0:
            self.skipTest("Requires unprivileged filesystem permissions")
        self.dst.chmod(0o500)
        try:
            result = self.probe(active=True)
        finally:
            self.dst.chmod(0o700)
        self.assertEqual(result.source.readback, "verified")
        self.assertEqual(result.destination.write, "blocked")
        self.assertEqual(result.hardlink, "unknown")
        self.assertTrue(result.cleanup_complete)
        self.assertEqual(self.existing.read_bytes(), b"untouched")
        self.assertFalse(list(self.src.iterdir()))

    def test_inherited_setgid_on_private_directory_preserves_cleanup(self):
        self.src.chmod(0o2700)
        result = self.probe(active=True)
        self.assertTrue(result.cleanup_complete)
        self.assertEqual(result.source.readback, "verified")
        self.assertEqual(list(self.src.iterdir()), [])

    def test_cleanup_is_incomplete_if_either_storage_parent_cannot_sync(self):
        sync = os.fsync
        for failed in (self.src, self.dst):
            parents = {self.src.stat().st_ino, self.dst.stat().st_ino}
            seen = set()

            def fail_sync(fd):
                info = os.fstat(fd)
                if info.st_ino in parents:
                    seen.add(info.st_ino)
                    if info.st_ino == failed.stat().st_ino:
                        raise OSError(errno.EIO, "fixture")
                return sync(fd)

            with patch("os.fsync", side_effect=fail_sync):
                result = self.probe(active=True)
            self.assertFalse(result.cleanup_complete)
            self.assertEqual(seen, parents)
            self.assertFalse(list(self.src.iterdir()))
            self.assertEqual(list(self.dst.iterdir()), [self.existing])

    def test_both_directories_are_pinned_before_the_first_write(self):
        from utils.storage_diagnostics import root_identities

        approved = root_identities([str(self.src), str(self.dst)])
        self.dst.rename(self.base / "previous")
        self.dst.mkdir()
        with (
            patch("os.mkdir", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            measure(
                self.data,
                CONTROLLER,
                "client",
                "media",
                allow_write=True,
                _approved_roots=approved,
            )
        self.assertFalse(list(self.src.iterdir()))
        self.assertFalse(list(self.dst.iterdir()))

    def test_reused_root_inode_with_changed_ctime_cannot_authorize_marker(self):
        from utils.storage_diagnostics import root_identities

        approved = root_identities([str(self.src), str(self.dst)])
        self.dst.rename(self.base / "old")
        self.dst.mkdir()
        # Simulate inode reuse in an otherwise unchanged lineage.
        replacement = self.dst.stat()
        approved[1][-1][:2] = [replacement.st_dev, replacement.st_ino]
        self.assertEqual(len(approved[1][-1]), 3)
        approved[1][-1][2] = replacement.st_ctime_ns - 1
        with self.assertRaises(ValueError):
            measure(
                self.data,
                CONTROLLER,
                "client",
                "media",
                allow_write=True,
                _approved_roots=approved,
            )

    def test_read_only_identity_ignores_content_change_but_not_root_replacement(self):
        from utils.storage_diagnostics import root_identities

        approved = root_identities([str(self.src), str(self.dst)])
        approved[0][-1][2] -= 1
        self.assertEqual(
            measure(
                self.data, CONTROLLER, "client", "media", _approved_roots=approved
            ).source.directory,
            "verified",
        )
        self.dst.rename(self.base / "prior")
        self.dst.mkdir()
        with self.assertRaises(ValueError):
            measure(self.data, CONTROLLER, "client", "media", _approved_roots=approved)
