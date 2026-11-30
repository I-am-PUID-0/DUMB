import io
from pathlib import Path
import stat
import tempfile
import unittest
import zipfile

from scripts.extract_cli_source import extract_source


class ClydeSourceArchiveTests(unittest.TestCase):
    def archive(self, root="clyde-0.9.3", extra=None):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as source:
            for name, content in {
                f"{root}/main.py": "print('example')\n",
                f"{root}/requirements-linux.txt": "Flask\n",
                f"{root}/.gitignore": "data/\n",
                **(extra or {}),
            }.items():
                source.writestr(name, content)
        data.seek(0)
        return data

    def test_old_and_renamed_github_roots_keep_hidden_source_files(self):
        for root in ("cli_debrid-0.6.07", "clyde-0.9.3", "godver3-clyde-1df9fbe"):
            with self.subTest(root=root), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "source"
                extract_source(self.archive(root), target)
                self.assertEqual("data/\n", (target / ".gitignore").read_text())
                self.assertTrue((target / "main.py").is_file())
                self.assertFalse((target / root).exists())

    def test_invalid_archives_leave_no_destination_or_partial_source(self):
        for entry in (
            "../escape",
            "/absolute",
            "clyde-0.9.3/../escape",
            "other/main.py",
            "clyde-0.9.3/bad\\path",
        ):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "source"
                with self.assertRaises(ValueError):
                    extract_source(self.archive(extra={entry: "unsafe"}), target)
                self.assertFalse(target.exists())
                self.assertEqual([], list(Path(tmp).iterdir()))

    def test_source_symlink_and_existing_target_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "source"
            data = self.archive()
            with zipfile.ZipFile(data, "a") as source:
                link = zipfile.ZipInfo("clyde-0.9.3/link")
                link.create_system = 3
                link.external_attr = (stat.S_IFLNK | 0o777) << 16
                source.writestr(link, "../outside")
            data.seek(0)
            with self.assertRaises(ValueError):
                extract_source(data, target)
            target.mkdir()
            preserved = target / "data.db"
            preserved.write_bytes(b"existing")
            with self.assertRaises(ValueError):
                extract_source(self.archive(), target)
            self.assertEqual(b"existing", preserved.read_bytes())
