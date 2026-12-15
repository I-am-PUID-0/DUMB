"""Native path isolation and exact-payload rollback contracts."""

from contextlib import nullcontext
from pathlib import Path
import platform
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import cleanuparr_installer as installer
from utils.cleanuparr_runtime import (
    CleanuparrConfigurationError,
    cleanuparr_launch_config,
    cleanuparr_paths,
)
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState


class CleanuparrNativeIsolationTests(unittest.TestCase):
    def test_container_environment_cannot_redirect_native_state_to_shared_config(self):
        launch = cleanuparr_launch_config(
            {
                "port": 11012,
                "config_dir": "/cleanuparr/usenet",
                "runtime_dir": "/opt/cleanuparr/usenet",
                "env": {"DOTNET_RUNNING_IN_CONTAINER": "true", "PORT": "9705"},
            }
        )
        self.assertEqual(launch["env"]["DOTNET_RUNNING_IN_CONTAINER"], "false")
        self.assertEqual(launch["env"]["CLEANUPARR_CONFIG_PATH"], "/cleanuparr/usenet")
        self.assertEqual(launch["env"]["PORT"], "11012")
        self.assertEqual(launch["command"], ["/opt/cleanuparr/usenet/Cleanuparr"])
        self.assertEqual(launch["env"]["BIND_ADDRESS"], "127.0.0.1")

    def test_program_state_overlap_and_shared_system_roots_are_refused(self):
        for runtime, state in (
            ("/config", "/cleanuparr/default"),
            ("/opt/app", "/opt/app/data"),
            ("/cleanuparr/data/runtime", "/cleanuparr/data"),
        ):
            with (
                self.subTest(runtime=runtime, state=state),
                self.assertRaises(CleanuparrConfigurationError),
            ):
                cleanuparr_paths({"runtime_dir": runtime, "config_dir": state})

    def test_source_selection_is_literal_official_and_commit_takes_precedence(self):
        commit = "a" * 40
        self.assertEqual(
            installer.cleanuparr_install_selector(
                {"commit_sha": commit, "branch_enabled": True, "branch": "main"}
            ),
            "commit:" + commit,
        )
        for value in (
            {"repo_owner": "unrelated"},
            {"branch_enabled": True, "branch": "main~1"},
            {"commit_sha": "abc123"},
        ):
            with (
                self.subTest(value=value),
                self.assertRaises(installer.CleanuparrInstallError),
            ):
                installer.cleanuparr_install_selector(value)


class CleanuparrInstallerTransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "state"),
        }
        self.cache = InstallCache(root=self.root / "cache")
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.enterContext(
            patch.object(installer, "install_cache_enabled", return_value=False)
        )
        transaction = __import__("utils.transactional_install", fromlist=["*"])
        self.enterContext(
            patch.object(
                transaction, "install_cache_root", return_value=self.root / "cache"
            )
        )
        self.enterContext(patch.object(installer, "_probe_candidate"))
        self.downloader = Mock()
        self.downloader.get_latest_release.return_value = ("v2.11.3", None)
        architecture = (
            "amd64" if platform.machine().lower() in {"x86_64", "amd64"} else "arm64"
        )
        filename = f"Cleanuparr-2.11.3-linux-{architecture}.zip"
        self.release = {
            "tag_name": "v2.11.3",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": filename,
                    "digest": "sha256:" + "b" * 64,
                    "browser_download_url": f"https://github.com/Cleanuparr/Cleanuparr/releases/download/v2.11.3/{filename}",
                }
            ],
        }
        self.downloader.fetch_github_release_info.return_value = (self.release, None)
        self.downloader.get_ref_commit_sha.return_value = ("a" * 40, None)
        self.downloader.download_and_extract.side_effect = self._download

    def _download(self, url, destination, **kwargs):
        destination = Path(destination)
        if url.endswith(".zip"):
            (destination / "Cleanuparr").write_bytes(b"\x7fELFfixture")
            (destination / "wwwroot").mkdir()
            (destination / "wwwroot/index.html").write_text("<html>fixture</html>")
        else:
            (destination / "LICENSE").write_text(
                "GNU GENERAL PUBLIC LICENSE\nVersion 3"
            )
            kwargs["verified_content_sha256"]("c" * 64)
        return True, None

    def _install(self, **kwargs):
        return installer.install_cleanuparr_runtime(
            self.config,
            downloader=self.downloader,
            install_state=self.state,
            cache=self.cache,
            **kwargs,
        )

    def test_release_requires_publisher_digest_before_download_or_activation(self):
        self.release["assets"][0].pop("digest")
        with self.assertRaises(installer.CleanuparrInstallError):
            self._install()
        self.downloader.download_and_extract.assert_not_called()
        self.assertFalse(Path(self.config["runtime_dir"]).exists())

    def test_failed_candidate_probe_preserves_previous_runtime_and_receipt(self):
        self._install()
        executable = Path(self.config["runtime_dir"]) / "Cleanuparr"
        before = executable.read_bytes()
        receipt = self.state.read("cleanuparr", self.config["runtime_dir"])
        with patch.object(
            installer,
            "_probe_candidate",
            side_effect=installer.CleanuparrInstallError("probe failed"),
        ):
            with self.assertRaises(installer.CleanuparrInstallError):
                self._install(force=True)
        self.assertEqual(executable.read_bytes(), before)
        self.assertEqual(
            self.state.read("cleanuparr", self.config["runtime_dir"]), receipt
        )
        self.assertFalse(list(self.root.glob(".runtime.dumb-candidate-*")))

    def test_matching_runtime_reuses_offline_and_detects_modified_program_bytes(self):
        self._install()
        self.downloader.reset_mock()
        self.assertEqual(self._install()["runtime_cache_status"], "reused")
        self.downloader.get_latest_release.assert_not_called()
        executable = Path(self.config["runtime_dir"]) / "Cleanuparr"
        executable.write_bytes(b"\x7fELFtampered")
        with self.assertRaisesRegex(
            installer.CleanuparrInstallError, "program bytes changed"
        ):
            self._install()

    def test_runtime_directory_symlink_never_authorizes_replacement(self):
        outside = self.root / "unrelated"
        outside.mkdir()
        marker = outside / "keep"
        marker.write_text("preserve")
        Path(self.config["runtime_dir"]).symlink_to(outside, target_is_directory=True)
        with self.assertRaises(installer.CleanuparrInstallError):
            self._install()
        self.assertEqual(marker.read_text(), "preserve")

    def test_deleted_moving_runtime_recovers_the_accepted_release_not_new_latest(self):
        self._install()
        shutil.rmtree(self.config["runtime_dir"])
        self.downloader.reset_mock()
        self.downloader.get_latest_release.side_effect = AssertionError(
            "Startup must not advance a moving source"
        )
        result = self._install()
        self.assertEqual(result["release_tag"], "v2.11.3")
        self.downloader.get_latest_release.assert_not_called()

    def test_deleted_runtime_restores_exact_receipt_qualified_cache_offline(self):
        with patch.object(installer, "install_cache_enabled", return_value=True):
            self._install()
            shutil.rmtree(self.config["runtime_dir"])
            self.downloader.reset_mock()
            with patch.object(installer, "_probe_candidate") as probe:
                result = self._install()
        self.assertEqual(result["runtime_cache_status"], "restored")
        self.downloader.get_latest_release.assert_not_called()
        self.downloader.download_and_extract.assert_not_called()
        probe.assert_called_once()

    def test_upstream_retag_cannot_replace_deleted_accepted_runtime_during_startup(
        self,
    ):
        self._install()
        shutil.rmtree(self.config["runtime_dir"])
        self.downloader.reset_mock()
        self.downloader.get_ref_commit_sha.return_value = ("d" * 40, None)
        with self.assertRaisesRegex(
            installer.CleanuparrInstallError, "identity changed"
        ):
            self._install()
        self.downloader.download_and_extract.assert_not_called()

    def test_changed_state_selection_before_activation_preserves_installed_runtime(
        self,
    ):
        self._install()
        binary = Path(self.config["runtime_dir"]) / "Cleanuparr"
        before = binary.read_bytes()

        def change_selection():
            self.config["config_dir"] = str(self.root / "changed-state")

        with self.assertRaisesRegex(
            installer.CleanuparrInstallError, "changed before activation"
        ):
            self._install(force=True, before_activate=change_selection)
        self.assertEqual(binary.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
