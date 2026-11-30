from pathlib import Path, PurePosixPath
import tempfile
from types import SimpleNamespace
import unittest

from utils.clyde_dependencies import repair_nyaapy_lxml


class ClydeDependencyTests(unittest.TestCase):
    def package(self, root, version="0.7"):
        relative = PurePosixPath("nyaapy-0.7.dist-info/METADATA")
        path = root.joinpath(*relative.parts)
        path.parent.mkdir(exist_ok=True)
        return (
            SimpleNamespace(
                version=version, files=[relative], locate_file=lambda _: path
            ),
            path,
        )

    def test_only_known_nyaapy_cap_changes_and_repair_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            package, path = self.package(Path(tmp))
            path.write_text(
                "Name: nyaapy\nRequires-Dist: lxml (>=5.2.2,<6.0.0)\nRequires-Dist: requests\n"
            )
            self.assertTrue(repair_nyaapy_lxml(package))
            self.assertEqual(
                "Name: nyaapy\nRequires-Dist: lxml (>=5.2.2,<7.0.0)\nRequires-Dist: requests\n",
                path.read_text(),
            )
            self.assertFalse(repair_nyaapy_lxml(package))

    def test_new_versions_are_untouched_and_unknown_metadata_fails_without_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            package, path = self.package(Path(tmp))
            original = "Name: nyaapy\nRequires-Dist: lxml<5\n"
            path.write_text(original)
            with self.assertRaises(ValueError):
                repair_nyaapy_lxml(package)
            self.assertEqual(original, path.read_text())
            package.version = "0.8"
            self.assertFalse(repair_nyaapy_lxml(package))
            self.assertEqual(original, path.read_text())
