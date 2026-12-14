import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils.debian_package_inputs import (
    PackageInputError,
    copy_package,
    guard_program_path,
)


class DebianPackageInputTests(unittest.TestCase):
    def test_cache_symlink_cannot_be_copied_even_with_matching_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.write_bytes(b"package")
            link = root / "link"
            link.symlink_to(source)
            with self.assertRaises(OSError):
                copy_package(
                    link, root / "private", hashlib.sha256(b"package").hexdigest()
                )

    def test_hardlinked_cache_input_is_not_an_authority(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.write_bytes(b"package")
            (root / "alias").hardlink_to(source)
            with self.assertRaises(PackageInputError):
                copy_package(
                    source, root / "private", hashlib.sha256(b"package").hexdigest()
                )

    def test_old_program_symlink_cannot_route_repair_into_appdata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            program, data = root / "program", root / "data"
            program.mkdir()
            data.mkdir()
            (program / "lib").symlink_to(data, target_is_directory=True)
            with self.assertRaisesRegex(PackageInputError, "escapes"):
                guard_program_path(program)

    def test_same_device_nested_mount_is_rejected_before_program_walk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mount = f"1 0 1:1 / {root}/media rw - tmpfs tmpfs rw\n"
            with patch(
                "utils.debian_package_inputs.open",
                return_value=io.StringIO(mount),
                create=True,
            ):
                with self.assertRaisesRegex(PackageInputError, "nested mount"):
                    guard_program_path(root)
