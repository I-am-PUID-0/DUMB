"""Run the image's actual bundle-install command with isolated package tools."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MARKER = "# Jellyfin FFmpeg supplies Silo's Intel media driver"


def bundle_install_command():
    source = ROOT.joinpath("Dockerfile").read_text()
    if MARKER not in source:
        raise AssertionError("The final image does not provision Silo's FFmpeg bundle.")
    before, block = source.split(MARKER, 1)
    block = block.split("# Intel OpenCL is an image dependency", 1)[0]
    run = re.search(r"^RUN .*?\\\n", block, flags=re.MULTILINE)
    if run is None:
        raise AssertionError("The bundle install RUN command is unavailable.")
    return before, block[run.end() :].replace("\\\n", " ")


class JellyfinFfmpegImageTests(unittest.TestCase):
    def exercise(self, architecture="amd64", *, failure=""):
        _, command = bundle_install_command()
        with tempfile.TemporaryDirectory(prefix="dumb-jff-image-") as temporary:
            root = Path(temporary)
            tools = root / "bin"
            tools.mkdir()
            log = root / "commands.jsonl"
            release = root / "etc" / "os-release"
            release.parent.mkdir()
            release.write_text("ID=ubuntu\nVERSION_CODENAME=resolute\n")
            for path in (
                "/etc/apt",
                "/etc/os-release",
                "/usr/lib/jellyfin-ffmpeg",
                "/var/lib/apt/lists",
            ):
                command = command.replace(path, str(root / path.lstrip("/")))
            script = "#!" + sys.executable + " -B\n" + """
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["JFF_TEST_LOG"], "a") as handle:
    handle.write(json.dumps([name, args]) + "\\n")
failure = os.environ.get("JFF_TEST_FAILURE")
if name == "dpkg":
    assert args == ["--print-architecture"]
    print(os.environ["JFF_TEST_ARCH"])
elif name == "install":
    for path in args:
        if path.startswith("/"): Path(path).mkdir(parents=True, exist_ok=True)
elif name == "curl":
    if failure == "key": sys.exit(23)
    target = Path(args[args.index("-o") + 1])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("fixture signing key")
elif name == "gpg":
    Path(args[args.index("-o") + 1]).write_bytes(b"fixture binary keyring")
elif name == "apt-get":
    if args[-1] == "update" and failure == "update": sys.exit(42)
    if "install" in args:
        if failure == "install": sys.exit(43)
        bundle = Path(os.environ["JFF_TEST_BUNDLE"])
        bundle.mkdir(parents=True)
        for binary in ("ffmpeg", "ffprobe"):
            (bundle / binary).symlink_to(Path(os.environ["JFF_TEST_TOOLS"]) / binary)
        if failure != "driver":
            driver = bundle / "lib/dri/iHD_drv_video.so"
            driver.parent.mkdir(parents=True)
            driver.write_bytes(b"fixture driver")
elif name in ("ffmpeg", "ffprobe"):
    if name == "ffprobe" and failure == "ffprobe": sys.exit(44)
    assert args == ["-version"]
    print(name + " version fixture-Jellyfin")
"""
            for name in (
                "dpkg",
                "install",
                "curl",
                "gpg",
                "chmod",
                "apt-get",
                "ffmpeg",
                "ffprobe",
                "dpkg-query",
                "rm",
            ):
                target = tools / name
                target.write_text(script)
                target.chmod(0o755)
            environment = dict(os.environ)
            environment.update(
                PATH=str(tools),
                JFF_TEST_LOG=str(log),
                JFF_TEST_ARCH=architecture,
                JFF_TEST_FAILURE=failure,
                JFF_TEST_TOOLS=str(tools),
                JFF_TEST_BUNDLE=str(root / "usr/lib/jellyfin-ffmpeg"),
                TARGETARCH="arm64" if architecture == "amd64" else "amd64",
            )
            result = subprocess.run(
                ["/bin/sh", "-c", command],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
                umask=0o022,
            )
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            feed = root / "etc/apt/sources.list.d/jellyfin.sources"
            return result, rows, feed.read_text() if feed.exists() else ""

    def test_amd64_installs_only_bundle_using_signed_os_repository(self):
        result, rows, feed = self.exercise()
        self.assertEqual(result.returncode, 0, result.stderr)
        installs = [
            args for name, args in rows if name == "apt-get" and "install" in args
        ]
        self.assertEqual(len(installs), 1)
        self.assertIn("jellyfin-ffmpeg8", installs[0])
        self.assertIn("--no-install-recommends", installs[0])
        self.assertIn("--no-remove", installs[0])
        self.assertFalse(
            {"jellyfin", "jellyfin-server", "jellyfin-web"}.intersection(installs[0])
        )
        self.assertIn("URIs: https://repo.jellyfin.org/ubuntu\n", feed)
        self.assertIn("Suites: resolute\n", feed)
        self.assertIn("Architectures: amd64\n", feed)
        self.assertRegex(feed, r"Signed-By: /.+/etc/apt/keyrings/jellyfin\.asc\n")
        key_fetch = next(args for name, args in rows if name == "curl")
        self.assertIn("https://repo.jellyfin.org/jellyfin_team.gpg.key", key_fetch)
        # The final image purges GnuPG; APT reads the retained armored key itself.
        self.assertFalse(any(name == "gpg" for name, _ in rows))
        self.assertTrue(any(name == "ffmpeg" for name, _ in rows))
        self.assertTrue(any(name == "ffprobe" for name, _ in rows))

    def test_arm64_skips_bundle_and_repository_work(self):
        result, rows, feed = self.exercise("arm64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(rows, [["dpkg", ["--print-architecture"]]])
        self.assertEqual(feed, "")

    def test_key_or_repository_failure_prevents_package_installation(self):
        for failure, status in (("key", 23), ("update", 42)):
            with self.subTest(failure=failure):
                result, rows, _ = self.exercise(failure=failure)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertFalse(
                    any(name == "apt-get" and "install" in args for name, args in rows)
                )

    def test_package_or_native_probe_failure_prevents_success(self):
        for failure, status in (("install", 43), ("ffprobe", 44), ("driver", 1)):
            with self.subTest(failure=failure):
                result, rows, _ = self.exercise(failure=failure)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertFalse(any(name == "dpkg-query" for name, _ in rows))

    def test_bundle_belongs_to_final_stage_without_global_tool_replacement(self):
        before, command = bundle_install_command()
        self.assertEqual(
            before.rsplit("FROM ", 1)[1].splitlines()[0], "base AS final-stage"
        )
        self.assertNotIn("jellyfin-ffmpeg8", before)
        self.assertNotIn("/usr/bin/ffmpeg", command)
        self.assertNotIn("/usr/local/bin/ffmpeg", command)


if __name__ == "__main__":
    unittest.main()
