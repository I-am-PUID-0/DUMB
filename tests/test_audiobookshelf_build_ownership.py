"""Fresh SQLite prebuild adoption never relaxes live/runtime cache guards."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import mock_open, patch

from utils import audiobookshelf_build_ownership as ownership
from utils import audiobookshelf_installer as installer
from utils.runtime_artifacts import normalize_candidate


class AudiobookshelfBuildOwnershipTests(unittest.TestCase):
    payload = b"\x7fELFsynthetic-sqlite-payload-only-not-executed\n"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "candidate"
        self.root.mkdir(mode=0o700)
        self.sqlite = self.root / "node_modules" / "sqlite3"
        self.sqlite.mkdir(parents=True, mode=0o755)
        self.build = self.sqlite / "build"
        self.release = self.build / "Release"
        self.binary = self.release / "node_sqlite3.node"
        self.expected_root = ownership.snapshot_candidate(self.root)

    def normal_build(self):
        self.release.mkdir(parents=True, mode=0o755)
        self.binary.write_bytes(self.payload)
        self.binary.chmod(0o664)
        return self.binary

    def fake_npm_prebuild_extraction(self):
        """Reproduce tar-fs root ownership, not Python's ownership-dropping data filter."""
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as handle:
            for name, directory in (
                ("build", True),
                ("build/Release", True),
                ("build/Release/node_sqlite3.node", False),
            ):
                entry = tarfile.TarInfo(name)
                entry.uid, entry.gid = 1001, 127
                entry.uname, entry.gname = "synthetic-builder", "synthetic-group"
                entry.mode = 0o777
                entry.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
                entry.size = 0 if directory else len(self.payload)
                handle.addfile(entry, None if directory else io.BytesIO(self.payload))
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r") as handle:
            # This archive contains only the three authored regular/dir entries
            # above. Foreign ownership is intentional regression input.
            handle.extractall(self.sqlite, filter="fully_trusted")

    def normalize(self, **options):
        ownership.normalize_sqlite_prebuild(
            self.root, expected_root=self.expected_root, **options
        )

    def assert_controller_output(self, binary_mode=0o644):
        for node, mode in (
            (self.build, 0o755),
            (self.release, 0o755),
            (self.binary, binary_mode),
        ):
            info = node.stat()
            self.assertEqual(os.geteuid(), info.st_uid)
            self.assertEqual(os.getegid(), info.st_gid)
            self.assertEqual(mode, stat.S_IMODE(info.st_mode))
        self.assertEqual(self.payload, self.binary.read_bytes())
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))

    def test_controller_owned_output_normalizes_without_changing_ownership(self):
        self.normal_build()
        with patch.object(
            ownership.os, "fchown", side_effect=AssertionError("must not chown")
        ):
            self.normalize()
        self.assert_controller_output()
        normalize_candidate(self.root, service_key="audiobookshelf")

    @unittest.skipUnless(
        os.geteuid() == 0, "root archive adoption is tested by root CI"
    )
    def test_root_adopts_real_foreign_tar_directory_and_file_ownership(self):
        self.fake_npm_prebuild_extraction()
        for node in (self.build, self.release, self.binary):
            self.assertEqual((1001, 127), (node.stat().st_uid, node.stat().st_gid))
            self.assertEqual(0o777, stat.S_IMODE(node.stat().st_mode))
        before = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, "owner is unsafe"):
            normalize_candidate(self.root, service_key="audiobookshelf")
        self.normalize()
        self.assert_controller_output(binary_mode=0o755)
        self.assertEqual(before, hashlib.sha256(self.binary.read_bytes()).hexdigest())
        normalize_candidate(self.root, service_key="audiobookshelf")

    @unittest.skipUnless(
        os.geteuid() == 0, "root archive adoption is tested by root CI"
    )
    def test_root_installer_adopts_fake_npm_tar_before_native_sqlite_probe(self):
        for relative, value in (
            ("package.json", {"name": "audiobookshelf", "version": "2.39.0"}),
            ("package-lock.json", {}),
            ("client/package.json", {"version": "2.39.0"}),
            ("client/package-lock.json", {}),
        ):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(value))
        for relative in ("dist-server/index.js", "client/dist/index.html"):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("synthetic build output")
        probes = []

        def fake_run(args, cwd, _environment, **_options):
            if args[:2] == ["npm", "ci"] and Path(cwd) == self.root:
                self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
                self.fake_npm_prebuild_extraction()
                self.assertEqual(1001, self.binary.stat().st_uid)
                self.assertEqual(127, self.binary.stat().st_gid)
                self.assertEqual(0o777, stat.S_IMODE(self.binary.stat().st_mode))
            if args[:2] == ["node", "-e"]:
                self.assert_controller_output(binary_mode=0o755)
                probes.append("sqlite probe after adoption")
            return ""

        before = hashlib.sha256(self.payload).hexdigest()
        with patch.object(installer, "_run", side_effect=fake_run):
            installer._build_candidate(self.root, {}, "2.39.0")
        self.assertEqual(["sqlite probe after adoption"], probes)
        self.assertEqual(before, hashlib.sha256(self.binary.read_bytes()).hexdigest())
        normalize_candidate(self.root, service_key="audiobookshelf")

    @unittest.skipUnless(
        os.geteuid() == 0, "root archive adoption is tested by root CI"
    )
    def test_foreign_sibling_outside_sqlite_build_remains_untouched_and_rejected(self):
        self.fake_npm_prebuild_extraction()
        sibling = self.sqlite / "unrelated-sibling"
        sibling.write_bytes(b"synthetic foreign sibling")
        os.chown(sibling, 1001, 127)
        sibling.chmod(0o777)
        before = (
            sibling.stat().st_uid,
            sibling.stat().st_gid,
            sibling.stat().st_mode,
            sibling.read_bytes(),
        )
        self.normalize()
        self.assert_controller_output(binary_mode=0o755)
        self.assertEqual(
            before,
            (
                sibling.stat().st_uid,
                sibling.stat().st_gid,
                sibling.stat().st_mode,
                sibling.read_bytes(),
            ),
        )
        with self.assertRaisesRegex(ValueError, "owner is unsafe"):
            normalize_candidate(self.root, service_key="audiobookshelf")

    def test_missing_build_is_a_noop_not_a_live_or_alternative_binding_repair(self):
        self.normalize()
        self.assertFalse(self.build.exists())

    @unittest.skipIf(os.geteuid() == 0, "nonroot refusal is tested by ordinary CI")
    def test_nonroot_refuses_foreign_uid_without_attempting_any_mutation(self):
        self.normal_build()
        info = self.binary.stat()
        original_stat = ownership.os.stat
        original_fstat = ownership.os.fstat

        def foreign(value):
            if (value.st_dev, value.st_ino) != (info.st_dev, info.st_ino):
                return value
            fields = list(value)
            fields[4], fields[5] = os.geteuid() + 1, os.getegid() + 1
            return os.stat_result(fields)

        with (
            patch.object(
                ownership.os,
                "stat",
                side_effect=lambda *args, **kwargs: foreign(
                    original_stat(*args, **kwargs)
                ),
            ),
            patch.object(
                ownership.os,
                "fstat",
                side_effect=lambda *args, **kwargs: foreign(
                    original_fstat(*args, **kwargs)
                ),
            ),
            patch.object(ownership.os, "fchown") as chown,
            patch.object(ownership.os, "fchmod") as chmod,
            self.assertRaisesRegex(ValueError, "Only the root controller"),
        ):
            self.normalize()
        chown.assert_not_called()
        chmod.assert_not_called()

    def test_candidate_identity_and_private_mode_are_required(self):
        self.normal_build()
        self.root.chmod(0o755)
        with self.assertRaises(ownership.AudiobookshelfBuildOwnershipError):
            self.normalize()
        self.root.chmod(0o700)
        old = self.parent / "original-candidate"
        self.root.rename(old)
        self.root.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.normalize()
        self.assertEqual(
            0o664,
            stat.S_IMODE((old / self.binary.relative_to(self.root)).stat().st_mode),
        )

    def test_package_ancestors_must_be_controller_protected(self):
        self.normal_build()
        self.sqlite.chmod(0o775)
        with self.assertRaisesRegex(ValueError, "package ancestors"):
            self.normalize()
        self.sqlite.chmod(0o755)
        saved = self.sqlite.with_name("saved-sqlite")
        self.sqlite.rename(saved)
        self.sqlite.symlink_to(saved, target_is_directory=True)
        with self.assertRaises(ownership.AudiobookshelfBuildOwnershipError):
            self.normalize()
        self.assertEqual(
            0o664,
            stat.S_IMODE((saved / "build/Release/node_sqlite3.node").stat().st_mode),
        )

    def test_entire_subtree_preflight_refuses_unsafe_entries_before_any_mutation(self):
        for kind in ("file-symlink", "directory-symlink", "hardlink", "fifo", "setid"):
            with self.subTest(kind=kind):
                if self.build.exists():
                    shutil.rmtree(self.build)
                self.normal_build()
                outside = self.parent / ("outside-" + kind)
                outside.write_bytes(b"synthetic outside data")
                outside.chmod(0o600)
                bad = self.release / "zz-unsafe"
                if kind == "file-symlink":
                    bad.symlink_to(outside)
                elif kind == "directory-symlink":
                    bad.symlink_to(self.parent, target_is_directory=True)
                elif kind == "hardlink":
                    os.link(outside, bad)
                elif kind == "fifo":
                    os.mkfifo(bad)
                else:
                    bad.write_text("synthetic setid")
                    bad.chmod(0o4644)
                before = (
                    outside.stat().st_uid,
                    outside.stat().st_gid,
                    outside.stat().st_mode,
                    outside.read_bytes(),
                )
                with (
                    patch.object(ownership.os, "fchown") as chown,
                    patch.object(ownership.os, "fchmod") as chmod,
                    self.assertRaises(ownership.AudiobookshelfBuildOwnershipError),
                ):
                    self.normalize()
                chown.assert_not_called()
                chmod.assert_not_called()
                self.assertEqual(
                    before,
                    (
                        outside.stat().st_uid,
                        outside.stat().st_gid,
                        outside.stat().st_mode,
                        outside.read_bytes(),
                    ),
                )
                self.assertEqual(0o664, stat.S_IMODE(self.binary.stat().st_mode))

    def test_entry_depth_and_same_device_nested_mount_bounds_precede_mutation(self):
        self.normal_build()
        for options in ({"max_entries": 2}, {"max_depth": 1}):
            with (
                self.subTest(options=options),
                patch.object(ownership.os, "fchmod") as chmod,
            ):
                with self.assertRaisesRegex(ValueError, "budget"):
                    self.normalize(**options)
                chmod.assert_not_called()
        mount = f"1 2 0:1 / {self.release} rw - ext4 /dev/example rw\n"
        with (
            patch("builtins.open", mock_open(read_data=mount)),
            patch.object(ownership.os, "fchown") as chown,
            patch.object(ownership.os, "fchmod") as chmod,
            self.assertRaises(ownership.AudiobookshelfBuildOwnershipError),
        ):
            self.normalize()
        chown.assert_not_called()
        chmod.assert_not_called()

    def test_path_replacement_after_preflight_cannot_mutate_an_outside_target(self):
        self.normal_build()
        outside = self.parent / "outside-race"
        outside.write_bytes(b"synthetic untouched outside")
        outside.chmod(0o600)
        before = (
            outside.stat().st_uid,
            outside.stat().st_gid,
            outside.stat().st_mode,
            outside.read_bytes(),
        )
        real_boundary = ownership.validate_program_boundary
        calls = []

        def replace_after_preflight(*args, **kwargs):
            result = real_boundary(*args, **kwargs)
            calls.append(1)
            if len(calls) == 2:
                self.binary.rename(self.binary.with_suffix(".original"))
                self.binary.symlink_to(outside)
            return result

        with (
            patch.object(
                ownership,
                "validate_program_boundary",
                side_effect=replace_after_preflight,
            ),
            patch.object(ownership.os, "fchown") as chown,
            patch.object(ownership.os, "fchmod") as chmod,
            self.assertRaisesRegex(ValueError, "changed during"),
        ):
            self.normalize()
        chown.assert_not_called()
        chmod.assert_not_called()
        self.assertEqual(
            before,
            (
                outside.stat().st_uid,
                outside.stat().st_gid,
                outside.stat().st_mode,
                outside.read_bytes(),
            ),
        )

    def test_fd_mutation_cannot_follow_a_replacement_symlink_after_last_check(self):
        self.normal_build()
        outside = self.parent / "outside-after-check"
        outside.write_bytes(b"synthetic immutable outside")
        outside.chmod(0o600)
        before = (
            outside.stat().st_uid,
            outside.stat().st_gid,
            outside.stat().st_mode,
            outside.read_bytes(),
        )
        outside_identity = outside.stat().st_dev, outside.stat().st_ino
        real_chmod = ownership.os.fchmod
        calls = []

        def replace_then_fd_chmod(descriptor, mode):
            if not calls:
                self.binary.rename(self.binary.with_suffix(".original"))
                self.binary.symlink_to(outside)
            calls.append(descriptor)
            current = os.fstat(descriptor)
            self.assertNotEqual(outside_identity, (current.st_dev, current.st_ino))
            real_chmod(descriptor, mode)

        with (
            patch.object(ownership.os, "fchmod", side_effect=replace_then_fd_chmod),
            self.assertRaisesRegex(ValueError, "changed during"),
        ):
            self.normalize()
        self.assertTrue(calls)
        self.assertEqual(
            before,
            (
                outside.stat().st_uid,
                outside.stat().st_gid,
                outside.stat().st_mode,
                outside.read_bytes(),
            ),
        )


if __name__ == "__main__":
    unittest.main()
