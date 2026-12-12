"""The Git gate preserves failures and cannot reuse the controller's mounts."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / ".devcontainer" / "verify.sh"
RUNTIME_PATHS = ("/config", "/data", "/log", "/healthcheck", "/mnt/debrid")


def identity(path):
    value = Path(path).stat()
    return [value.st_dev, value.st_ino]


class VerificationLauncherTests(unittest.TestCase):
    def test_internal_mode_refuses_original_namespace_without_changing_mounts(self):
        paths = [path for path in (*RUNTIME_PATHS, "/tmp") if Path(path).exists()]
        before = {path: identity(path) for path in paths}
        result = subprocess.run(
            ["bash", str(LAUNCHER), "--namespace", "invalid-original-namespace"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 64, result.stdout + result.stderr)
        self.assertIn("requires a new PID namespace", result.stderr)
        self.assertEqual(before, {path: identity(path) for path in paths})

    @unittest.skipIf(os.geteuid() == 0, "The fallback applies to unprivileged users")
    def test_nonroot_runs_raw_gate_and_preserves_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "arguments.json"
            make = root / "make"
            make.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['VERIFY_ARGUMENTS']).write_text(\n"
                "    json.dumps({'arguments': sys.argv[1:], 'cwd': os.getcwd()}))\n"
                "sys.exit(23)\n"
            )
            make.chmod(0o755)
            result = subprocess.run(
                ["bash", str(LAUNCHER)],
                env={
                    **os.environ,
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "VERIFY_ARGUMENTS": str(output),
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
            self.assertEqual(
                json.loads(output.read_text()),
                {"arguments": ["verify-checks"], "cwd": str(ROOT)},
            )

    @unittest.skipUnless(os.geteuid() == 0, "Requires devcontainer mount privileges")
    def test_root_isolates_runtime_source_and_children_and_preserves_failure(self):
        self._root_contract(cancel=False)

    @unittest.skipUnless(os.geteuid() == 0, "Requires devcontainer mount privileges")
    def test_root_cancellation_is_prompt_and_reaps_all_descendants(self):
        self._root_contract(cancel=True)

    def _root_identity(self):
        required = (
            Path("/.dockerenv"),
            Path("/venv/bin/python"),
            Path("/opt/poetry/bin/poetry"),
            *(Path(path) for path in RUNTIME_PATHS),
            Path("/api"),
            Path("/utils"),
            Path("/main.py"),
        )
        if not all(path.exists() for path in required):
            self.skipTest("Requires the DUMB development container")
        if not shutil.which("unshare") or not shutil.which("setpriv"):
            self.skipTest("Namespace tools are unavailable")
        probe = subprocess.run(
            ["unshare", "--mount", "--propagation", "private", "--", "true"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if probe.returncode:
            self.skipTest("This container has no mount-namespace capability")
        owner = ROOT.stat()
        if not owner.st_uid or not owner.st_gid:
            self.skipTest("The checkout has no non-root development identity")
        return owner

    def _root_contract(self, *, cancel):
        owner = self._root_identity()
        before = {path: identity(path) for path in (*RUNTIME_PATHS, "/tmp")}
        source_before = {
            path: identity(path) for path in ("/api", "/utils", "/main.py")
        }
        original_namespace = os.readlink("/proc/self/ns/mnt")
        with tempfile.TemporaryDirectory(
            prefix="dumb-verification-contract-", dir="/var/tmp"
        ) as directory:
            root = Path(directory)
            root.chmod(0o711)
            binary = root / "bin"
            binary.mkdir(mode=0o755)
            output = root / "output"
            output.mkdir(mode=0o700)
            os.chown(output, owner.st_uid, owner.st_gid)
            result_file = output / "result.json"
            make = binary / "make"
            make.write_text(
                f"#!{sys.executable}\n"
                "import json, os, stat, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "def identity(path):\n"
                "    value = Path(path).stat()\n"
                "    return [value.st_dev, value.st_ino]\n"
                "original = json.loads(os.environ['VERIFY_ORIGINAL_MOUNTS'])\n"
                "namespace = os.readlink('/proc/self/ns/mnt')\n"
                "assert namespace != os.environ['VERIFY_ORIGINAL_NAMESPACE']\n"
                "assert os.geteuid() > 0 and os.getegid() > 0\n"
                "assert all(identity(path) != value for path, value in original.items())\n"
                "assert Path('/tmp').stat().st_uid == 0\n"
                "assert stat.S_IMODE(Path('/tmp').stat().st_mode) == 0o1777\n"
                "space = os.statvfs('/tmp')\n"
                "assert space.f_bavail * space.f_frsize >= 4 * 1024**3\n"
                "assert os.getppid() > 0\n"
                "assert all(os.environ[name] == '/tmp' for name in ('TMPDIR', 'TMP', 'TEMP'))\n"
                "mask = os.umask(0o022)\n"
                "assert mask == 0o022\n"
                "repo = Path.cwd()\n"
                "for source in ('api', 'utils', 'main.py'):\n"
                "    target = Path('/') / source\n"
                "    assert identity(target) == identity(repo / source)\n"
                "    assert os.statvfs(target).f_flag & os.ST_RDONLY\n"
                "for path in original:\n"
                "    if path != '/tmp':\n"
                "        marker = Path(path) / 'verification-contract'\n"
                "        marker.write_text('private verification state')\n"
                "        marker.unlink()\n"
                "home = Path(os.environ['HOME'])\n"
                "assert stat.S_IMODE(home.parent.stat().st_mode) == 0o711\n"
                "assert stat.S_IMODE(home.stat().st_mode) == 0o700\n"
                "for variable in ('XDG_CACHE_HOME', 'POETRY_CACHE_DIR',\n"
                "                 'PRE_COMMIT_HOME', 'RUFF_CACHE_DIR',\n"
                "                 'BLACK_CACHE_DIR', 'PYTHONPYCACHEPREFIX'):\n"
                "    assert Path(os.environ[variable]).is_relative_to(home.parent)\n"
                "subprocess.Popen(['sleep', '60'])\n"
                "Path(os.environ['VERIFY_RESULT']).write_text(json.dumps({\n"
                "    'arguments': sys.argv[1:], 'uid': os.geteuid(),\n"
                "    'gid': os.getegid(), 'pid_namespace': os.readlink('/proc/self/ns/pid')}))\n"
                "if os.environ.get('VERIFY_CANCEL_CONTRACT') == '1':\n"
                "    time.sleep(60)\n"
                "sys.exit(23)\n"
            )
            make.chmod(0o755)
            environment = {
                **os.environ,
                "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
                "VERIFY_ORIGINAL_MOUNTS": json.dumps(before),
                "VERIFY_ORIGINAL_NAMESPACE": original_namespace,
                "VERIFY_RESULT": str(result_file),
                "VERIFY_CANCEL_CONTRACT": "1" if cancel else "0",
            }
            if cancel:
                process = subprocess.Popen(
                    ["bash", str(LAUNCHER)],
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 10
                    while (
                        not result_file.exists()
                        and process.poll() is None
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.01)
                    self.assertTrue(result_file.exists(), "Gate never became ready")
                    started = time.monotonic()
                    process.terminate()
                    stdout, stderr = process.communicate(timeout=3)
                    self.assertLess(time.monotonic() - started, 3)
                    self.assertIn(
                        process.returncode, (-signal.SIGTERM, 143), stdout + stderr
                    )
                finally:
                    # Only this test's explicitly created process group is ours.
                    # Clean it even if a broken launcher leaves its namespace alive.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate(timeout=5)
            else:
                result = subprocess.run(
                    ["bash", str(LAUNCHER)],
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
            receipt = json.loads(result_file.read_text())
            self.assertEqual(receipt["arguments"], ["verify-checks"])
            self.assertEqual(
                (receipt["uid"], receipt["gid"]), (owner.st_uid, owner.st_gid)
            )
            self.assertNotEqual(
                receipt["pid_namespace"], os.readlink("/proc/self/ns/pid")
            )
            surviving = []
            for process in Path("/proc").glob("[0-9]*/ns/pid"):
                try:
                    if os.readlink(process) == receipt["pid_namespace"]:
                        surviving.append(str(process))
                except (FileNotFoundError, PermissionError):
                    continue
            self.assertEqual(surviving, [], "Verification descendants survived")
        self.assertEqual(before, {path: identity(path) for path in before})
        self.assertEqual(
            source_before, {path: identity(path) for path in source_before}
        )
        self.assertEqual(os.readlink("/proc/self/ns/mnt"), original_namespace)

    @unittest.skipUnless(os.geteuid() == 0, "Requires devcontainer mount privileges")
    def test_root_hook_preserves_push_input_and_stashes_only_inside_isolation(self):
        self._root_hook_contract(cancel=False)

    @unittest.skipUnless(os.geteuid() == 0, "Requires devcontainer mount privileges")
    def test_root_hook_cancellation_restores_unstaged_changes_and_retains_patch(self):
        self._root_hook_contract(cancel=True)

    def _root_hook_contract(self, *, cancel):
        owner = self._root_identity()
        before = {
            path: identity(path)
            for path in (*RUNTIME_PATHS, "/tmp", "/api", "/utils", "/main.py")
        }
        original_namespace = os.readlink("/proc/self/ns/mnt")
        with tempfile.TemporaryDirectory(
            prefix="dumb-hook-contract-", dir="/var/tmp"
        ) as directory:
            root = Path(directory)
            root.chmod(0o711)
            fixture = root / "repo"
            fixture.mkdir(mode=0o755)
            (fixture / ".devcontainer").mkdir()
            launcher = fixture / ".devcontainer" / "verify.sh"
            shutil.copyfile(LAUNCHER, launcher)
            for name in ("api", "utils"):
                (fixture / name).mkdir()
                (fixture / name / ".keep").write_text("fixture source\n")
            (fixture / "main.py").write_text("# fixture source\n")
            head_contents = "HEAD version must be visible to the hook\n"
            unstaged_contents = "Unstaged local repair must be restored\n"
            makefile = fixture / "Makefile"
            makefile.write_text(head_contents)
            result_file = root / "receipt.json"
            probe = root / "probe.py"
            probe.write_text(
                "import json, os, subprocess, time\n"
                "from pathlib import Path\n"
                "if os.environ.get('VERIFY_CANCEL_CONTRACT') == '1':\n"
                "    subprocess.Popen(['sleep', '60'])\n"
                "Path(os.environ['VERIFY_HOOK_RECEIPT']).write_text(json.dumps({\n"
                "    'uid': os.geteuid(), 'makefile': Path('Makefile').read_text(),\n"
                "    'namespace': os.readlink('/proc/self/ns/mnt'),\n"
                "    'pid_namespace': os.readlink('/proc/self/ns/pid'),\n"
                "    'remote': os.environ.get('PRE_COMMIT_REMOTE_NAME'),\n"
                "    'from_ref': os.environ.get('PRE_COMMIT_FROM_REF'),\n"
                "    'to_ref': os.environ.get('PRE_COMMIT_TO_REF')}))\n"
                "if os.environ.get('VERIFY_CANCEL_CONTRACT') == '1':\n"
                "    time.sleep(60)\n"
            )
            (fixture / ".pre-commit-config.yaml").write_text(
                "repos:\n"
                "  - repo: local\n"
                "    hooks:\n"
                "      - id: verification-contract\n"
                "        name: Verification hook contract\n"
                f"        entry: {sys.executable} {probe}\n"
                "        language: system\n"
                "        pass_filenames: false\n"
                "        always_run: true\n"
                "        stages: [pre-push]\n"
            )

            def git(*arguments):
                return subprocess.run(
                    ["git", "-C", str(fixture), *arguments],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).stdout.strip()

            git("init", "-q")
            git("add", ".")
            # Disposable fixture identity only; never alter the real repository
            # or its configured maintainer identity.
            commit_identity = (
                "-c",
                "user.name=Verification fixture",
                "-c",
                "user.email=verification@example.invalid",
            )
            git(*commit_identity, "commit", "-qm", "Initial fixture")
            remote_sha = git("rev-parse", "HEAD")
            (fixture / "tracked.txt").write_text("new committed content\n")
            git("add", "tracked.txt")
            git(*commit_identity, "commit", "-qm", "Fixture update")
            local_sha = git("rev-parse", "HEAD")
            makefile.write_text(unstaged_contents)
            # Its parent remains searchable but only the fixture user may write
            # the receipt or repository during pre-commit's stash/restore cycle.
            receipt_directory = root / "output"
            receipt_directory.mkdir(mode=0o700)
            result_file = receipt_directory / "receipt.json"
            for path in (fixture, *fixture.rglob("*"), receipt_directory):
                os.chown(path, owner.st_uid, owner.st_gid)
            command = [
                "bash",
                str(launcher),
                "--hook",
                "pre-push",
                "origin",
                "https://example.invalid/fixture.git",
            ]
            push_input = (
                f"refs/heads/fixture {local_sha} refs/heads/fixture {remote_sha}\n"
            )
            environment = {
                **os.environ,
                "VERIFY_HOOK_RECEIPT": str(result_file),
                "VERIFY_CANCEL_CONTRACT": "1" if cancel else "0",
            }
            if cancel:
                process = subprocess.Popen(
                    command,
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                try:
                    process.stdin.write(push_input)
                    process.stdin.close()
                    process.stdin = None
                    deadline = time.monotonic() + 10
                    while (
                        not result_file.exists()
                        and process.poll() is None
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.01)
                    self.assertTrue(result_file.exists(), "Hook never became ready")
                    process.terminate()
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertIn(
                        process.returncode, (-signal.SIGTERM, 143), stdout + stderr
                    )
                    self.assertIn("Restored changes from", stdout + stderr)
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate(timeout=5)
            else:
                result = subprocess.run(
                    command,
                    input=push_input,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            receipt = json.loads(result_file.read_text())
            self.assertEqual(receipt["uid"], owner.st_uid)
            self.assertNotEqual(receipt["namespace"], original_namespace)
            self.assertEqual(receipt["makefile"], head_contents)
            self.assertEqual(receipt["remote"], "origin")
            self.assertEqual(receipt["from_ref"], remote_sha)
            self.assertEqual(receipt["to_ref"], local_sha)
            self.assertEqual(makefile.read_text(), unstaged_contents)
            self.assertFalse((fixture / ".git" / "index.lock").exists())
            recovery = fixture / ".git" / "dumb-precommit"
            self.assertEqual(recovery.stat().st_mode & 0o777, 0o700)
            self.assertEqual(recovery.stat().st_uid, owner.st_uid)
            patches = list(recovery.glob("patch*"))
            self.assertTrue(patches, "Unstaged recovery patch was discarded")
            self.assertIn(unstaged_contents.encode(), patches[0].read_bytes())
            for process_namespace in Path("/proc").glob("[0-9]*/ns/pid"):
                try:
                    self.assertNotEqual(
                        os.readlink(process_namespace), receipt["pid_namespace"]
                    )
                except (FileNotFoundError, PermissionError):
                    continue
        self.assertEqual(before, {path: identity(path) for path in before})
        self.assertEqual(os.readlink("/proc/self/ns/mnt"), original_namespace)


if __name__ == "__main__":
    unittest.main()
