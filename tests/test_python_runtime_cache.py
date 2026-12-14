"""Python cache closures bind their image ABI and their final filesystem path."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from utils.python_runtime_cache import prepare_python_payload, python_compatibility


class PythonClosureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.image = Path(temporary.name)
        self.image.chmod(0o700)
        self.interpreter = self.image / "python"
        # Hosted toolcache executables can be group-writable. Qualify an owned
        # private fixture without changing the shared interpreter or its modes.
        shutil.copyfile(Path(sys.executable).resolve(strict=True), self.interpreter)
        self.interpreter.chmod(0o755)

    def test_prepared_environment_executes_after_candidate_is_renamed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, active = root / "candidate", root / "active"
            candidate.mkdir(mode=0o700)
            subprocess.run(
                [
                    str(self.interpreter),
                    "-I",
                    "-m",
                    "venv",
                    "--without-pip",
                    "--symlinks",
                    str(candidate / "venv"),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )
            script = candidate / "venv/bin/example-command"
            script.write_text(f"#!{candidate}/venv/bin/python\nprint('example')\n")
            script.chmod(0o755)
            prepare_python_payload(candidate, active, venv_name="venv")
            candidate.rename(active)
            result = subprocess.run(
                [
                    str(active / "venv/bin/python"),
                    "-I",
                    "-c",
                    "import sys;print(sys.prefix)",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            self.assertEqual(str(active / "venv"), result.stdout.strip())
            self.assertEqual(
                f"#!{active}/venv/bin/python",
                (active / "venv/bin/example-command").read_text().splitlines()[0],
            )
            self.assertFalse((active / "venv/lib64").is_symlink())
            self.assertFalse((active / "venv/bin/python").is_symlink())

    def test_different_final_paths_are_not_the_same_python_profile(self):
        first = python_compatibility(
            self.interpreter, "/opt/example-one", builder="example-v1"
        )
        second = python_compatibility(
            self.interpreter, "/opt/example-two", builder="example-v1"
        )
        self.assertEqual(first["interpreter_sha256"], second["interpreter_sha256"])
        self.assertNotEqual(first, second)

    def test_group_writable_image_executable_is_not_qualified(self):
        self.interpreter.chmod(0o775)
        with self.assertRaisesRegex(ValueError, "protected executable"):
            python_compatibility(self.interpreter, "/opt/example", builder="example-v1")

    def test_interpreter_link_to_group_writable_image_is_not_materialized(self):
        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory)
            (candidate / "venv/bin").mkdir(parents=True)
            interpreter = candidate / "venv/bin/python"
            interpreter.symlink_to(self.interpreter)
            self.interpreter.chmod(0o775)
            with self.assertRaisesRegex(ValueError, "protected image"):
                prepare_python_payload(
                    candidate, candidate / "active", venv_name="venv"
                )
            self.assertTrue(interpreter.is_symlink())
            self.assertFalse((interpreter.parent / ".python.materialized").exists())

    def test_unexpected_directory_alias_is_not_materialized(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "venv/bin").mkdir(parents=True)
            (root / "venv/lib64").symlink_to("/usr/lib")
            with self.assertRaisesRegex(ValueError, "alias"):
                prepare_python_payload(root, root / "active", venv_name="venv")

    def test_no_program_or_user_data_is_taken_from_a_linked_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "venv").symlink_to(os.path.dirname(sys.executable))
            with self.assertRaises(ValueError):
                prepare_python_payload(root, root / "active", venv_name="venv")
