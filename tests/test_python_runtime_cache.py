"""Python cache closures bind their image ABI and their final filesystem path."""

from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
import venv

from utils.python_runtime_cache import prepare_python_payload, python_compatibility


class PythonClosureTests(unittest.TestCase):
    def test_prepared_environment_executes_after_candidate_is_renamed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, active = root / "candidate", root / "active"
            candidate.mkdir(mode=0o700)
            venv.EnvBuilder(with_pip=False, symlinks=True).create(candidate / "venv")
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

    def test_different_final_paths_are_not_the_same_python_profile(self):
        first = python_compatibility(
            sys.executable, "/opt/example-one", builder="example-v1"
        )
        second = python_compatibility(
            sys.executable, "/opt/example-two", builder="example-v1"
        )
        self.assertEqual(first["interpreter_sha256"], second["interpreter_sha256"])
        self.assertNotEqual(first, second)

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
