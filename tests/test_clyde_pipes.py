import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import clyde_pipes


class ClydePipeTests(unittest.TestCase):
    def _pipe_count(self):
        return len(os.listdir("/proc/self/fd"))

    def test_demoted_capture_keeps_stdout_stderr_separate_and_text_decoding(self):
        uid, gid = os.geteuid(), os.getegid()
        original_popen = subprocess.Popen
        events = []
        original_chown = os.fchown

        def chown(descriptor, owner, group):
            events.append("ownership")
            original_chown(descriptor, owner, group)

        def spawn(*args, **kwargs):
            self.assertEqual(events, ["ownership", "ownership"])
            self.assertNotEqual(kwargs["stdout"], kwargs["stderr"])
            self.assertEqual(os.fstat(kwargs["stdout"]).st_uid, uid or 1000)
            events.append("spawn")
            return original_popen(*args, **kwargs)

        with (
            patch.object(clyde_pipes.os, "geteuid", return_value=0),
            patch.object(clyde_pipes.os, "fchown", side_effect=chown),
            patch.object(clyde_pipes.subprocess, "Popen", side_effect=spawn),
        ):
            process = clyde_pipes.clyde_popen(
                [
                    sys.executable,
                    "-c",
                    "import sys;print('out-\\u00e9');print('err',file=sys.stderr)",
                ],
                capture_uid=uid or 1000,
                capture_gid=gid,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
            try:
                stdout, stderr = process.communicate(timeout=5)
            finally:
                process.stdout.close()
                process.stderr.close()
        self.assertEqual(stdout, "out-é\n")
        self.assertEqual(stderr, "err\n")
        self.assertEqual(process.returncode, 0)

    def test_binary_capture_and_explicit_stderr_merge_retain_standard_behavior(self):
        uid, gid = os.geteuid(), os.getegid()
        with patch.object(clyde_pipes.os, "geteuid", return_value=0):
            process = clyde_pipes.clyde_popen(
                [
                    sys.executable,
                    "-c",
                    "import sys;sys.stdout.buffer.write(b'out');sys.stdout.flush();sys.stderr.buffer.write(b'err')",
                ],
                capture_uid=uid or 1000,
                capture_gid=gid,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            try:
                stdout, stderr = process.communicate(timeout=5)
            finally:
                process.stdout.close()
        self.assertEqual(stdout, b"outerr")
        self.assertIsNone(stderr)

    def test_same_identity_and_explicit_files_use_unmodified_popen(self):
        original = Mock()
        with tempfile.TemporaryFile() as file:
            for uid, target in ((0, subprocess.PIPE), (1000, file)):
                with (
                    self.subTest(uid=uid),
                    patch.object(clyde_pipes.os, "geteuid", return_value=0),
                    patch.object(clyde_pipes.os, "pipe") as pipe,
                    patch.object(
                        clyde_pipes.subprocess, "Popen", return_value=original
                    ) as popen,
                ):
                    self.assertIs(
                        clyde_pipes.clyde_popen(
                            ["example"],
                            capture_uid=uid,
                            capture_gid=1000,
                            stdout=target,
                        ),
                        original,
                    )
                    pipe.assert_not_called()
                    popen.assert_called_once_with(["example"], stdout=target)

    def test_ownership_failure_closes_both_pipe_ends_without_spawning(self):
        before = self._pipe_count()
        with (
            patch.object(clyde_pipes.os, "geteuid", return_value=0),
            patch.object(
                clyde_pipes.os, "fchown", side_effect=PermissionError("fixture refusal")
            ),
            patch.object(clyde_pipes.subprocess, "Popen") as popen,
        ):
            with self.assertRaises(PermissionError):
                clyde_pipes.clyde_popen(
                    ["example"],
                    capture_uid=1000,
                    capture_gid=1000,
                    stdout=subprocess.PIPE,
                )
        popen.assert_not_called()
        self.assertEqual(self._pipe_count(), before)

    def test_spawn_failure_closes_all_readers_and_writers(self):
        before = self._pipe_count()
        uid, gid = os.geteuid(), os.getegid()
        with (
            patch.object(clyde_pipes.os, "geteuid", return_value=0),
            patch.object(
                clyde_pipes.subprocess,
                "Popen",
                side_effect=OSError("fixture spawn refusal"),
            ),
        ):
            with self.assertRaises(OSError):
                clyde_pipes.clyde_popen(
                    ["example"],
                    capture_uid=uid or 1000,
                    capture_gid=gid,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
        self.assertEqual(self._pipe_count(), before)

    def test_invalid_text_codec_fails_and_closes_fds_before_child_spawn(self):
        before = self._pipe_count()
        uid, gid = os.geteuid(), os.getegid()
        with (
            patch.object(clyde_pipes.os, "geteuid", return_value=0),
            patch.object(clyde_pipes.subprocess, "Popen") as popen,
        ):
            with self.assertRaises(LookupError):
                clyde_pipes.clyde_popen(
                    ["example"],
                    capture_uid=uid or 1000,
                    capture_gid=gid,
                    stdout=subprocess.PIPE,
                    encoding="example-invalid-codec",
                )
        popen.assert_not_called()
        self.assertEqual(self._pipe_count(), before)


if __name__ == "__main__":
    unittest.main()
