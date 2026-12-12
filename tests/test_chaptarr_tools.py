"""Standalone tool provisioning must preserve existing bundles on every failure."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import install_chaptarr_tools as tools


class ChaptarrToolsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-conversion-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.prefix = self.root / "installed-tools"
        self.phar = b"synthetic PHP tool; never executed"
        self.license_path = self.root / "license-fixture.json"
        license_file = self.license_path.with_suffix("") / "example-MIT.txt"
        license_file.parent.mkdir()
        license_file.write_text("complete fixture MIT terms")
        self.license_value = {
            "format": 1,
            "packages": [
                {
                    "name": "example/dependency",
                    "version": "1.0.0",
                    "license": "MIT",
                    "license_file": license_file.name,
                    "sha256": tools._digest(license_file),
                }
            ],
        }
        self.license_path.write_text(json.dumps(self.license_value))
        self.enterContext(
            patch.object(
                tools,
                "_license_manifest",
                return_value=(self.license_path, self.license_value),
            )
        )
        self.artifacts = {
            name: (
                url,
                hashlib.sha256(
                    self.phar if name == "m4b-tool.phar" else name.encode()
                ).hexdigest(),
            )
            for name, (url, _) in tools.ARTIFACTS.items()
        }
        self.enterContext(patch.object(tools, "ARTIFACTS", self.artifacts))
        self.enterContext(patch.object(tools.platform, "system", return_value="Linux"))
        self.enterContext(
            patch.object(tools.platform, "machine", return_value="aarch64")
        )
        self.enterContext(
            patch.object(
                tools.shutil, "which", side_effect=lambda name: "/usr/bin/" + name
            )
        )
        self.real_run = tools._run
        self.runner = self.enterContext(
            patch.object(tools, "_run", side_effect=self._run)
        )

    def _run(self, command, directory, **kwargs):
        if "-r" in command:
            return ""
        if command[-1] == "--version":
            if len(command) > 2 and Path(command[1]).name == "m4b-tool":
                return "m4b-tool " + tools.M4B_BUILD_VERSION + "\n"
            executable = Path(command[0])
            generation = executable.read_text()
            return f"{executable.name} - MP4v2 {'2.0.0' if generation == 'old' else '2.1.3'}\n"
        raise AssertionError(f"Unexpected provisioning command: {command}")

    def _payload(self, prefix, generation="new"):
        (prefix / "bin").mkdir(parents=True, exist_ok=True)
        (prefix / "bin/m4b-tool").write_bytes(self.phar)
        for name in tools.MP4_TOOLS:
            (prefix / "bin" / name).write_text(generation)
        for relative, value in (
            ("licenses/mp4v2-MPL-1.1.txt", "Mozilla license fixture"),
            ("licenses/m4b-tool-MIT.txt", "MIT license fixture"),
            ("sources/m4b-tool-source.tar.gz", "source fixture"),
            ("BUILD.md", "reproduction fixture"),
        ):
            file = prefix / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(value)

    def _record(self, prefix):
        value = {
            "format": 1,
            "application": "dumb-chaptarr-conversion-tools",
            "artifacts": {name: digest for name, (_, digest) in self.artifacts.items()},
            "recipe_sha256": tools._digest(tools.__file__),
            "licenses_sha256": tools._digest(self.license_path),
            "php_time_replacement": tools._replacement_identity(),
            "files": tools._payload(prefix),
        }
        (prefix / tools.MARKER).write_text(json.dumps(value))
        return value

    def _installed(self, generation="new"):
        self._payload(self.prefix, generation)
        self._record(self.prefix)
        return self.prefix

    def _build(self, workspace, bundle, jobs):
        self.assertTrue(workspace.is_relative_to(self.root))
        self.assertEqual(2, jobs)
        self._payload(bundle)

    def _archive(self, members):
        archive = self.root / "source.tar.gz"
        with tarfile.open(archive, "w:gz") as output:
            for name, kind, data in members:
                member = tarfile.TarInfo(name)
                if kind == "file":
                    member.size = len(data)
                    output.addfile(member, io.BytesIO(data))
                else:
                    member.type = kind
                    member.linkname = "../../outside"
                    output.addfile(member)
        return archive

    def test_verified_download_checks_hash_before_source_is_used(self):
        destination = self.root / "verified"
        opener = Mock()
        opener.open.return_value = io.BytesIO(self.phar)
        with patch.object(tools, "build_opener", return_value=opener):
            tools._download(
                "https://github.com/example/release",
                destination,
                hashlib.sha256(self.phar).hexdigest(),
            )
        self.assertEqual(self.phar, destination.read_bytes())
        opener.open.assert_called_once_with(
            "https://github.com/example/release", timeout=60
        )

    def test_download_refuses_wrong_digest_and_untrusted_source(self):
        opener = Mock()
        opener.open.return_value = io.BytesIO(self.phar)
        with (
            patch.object(tools, "build_opener", return_value=opener),
            self.assertRaisesRegex(tools.ConversionToolsError, "SHA-256"),
        ):
            tools._download(
                "https://codeload.github.com/example/source",
                self.root / "wrong",
                "0" * 64,
            )
        opener.open.reset_mock()
        for url in (
            "http://github.com/source",
            "https://example.invalid/source",
            "https://github.com@evil.invalid/source",
            "https://github.com:444/source",
        ):
            with (
                self.subTest(url=url),
                patch.object(tools, "build_opener", return_value=opener),
                self.assertRaises(tools.ConversionToolsError),
            ):
                tools._download(url, self.root / "forbidden", "0" * 64)
        opener.open.assert_not_called()
        self.assertFalse((self.root / "forbidden").exists())

    def test_download_size_limit_prevents_writing_oversized_block(self):
        class Oversized(bytes):
            def __len__(self):
                return 65 * 1024**2

        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = Oversized(b"x")
        opener = Mock()
        opener.open.return_value = response
        with (
            patch.object(tools, "build_opener", return_value=opener),
            self.assertRaisesRegex(tools.ConversionToolsError, "size limit"),
        ):
            tools._download(
                "https://github.com/source", self.root / "bounded", "0" * 64
            )
        self.assertEqual(b"", (self.root / "bounded").read_bytes())

    def test_redirects_do_not_cross_to_untrusted_hosts(self):
        with self.assertRaisesRegex(tools.ConversionToolsError, "redirect"):
            tools._Redirects().redirect_request(
                Mock(), None, 302, "Found", {}, "https://example.invalid/payload"
            )

    def test_archive_extracts_only_expected_root_and_regular_payload(self):
        archive = self._archive(
            [
                ("expected/README", "file", b"source"),
                ("expected/bin/tool", "file", b"build input"),
            ]
        )
        destination = self.root / "extracted"
        tools._extract(archive, destination, "expected")
        self.assertEqual(b"source", (destination / "README").read_bytes())
        self.assertEqual(b"build input", (destination / "bin/tool").read_bytes())

    def test_archive_rejects_traversal_absolute_paths_links_and_devices(self):
        members = (
            ("expected/../outside", "file", b"malicious"),
            ("/outside", "file", b"malicious"),
            ("other/README", "file", b"malicious"),
            ("expected/link", tarfile.SYMTYPE, b""),
            ("expected/link", tarfile.LNKTYPE, b""),
            ("expected/device", tarfile.CHRTYPE, b""),
            ("expected/pipe", tarfile.FIFOTYPE, b""),
        )
        for index, member in enumerate(members):
            with (
                self.subTest(member=member),
                self.assertRaisesRegex(tools.ConversionToolsError, "Unsafe"),
            ):
                tools._extract(
                    self._archive([member]), self.root / f"rejected-{index}", "expected"
                )
        self.assertFalse((self.root / "outside").exists())

    def test_foreign_prefix_is_preserved_without_download_or_build(self):
        self.prefix.mkdir()
        (self.prefix / "operator-file").write_text("preserve")
        with (
            patch.object(tools, "_build") as build,
            patch.object(tools, "_download") as download,
            self.assertRaisesRegex(tools.ConversionToolsError, "unrecognized"),
        ):
            tools.install_bundle(self.prefix, jobs=2)
        build.assert_not_called()
        download.assert_not_called()
        self.assertEqual("preserve", (self.prefix / "operator-file").read_text())

    def test_recorded_bundle_with_extra_unrelated_files_is_not_replaced(self):
        self._installed("old")
        (self.prefix / "unrelated").write_text("preserve")
        with (
            patch.object(tools, "_build") as build,
            self.assertRaisesRegex(tools.ConversionToolsError, "Unrelated"),
        ):
            tools.install_bundle(self.prefix, jobs=2)
        build.assert_not_called()
        self.assertEqual("preserve", (self.prefix / "unrelated").read_text())

    def test_source_or_build_failure_leaves_existing_bundle_exactly_unchanged(self):
        self._installed("old")
        before = tools._payload(self.prefix)
        marker = (self.prefix / tools.MARKER).read_bytes()
        for reason in (
            "source digest rejected",
            "source extraction refused",
            "native compiler failed",
        ):
            with (
                self.subTest(reason=reason),
                patch.object(
                    tools, "_build", side_effect=tools.ConversionToolsError(reason)
                ),
                self.assertRaisesRegex(tools.ConversionToolsError, reason),
            ):
                tools.install_bundle(self.prefix, jobs=2)
            self.assertEqual(before, tools._payload(self.prefix))
            self.assertEqual(marker, (self.prefix / tools.MARKER).read_bytes())
            self.assertFalse(list(self.root.glob(".dumb-chaptarr-tools-*")))

    def test_candidate_native_validation_failure_keeps_previous_bundle(self):
        self._installed("old")
        before = tools._payload(self.prefix)

        def broken_build(workspace, bundle, jobs):
            self._payload(bundle, "old")

        with (
            patch.object(tools, "_build", side_effect=broken_build),
            self.assertRaisesRegex(tools.ConversionToolsError, "native validation"),
        ):
            tools.install_bundle(self.prefix, jobs=2)
        self.assertEqual(before, tools._payload(self.prefix))
        self.assertFalse(list(self.root.glob(".dumb-chaptarr-tools-*")))

    def test_successful_install_has_complete_hash_inventory_and_native_gate(self):
        with patch.object(tools, "_build", side_effect=self._build):
            self.assertTrue(tools.install_bundle(self.prefix, jobs=2))
        self.assertTrue(tools.bundle_ready(self.prefix))
        self.assertEqual(
            tools._payload(self.prefix), tools._manifest(self.prefix)["files"]
        )
        self.assertFalse(list(self.root.glob(".dumb-chaptarr-tools-*")))
        versions = [
            call.args[0]
            for call in self.runner.call_args_list
            if call.args[0][-1] == "--version"
        ]
        self.assertTrue(
            any(
                len(command) > 2 and Path(command[1]).name == "m4b-tool"
                for command in versions
            )
        )
        self.assertEqual(
            set(tools.MP4_TOOLS),
            {Path(command[0]).name for command in versions if len(command) == 2},
        )

    def test_activation_rename_failure_restores_previous_bundle(self):
        self._installed("old")
        before = tools._payload(self.prefix)
        original_replace = os.replace

        def fail_activation(source, destination):
            if Path(source).name == "bundle" and Path(destination) == self.prefix:
                raise OSError("simulated activation failure")
            return original_replace(source, destination)

        with (
            patch.object(tools, "_build", side_effect=self._build),
            patch.object(tools.os, "replace", side_effect=fail_activation),
            self.assertRaisesRegex(OSError, "activation failure"),
        ):
            tools.install_bundle(self.prefix, jobs=2)
        self.assertEqual(before, tools._payload(self.prefix))
        self.assertFalse(list(self.root.glob(".dumb-chaptarr-tools-*")))

    def test_postcommit_cleanup_failure_keeps_new_bundle_and_complete_backup(self):
        self._installed("old")
        before = tools._payload(self.prefix)
        remove = shutil.rmtree

        def fail_backup_cleanup(path, *args, **kwargs):
            if Path(path).name == "previous":
                raise OSError("simulated backup cleanup failure")
            return remove(path, *args, **kwargs)

        with (
            patch.object(tools, "_build", side_effect=self._build),
            patch.object(tools.shutil, "rmtree", side_effect=fail_backup_cleanup),
            self.assertRaisesRegex(OSError, "cleanup failure"),
        ):
            tools.install_bundle(self.prefix, jobs=2)
        self.assertTrue(tools.bundle_ready(self.prefix))
        self.assertEqual("new", (self.prefix / "bin/mp4info").read_text())
        backups = list(self.root.glob(".dumb-chaptarr-tools-*/previous"))
        self.assertEqual(1, len(backups))
        self.assertEqual(before, tools._payload(backups[0]))

    def test_verified_check_and_install_are_offline_and_do_not_require_build_tools(
        self,
    ):
        self._installed()
        before = {
            path: file.stat().st_mtime_ns
            for path, file in (
                (str(file.relative_to(self.prefix)), file)
                for file in self.prefix.rglob("*")
                if file.is_file()
            )
        }
        with (
            patch.object(tools, "_build", side_effect=AssertionError("no build")),
            patch.object(tools, "_download", side_effect=AssertionError("no network")),
        ):
            self.assertEqual(0, tools.main(["--prefix", str(self.prefix), "--check"]))
            self.assertFalse(tools.install_bundle(self.prefix, jobs=2))
        after = {
            str(file.relative_to(self.prefix)): file.stat().st_mtime_ns
            for file in self.prefix.rglob("*")
            if file.is_file()
        }
        self.assertEqual(before, after)

    def test_hash_tampering_recipe_drift_and_bad_native_versions_are_not_healthy(self):
        self._installed()
        self.assertTrue(tools.bundle_ready(self.prefix))
        (self.prefix / "licenses/m4b-tool-MIT.txt").write_text("tampered")
        self.assertFalse(tools.bundle_ready(self.prefix))
        self._record(self.prefix)
        value = tools._manifest(self.prefix)
        value["recipe_sha256"] = "0" * 64
        (self.prefix / tools.MARKER).write_text(json.dumps(value))
        self.assertFalse(tools.bundle_ready(self.prefix))
        self._record(self.prefix)
        (self.prefix / "bin/mp4info").write_text("old")
        self._record(self.prefix)
        self.assertFalse(tools.bundle_ready(self.prefix))

    def test_symlinks_shared_writes_and_protected_prefixes_are_refused(self):
        self._installed()
        (self.prefix / "bin/mp4info").chmod(0o666)
        self.assertFalse(tools.bundle_ready(self.prefix))
        (self.prefix / "bin/mp4info").chmod(0o644)
        (self.prefix / "bin/mp4info").unlink()
        (self.prefix / "bin/mp4info").symlink_to(self.prefix / "bin/mp4tags")
        self.assertFalse(tools.bundle_ready(self.prefix))
        for prefix in (
            "relative",
            "/",
            "/usr/local",
            "/etc/dumb/conversion",
            "/var/lib/dumb/credentials/tools",
        ):
            with (
                self.subTest(prefix=prefix),
                self.assertRaises(tools.ConversionToolsError),
            ):
                tools._safe_prefix(prefix)

    def test_missing_php_modules_or_old_runtime_prevents_candidate_acceptance(self):
        self._installed()
        with (
            patch.object(tools.shutil, "which", return_value=None),
            self.assertRaisesRegex(tools.ConversionToolsError, "PHP CLI"),
        ):
            tools._runtime_check(self.root)
        for reason in ("PHP 8.2+ required", "Missing PHP extension: mbstring"):
            with (
                self.subTest(reason=reason),
                patch.object(
                    tools, "_run", side_effect=tools.ConversionToolsError(reason)
                ),
                self.assertRaises(tools.ConversionToolsError),
            ):
                tools._runtime_check(self.root)
        self.runner.reset_mock()
        tools._runtime_check(self.root)
        command = self.runner.call_args.args[0]
        self.assertEqual("-r", command[1])
        self.assertIn("PHP_VERSION_ID < 80200", command[2])
        for module in tools.PHP_EXTENSIONS:
            self.assertIn(module, command[2])

    def test_invalid_jobs_and_architecture_fail_before_build(self):
        for jobs in (True, 0, 17, "2"):
            with (
                self.subTest(jobs=jobs),
                patch.object(tools, "_build") as build,
                self.assertRaisesRegex(tools.ConversionToolsError, "jobs"),
            ):
                tools.install_bundle(self.prefix, jobs=jobs)
            build.assert_not_called()
        with (
            patch.object(tools.platform, "machine", return_value="armv7l"),
            self.assertRaisesRegex(tools.ConversionToolsError, "amd64 and arm64"),
        ):
            tools.install_bundle(self.prefix)

    def test_nested_marker_named_file_remains_in_payload_inventory(self):
        self._installed("old")
        nested = self.prefix / "sources" / tools.MARKER
        nested.write_text("unrelated metadata")
        self.assertIn("sources/" + tools.MARKER, tools._payload(self.prefix))
        with (
            patch.object(tools, "_build") as build,
            self.assertRaisesRegex(tools.ConversionToolsError, "Unrelated"),
        ):
            tools.install_bundle(self.prefix, jobs=2)
        build.assert_not_called()

    def test_dependency_licenses_are_hash_verified_and_copied_in_full(self):
        bundle = self.root / "license-bundle"
        (bundle / "licenses").mkdir(parents=True)
        tools._copy_dependency_licenses(bundle)
        expected = bundle / "sources/chaptarr_tool_licenses/example-MIT.txt"
        self.assertEqual("complete fixture MIT terms", expected.read_text())
        self.assertEqual(
            self.license_path.read_bytes(),
            (bundle / "sources/chaptarr_tool_licenses.json").read_bytes(),
        )
        (self.license_path.with_suffix("") / "example-MIT.txt").write_text(
            "changed terms"
        )
        another = self.root / "rejected-license"
        (another / "licenses").mkdir(parents=True)
        with self.assertRaisesRegex(tools.ConversionToolsError, "license verification"):
            tools._copy_dependency_licenses(another)

    def test_phar_unpack_retains_files_on_disk_instead_of_truncating_license_stdout(
        self,
    ):
        archive = self.root / "archive.phar"
        archive.write_bytes(self.phar)
        destination = self.root / "unpacked-source"
        tools._unpack_phar(archive, destination, self.root)
        command = self.runner.call_args.args[0]
        self.assertEqual([str(archive), str(destination)], command[-2:])
        self.assertIn("file_put_contents", command[2])
        self.assertIn("$f->getContent()", command[2])
        self.assertIn("PHAR size limit", command[2])
        self.assertNotIn("echo $f->getContent()", command[2])

    def test_build_recipe_retains_sources_and_full_notices_without_build_tree(self):
        workspace = self.root / "build-workspace"
        bundle = workspace / "bundle"
        bundle.mkdir(parents=True)
        commands = []
        extracted = []
        preferred_source = (
            "<?php\n/* original GPL library header */\n" + "// source\n" * 2000
        )

        def download(url, destination, expected):
            name = Path(destination).name
            data = self.phar if name == "m4b-tool.phar" else name.encode()
            self.assertEqual(hashlib.sha256(data).hexdigest(), expected)
            self.assertEqual(self.artifacts[name][0], url)
            destination.write_bytes(data)

        def extract(archive, destination, expected_root):
            extracted.append(expected_root)
            destination.mkdir()
            filename = "COPYING" if destination.name == "mp4v2" else "LICENSE"
            (destination / filename).write_text("complete " + filename)

        def run(command, directory, **kwargs):
            commands.append(command)
            if command[:2] == ["cmake", "--install"]:
                binaries = workspace / "installed/bin"
                binaries.mkdir(parents=True)
                for name in tools.MP4_TOOLS:
                    (binaries / name).write_text("new")
            elif (
                "-r" in command
                and "new Phar" in command[command.index("-r") + 1]
                and "phar.readonly=0" not in command
            ):
                source = Path(command[-1]) / "vendor/example.php"
                source.parent.mkdir(parents=True)
                source.write_text(preferred_source)
            return ""

        with (
            patch.object(tools, "_download", side_effect=download),
            patch.object(tools, "_extract", side_effect=extract),
            patch.object(tools, "_run", side_effect=run),
        ):
            tools._build(workspace, bundle, jobs=2)
        configure = next(
            command for command in commands if command[:2] == ["cmake", "-S"]
        )
        for argument in (
            "-DBUILD_SHARED=OFF",
            "-DBUILD_UTILS=ON",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
        ):
            self.assertIn(argument, configure)
        self.assertIn(
            ["cmake", "--build", str(workspace / "build"), "--parallel", "2"], commands
        )
        self.assertEqual(
            ["mp4v2-" + tools.MP4_COMMIT, "m4b-tool-" + tools.M4B_COMMIT], extracted
        )
        self.assertEqual(
            preferred_source, (bundle / "sources/phar/vendor/example.php").read_text()
        )
        self.assertGreater(
            (bundle / "sources/phar/vendor/example.php").stat().st_size, 8192
        )
        self.assertEqual(
            "complete COPYING", (bundle / "licenses/mp4v2-MPL-1.1.txt").read_text()
        )
        self.assertEqual(
            "complete LICENSE", (bundle / "licenses/m4b-tool-MIT.txt").read_text()
        )
        self.assertTrue((bundle / "sources/install_chaptarr_tools.py").is_file())
        self.assertTrue(
            (bundle / "sources/chaptarr_tool_licenses/example-MIT.txt").is_file()
        )
        for name in self.artifacts:
            if name.endswith("-source.tar.gz"):
                self.assertEqual(
                    name.encode(), (bundle / "sources" / name).read_bytes()
                )
        self.assertFalse((bundle / "build").exists())
        self.assertFalse((bundle / "lib").exists())

    def test_command_timeout_kills_and_waits_its_entire_process_group(self):
        child = Mock(pid=12345)
        child.wait.side_effect = [subprocess.TimeoutExpired(["example"], 1), None, None]
        with (
            patch.object(tools.subprocess, "Popen", return_value=child) as popen,
            patch.object(tools.os, "killpg") as kill,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            self.real_run(["example"], self.root, timeout=1)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(subprocess.DEVNULL, popen.call_args.kwargs["stdin"])
        self.assertEqual(
            [(12345, signal.SIGTERM), (12345, signal.SIGKILL)],
            [call.args for call in kill.call_args_list],
        )
        self.assertEqual(3, child.wait.call_count)


if __name__ == "__main__":
    unittest.main()
