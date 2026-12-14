"""Source selection and non-destructive SABnzbd runtime activation contracts."""

import json
from contextlib import nullcontext
from pathlib import Path
import sys
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import sabnzbd_installer as installer
from utils import sabnzbd_cache
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState


class SABnzbdInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-sab-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "data"),
        }
        self.data = Path(self.config["config_dir"])
        self.data.mkdir()
        self.sentinel = self.data / "user-state"
        self.sentinel.write_bytes(b"native queue and downloads stay unchanged")
        self.client = Mock()
        self.client.get_latest_release.return_value = ("5.1.3", None)
        self.client.fetch_github_release_info.return_value = (
            {"tag_name": "5.1.3", "draft": False, "prerelease": False},
            None,
        )
        self.client.get_ref_commit_sha.return_value = ("a" * 40, None)
        self.client.get_headers.return_value = {}
        self.client.fetch_with_retries.return_value = Mock(
            status_code=200, text='__version__ = "5.1.3"\n'
        )
        self.client.download_and_extract.side_effect = self._download
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.root / "cache",
            )
        )
        self.enterContext(patch.object(installer, "validate_sabnzbd_dependencies"))
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.cache = InstallCache(self.root / "cache")
        self.enterContext(
            patch.object(
                sabnzbd_cache, "runtime_install_state", return_value=self.state
            )
        )
        self.enterContext(
            patch.object(sabnzbd_cache, "InstallCache", return_value=self.cache)
        )
        self.enterContext(
            patch.object(
                sabnzbd_cache,
                "python_compatibility",
                return_value={"system": "Linux", "builder": "fixture-python-v1"},
            )
        )
        self.enterContext(patch.object(sabnzbd_cache, "_probe"))

    def _source(self, root, version="5.1.3"):
        root = Path(root)
        for relative in installer._SOURCE_FILES:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("source fixture\n")
        (root / "sabnzbd/version.py").write_text(f'__version__ = "{version}"\n')

    def _venv(self, root):
        root = Path(root)
        (root / ".venv/bin").mkdir(parents=True)
        (root / ".venv/pyvenv.cfg").write_text("include-system-site-packages = false\n")
        python = root / ".venv/bin/python"
        python.write_text("fixture, never executed\n")
        python.chmod(0o755)

    def _download(self, url, target, **kwargs):
        self.assertEqual(
            "https://github.com/sabnzbd/sabnzbd/archive/" + "a" * 40 + ".tar.gz",
            url,
        )
        self.assertEqual("sabnzbd-" + "a" * 40, kwargs["zip_folder_name"])
        self._source(target)
        if kwargs.get("verified_content_sha256"):
            kwargs["verified_content_sha256"]("d" * 64)
        return True, None

    def _build(self, root, env, expected):
        self.assertEqual("5.1.3", expected)
        self.assertFalse(Path(env["HOME"]).is_relative_to(self.data))
        self._venv(root)

    def _installed(self, *, kind="release", selector="latest", commit="a" * 40):
        root = Path(self.config["runtime_dir"])
        self._source(root)
        self._venv(root)
        metadata = {
            "version": "5.1.3",
            "commit_sha": commit,
            "source_kind": kind,
            "branch": selector.removeprefix("branch:") if kind == "branch" else "",
            "release_tag": "5.1.3" if kind == "release" else "",
            "install_selector": selector,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        }
        (root / installer._MARKER).write_text(json.dumps(metadata))
        return root

    def test_selection_precedence_and_official_source_validation(self):
        self.assertEqual("latest", installer.sabnzbd_install_selector({}))
        config = {
            "release_version_enabled": True,
            "release_version": "5.1.3",
            "branch_enabled": True,
            "branch": "feature/example",
        }
        self.assertEqual(
            "branch:feature/example", installer.sabnzbd_install_selector(config)
        )
        self.assertEqual(
            "commit:" + "b" * 40,
            installer.sabnzbd_install_selector({**config, "commit_sha": "B" * 40}),
        )
        for change in (
            {"commit_sha": "short"},
            {"branch_enabled": True, "branch": "main~1"},
            {"branch_enabled": True, "branch": "refs/../main"},
            {"release_version_enabled": True, "release_version": "develop"},
            {"release_version_enabled": True, "release_version": ""},
            {"repo_owner": "other"},
            {"repo_name": "other"},
        ):
            with (
                self.subTest(change=change),
                self.assertRaises(installer.SABnzbdInstallError),
            ):
                installer.sabnzbd_install_selector(change)
        self.assertEqual(
            "5.2.0RC4",
            installer.sabnzbd_install_selector(
                {"release_version_enabled": True, "release_version": "5.2.0RC4"}
            ),
        )

    def test_staged_runtime_is_validated_before_stop_and_user_data_is_untouched(self):
        callback = Mock()
        with patch.object(installer, "_build_candidate", side_effect=self._build):
            result = installer.install_sabnzbd_runtime(
                self.config, downloader=self.client, before_activate=callback
            )
        callback.assert_called_once_with()
        runtime = Path(self.config["runtime_dir"])
        self.assertTrue(installer.sabnzbd_runtime_ready(runtime))
        self.assertEqual("5.1.3", result["display_version"])
        self.assertEqual("a" * 40, result["commit_sha"])
        self.assertEqual(
            b"native queue and downloads stay unchanged", self.sentinel.read_bytes()
        )
        self.assertEqual([], list(self.root.glob(".runtime.dumb-*")))
        for license_file in ("LICENSE.txt", "GPL2.txt", "GPL3.txt"):
            self.assertTrue((runtime / license_file).is_file())

    def test_failed_build_does_not_stop_or_replace_the_existing_runtime(self):
        runtime = self._installed()
        old_marker = (runtime / installer._MARKER).read_bytes()
        callback = Mock()
        with (
            patch.object(
                installer,
                "_build_candidate",
                side_effect=installer.SABnzbdInstallError("build failed"),
            ),
            self.assertRaisesRegex(installer.SABnzbdInstallError, "build failed"),
        ):
            installer.install_sabnzbd_runtime(
                self.config,
                force=True,
                downloader=self.client,
                before_activate=callback,
            )
        callback.assert_not_called()
        self.assertEqual(old_marker, (runtime / installer._MARKER).read_bytes())
        self.assertTrue(self.sentinel.exists())
        self.assertEqual([], list(self.root.glob(".runtime.dumb-*")))

    def test_matching_branch_and_commit_startup_work_without_network(self):
        for kind, selector in (
            ("branch", "branch:develop"),
            ("commit", "commit:" + "a" * 40),
        ):
            with self.subTest(kind=kind):
                runtime = self._installed(kind=kind, selector=selector)
                config = {
                    **self.config,
                    "branch_enabled": kind == "branch",
                    "branch": "develop",
                    "commit_sha": "a" * 40 if kind == "commit" else "",
                }
                result = installer.install_sabnzbd_runtime(
                    config, downloader=self.client
                )
                self.assertEqual(selector, result["install_selector"])
                self.client.get_ref_commit_sha.assert_not_called()
                self.client.download_and_extract.assert_not_called()
                import shutil

                shutil.rmtree(runtime)

    def test_identical_version_does_not_satisfy_a_different_source_kind(self):
        runtime = self._installed(kind="branch", selector="branch:develop")
        self.assertFalse(installer.sabnzbd_runtime_matches_selection(runtime, "latest"))
        self.assertFalse(
            installer.sabnzbd_runtime_matches_selection(runtime, "commit:" + "a" * 40)
        )
        self.assertTrue(
            installer.sabnzbd_runtime_matches_selection(runtime, "branch:develop")
        )

    def test_branch_status_compares_immutable_commits_not_only_versions(self):
        self._installed(kind="branch", selector="branch:develop", commit="b" * 40)
        status = installer.sabnzbd_target_status(
            {**self.config, "branch_enabled": True, "branch": "develop"},
            downloader=self.client,
        )
        self.client.get_ref_commit_sha.assert_called_with(
            "sabnzbd", "sabnzbd", "refs/heads/develop"
        )
        self.assertFalse(status["installed"])
        self.assertEqual("develop-" + "b" * 12, status["current_version"])
        self.assertEqual("develop-" + "a" * 12, status["available_version"])

    def test_release_resolution_rejects_prerelease_latest_and_wrong_source_versions(
        self,
    ):
        self.client.fetch_github_release_info.return_value = (
            {"tag_name": "5.1.3", "prerelease": True},
            None,
        )
        with self.assertRaises(installer.SABnzbdInstallError):
            installer.sabnzbd_target_status(self.config, downloader=self.client)
        self.client.fetch_github_release_info.return_value = (
            {"tag_name": "5.1.3", "prerelease": False},
            None,
        )
        self.client.fetch_with_retries.return_value.text = '__version__ = "5.1.2"\n'
        with self.assertRaisesRegex(installer.SABnzbdInstallError, "does not match"):
            installer.sabnzbd_target_status(self.config, downloader=self.client)

    def test_unrecognized_or_symlinked_runtime_is_preserved(self):
        root = Path(self.config["runtime_dir"])
        root.mkdir()
        unrelated = root / "unrelated"
        unrelated.write_text("preserve")
        with self.assertRaisesRegex(installer.SABnzbdInstallError, "unrecognized"):
            installer.install_sabnzbd_runtime(self.config, downloader=self.client)
        self.assertEqual("preserve", unrelated.read_text())
        link = self.root / "runtime-link"
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaisesRegex(installer.SABnzbdInstallError, "symbolic link"):
            installer.install_sabnzbd_runtime(
                {**self.config, "runtime_dir": str(link)}, downloader=self.client
            )
        self.client.download_and_extract.assert_not_called()

    def test_interpreter_change_remains_recognized_but_requires_rebuilding(self):
        runtime = self._installed()
        marker = runtime / installer._MARKER
        metadata = json.loads(marker.read_text())
        metadata["python_version"] = "3.10"
        marker.write_text(json.dumps(metadata))
        self.assertTrue(installer.sabnzbd_runtime_owned(runtime))
        self.assertFalse(installer.sabnzbd_runtime_ready(runtime))

    def test_build_uses_isolated_venv_and_validates_native_decoder(self):
        root = self.root / "candidate"
        self._source(root)
        commands = []

        def run(command, cwd, env, **kwargs):
            commands.append(command)
            self.assertEqual(root, cwd)
            if command[1:3] == ["-m", "venv"]:
                self._venv(root)

        with patch.object(installer, "_run", side_effect=run):
            installer._build_candidate(root, {}, "5.1.3")
        python = str(root / ".venv/bin/python")
        self.assertEqual(sys.executable, commands[0][0])
        self.assertTrue(all(command[0] == python for command in commands[1:]))
        self.assertIn("--no-cache-dir", commands[1])
        self.assertEqual([python, "-OO", "SABnzbd.py", "--version"], commands[3])
        self.assertIn("SABCTOOLS_VERSION_REQUIRED", commands[4][-1])

    def test_timed_out_build_terminates_and_reaps_its_private_process_group(self):
        process = Mock(pid=123456)
        process.wait.side_effect = [subprocess.TimeoutExpired("build", 1), 0, 0]
        with (
            patch.object(installer.subprocess, "Popen", return_value=process) as popen,
            patch.object(installer.os, "killpg") as killpg,
            self.assertRaisesRegex(installer.SABnzbdInstallError, "timed out"),
        ):
            installer._run(["example-build"], self.root, {}, timeout=1)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(
            [(123456, signal.SIGTERM), (123456, signal.SIGKILL)],
            [call.args for call in killpg.call_args_list],
        )
        self.assertEqual(3, process.wait.call_count)

    def test_native_storage_changed_while_building_is_not_overwritten(self):
        runtime = self._installed()
        marker = (runtime / installer._MARKER).read_bytes()

        def change_native_storage():
            (self.data / "sabnzbd.ini").write_text(
                f"[misc]\ncomplete_dir = {runtime}/user-downloads\n"
            )

        with (
            patch.object(installer, "_build_candidate", side_effect=self._build),
            self.assertRaisesRegex(ValueError, "overlaps"),
        ):
            installer.install_sabnzbd_runtime(
                self.config,
                force=True,
                downloader=self.client,
                before_activate=change_native_storage,
            )
        self.assertEqual(marker, (runtime / installer._MARKER).read_bytes())
        self.assertTrue(self.sentinel.exists())

    def test_cleanup_failure_does_not_roll_back_the_new_runtime(self):
        self._installed()
        with (
            patch.object(installer, "_build_candidate", side_effect=self._build),
            patch.object(
                installer.DirectoryReleaseTransaction,
                "commit",
                side_effect=OSError("cleanup"),
            ),
            self.assertRaisesRegex(installer.SABnzbdInstallError, "runtime activated"),
        ):
            installer.install_sabnzbd_runtime(
                self.config, force=True, downloader=self.client
            )
        self.assertTrue(installer.sabnzbd_runtime_ready(self.config["runtime_dir"]))
        self.assertTrue(self.sentinel.exists())

    def test_source_version_is_parsed_without_executing_it(self):
        self.assertEqual(
            "", installer._parse_version('__version__ = __import__("os").getcwd()')
        )
        self.assertEqual("5.1.3", installer._parse_version('__version__ = "5.1.3"\n'))
        self.assertEqual("", installer._parse_version("this is not Python!"))


if __name__ == "__main__":
    unittest.main()
