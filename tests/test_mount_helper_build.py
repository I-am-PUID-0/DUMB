"""Mount-helper dependency floors are isolated from managed checkout state."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "utils" / "build_mount_helper.sh"


class MountHelperBuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.engine = self.root / "managed engine"
        self.engine.mkdir()
        (self.engine / "go.mod").write_text("module example.invalid/mount\n")
        # Exercise the actual shell entry point without a compiler, registry
        # access or changes to a developer's Go environment.
        fake_go = self.root / "go"
        fake_go.write_text("""#!/bin/bash
set -eu
case "$*" in
    *" list -m "*) echo v1.76.1 ;;
    *" mod download "*) mkdir -p "$TMPDIR/cache/github.com/rclone/rclone@v1.76.1" ;;
    "env GOMODCACHE") echo "$TMPDIR/cache" ;;
    *" work init "*)
        test "$GOWORK" = off
        test "$2" = "$5"
        test -d "$6"
        cp "$2/go.mod" "$TMPDIR/requirements"
        touch "$2/go.work"
        ;;
    *" build "*)
        test -f "$GOWORK"
        printf '%s\\n' "$GOWORK" "$CGO_ENABLED" "$@" > "$TMPDIR/build"
        exit "$RESULT" ;;
    *) exit 90 ;;
esac
""")
        fake_go.chmod(0o700)

    def run_helper(self, component, source, result=0):
        return subprocess.run(
            ["/bin/bash", str(BUILD), component, str(source), "-o", "/example", "."],
            cwd=self.root,
            env={
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "GOWORK": "/must/not/reuse",
                "TMPDIR": str(self.root),
                "RESULT": str(result),
            },
            text=True,
            capture_output=True,
            timeout=10,
        )

    def test_managed_build_does_not_modify_upstream_even_on_failure(self):
        initial = (self.engine / "go.mod").read_bytes()
        for result in (0, 17):
            with self.subTest(result=result):
                run = self.run_helper("clyde", self.engine, result)
                self.assertEqual(run.returncode, result, run.stderr)
                work, cgo, *args = (self.root / "build").read_text().splitlines()
                self.assertEqual(cgo, "1")
                self.assertEqual(args[:3], ["-C", str(self.engine), "build"])
                self.assertFalse(Path(work).parent.exists())
                self.assertEqual((self.engine / "go.mod").read_bytes(), initial)
                self.assertEqual(list(self.engine.iterdir()), [self.engine / "go.mod"])
                requirements = (self.root / "requirements").read_text()
                self.assertIn("golang.org/x/net v0.64.0", requirements)
                self.assertIn("github.com/klauspost/compress v1.20.3", requirements)

    def test_rclone_default_is_a_concrete_release_for_the_build_cache(self):
        self.assertRegex(
            (ROOT / "Dockerfile").read_text(), r"(?m)^ARG RCLONE_TAG=\d+\.\d+\.\d+$"
        )

    def test_rclone_preserves_release_identity_and_rejects_unexpected_tags(self):
        for release in ("latest", "1.76.1", "v1.76.1"):
            run = self.run_helper("rclone", release)
            self.assertEqual(run.returncode, 0, run.stderr)
            work, cgo, *args = (self.root / "build").read_text().splitlines()
            self.assertEqual(cgo, "0")
            self.assertIn("github.com/rclone/rclone/fs.Version=v1.76.1", " ".join(args))
            self.assertFalse(Path(work).parent.exists())
        for release in ("nightly", "1.76.0", "../other", "1.76.1;exit 0"):
            self.assertNotEqual(self.run_helper("rclone", release).returncode, 0)
