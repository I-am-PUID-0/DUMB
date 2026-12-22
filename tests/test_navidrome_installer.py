import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import navidrome_installer as installer


class NavidromeInstallerTests(unittest.TestCase):
    def setUp(self):
        native_isabs = os.path.isabs
        absolute_patcher = patch(
            "utils.navidrome_settings.os.path.isabs",
            side_effect=lambda value: str(value).startswith("/")
            or native_isabs(str(value)),
        )
        absolute_patcher.start()
        self.addCleanup(absolute_patcher.stop)
        self.digest = "sha256:" + "a" * 64
        self.asset = {
            "name": "navidrome_0.65.0_linux_amd64.tar.gz",
            "digest": self.digest,
            "browser_download_url": (
                "https://github.com/navidrome/navidrome/releases/download/"
                "v0.65.0/navidrome_0.65.0_linux_amd64.tar.gz"
            ),
        }
        self.release = {
            "tag_name": "v0.65.0",
            "draft": False,
            "prerelease": False,
            "assets": [self.asset],
        }
        self.downloader = Mock()
        self.downloader.get_latest_release.return_value = ("v0.65.0", None)
        self.downloader.fetch_github_release_info.return_value = (self.release, None)

    def test_latest_and_exact_pinned_release_resolve_official_asset_and_digest(self):
        latest = installer._resolve_release(self.downloader, "latest", "amd64")
        self.assertEqual(latest["version"], "0.65.0")
        self.assertEqual(latest["digest"], self.digest)
        self.downloader.get_latest_release.assert_called_once_with(
            "navidrome", "navidrome", nightly=False
        )

        pinned = installer._resolve_release(self.downloader, "v0.65.0", "amd64")
        self.assertEqual(pinned["release_tag"], "v0.65.0")
        self.downloader.fetch_github_release_info.assert_called_with(
            "navidrome", "navidrome", "v0.65.0"
        )

    def test_selector_rejects_branch_commit_and_nonofficial_repo(self):
        self.assertEqual("latest", installer.navidrome_install_selector({}))
        self.assertEqual(
            "v0.65.0",
            installer.navidrome_install_selector(
                {"release_version_enabled": True, "release_version": "v0.65.0"}
            ),
        )
        for config in (
            {"release_version_enabled": True, "release_version": "main"},
            {"repo_owner": "attacker"},
            {"repo_name": "fork"},
            {"branch_enabled": True},
            {"commit_sha": "a" * 40},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(installer.NavidromeInstallError),
            ):
                installer.navidrome_install_selector(config)

    def test_architecture_mapping_is_closed_to_linux_amd64_and_arm64(self):
        self.assertEqual(installer.navidrome_architecture("x86_64", "Linux"), "amd64")
        self.assertEqual(installer.navidrome_architecture("aarch64", "Linux"), "arm64")
        with self.assertRaises(installer.NavidromeInstallError):
            installer.navidrome_architecture("x86_64", "Windows")
        with self.assertRaises(installer.NavidromeInstallError):
            installer.navidrome_architecture("riscv64", "Linux")
        arm_release = {
            **self.release,
            "assets": [
                {
                    **self.asset,
                    "name": "navidrome_0.65.0_linux_arm64.tar.gz",
                    "browser_download_url": (
                        "https://github.com/navidrome/navidrome/releases/download/"
                        "v0.65.0/navidrome_0.65.0_linux_arm64.tar.gz"
                    ),
                }
            ],
        }
        self.downloader.fetch_github_release_info.return_value = (arm_release, None)
        self.assertEqual(
            "arm64",
            installer._resolve_release(self.downloader, "v0.65.0", "arm64")[
                "architecture"
            ],
        )

    def test_runtime_ready_rejects_another_architecture_and_reuses_matching_runtime(
        self,
    ):
        with tempfile.TemporaryDirectory(prefix="dumb-navidrome-arch-") as temporary:
            runtime = Path(temporary) / "runtime"
            runtime.mkdir(mode=0o700)
            runtime.chmod(0o700)
            metadata = {
                "version": "0.65.0",
                "release_tag": "v0.65.0",
                "digest": self.digest,
                "asset_name": "navidrome_0.65.0_linux_arm64.tar.gz",
                "asset_url": (
                    "https://github.com/navidrome/navidrome/releases/download/"
                    "v0.65.0/navidrome_0.65.0_linux_arm64.tar.gz"
                ),
                "repo_owner": installer.NAVIDROME_REPO_OWNER,
                "repo_name": installer.NAVIDROME_REPO_NAME,
                "architecture": "arm64",
            }
            (runtime / installer._MARKER).write_text(
                json.dumps(metadata), encoding="utf-8"
            )
            (runtime / "version.txt").write_text("0.65.0\n", encoding="utf-8")
            binary = runtime / "navidrome"
            binary.write_bytes(b"executable fixture")
            binary.chmod(0o700)

            with patch.object(
                installer, "navidrome_architecture", return_value="amd64"
            ):
                self.assertFalse(installer.navidrome_runtime_ready(runtime))
            with patch.object(
                installer, "navidrome_architecture", return_value="arm64"
            ):
                self.assertTrue(installer.navidrome_runtime_ready(runtime))

    def test_missing_digest_or_nonofficial_asset_url_fails_closed(self):
        for changes in (
            {"digest": None},
            {"digest": "sha256:bad"},
            {"browser_download_url": "https://example.test/asset.tar.gz"},
            {"name": "navidrome_0.65.0_linux_armv7.tar.gz"},
        ):
            with self.subTest(changes=changes):
                asset = {**self.asset, **changes}
                release = {**self.release, "assets": [asset]}
                self.downloader.fetch_github_release_info.return_value = (release, None)
                with self.assertRaises(installer.NavidromeInstallError):
                    installer._resolve_release(self.downloader, "v0.65.0", "amd64")

    def test_pre_release_is_not_selected_as_latest(self):
        release = {**self.release, "prerelease": True}
        self.downloader.fetch_github_release_info.return_value = (release, None)
        with self.assertRaises(installer.NavidromeInstallError):
            installer._resolve_release(self.downloader, "latest", "amd64")

    def test_candidate_binary_version_is_checked_before_activation(self):
        with tempfile.TemporaryDirectory(prefix="dumb-navidrome-binary-") as temporary:
            binary = Path(temporary) / "navidrome"
            binary.write_bytes(b"binary fixture")
            with patch(
                "utils.navidrome_installer.subprocess.run",
                return_value=Mock(returncode=0, stdout="Navidrome 0.65.0", stderr=""),
            ) as run:
                installer._verify_candidate_binary(binary, "0.65.0")
            self.assertEqual(run.call_args.args[0], [str(binary), "--version"])

            with patch(
                "utils.navidrome_installer.subprocess.run",
                return_value=Mock(returncode=0, stdout="Navidrome 0.64.0", stderr=""),
            ):
                with self.assertRaisesRegex(
                    installer.NavidromeInstallError, "different version"
                ):
                    installer._verify_candidate_binary(binary, "0.65.0")

    def test_install_passes_published_digest_to_downloader_before_extract_contract(
        self,
    ):
        with tempfile.TemporaryDirectory(prefix="dumb-navidrome-test-") as temporary:
            root = Path(temporary)
            runtime = root / "runtime"
            target = installer._resolve_release(self.downloader, "v0.65.0", "amd64")
            self.downloader.download_and_extract.return_value = (True, None)
            with (
                patch(
                    "utils.transactional_install.install_cache_root",
                    return_value=root / "cache",
                ),
                patch.object(installer, "navidrome_architecture", return_value="amd64"),
                patch.object(installer, "_verify_candidate_binary"),
                patch.object(installer, "navidrome_runtime_ready", return_value=True),
            ):
                result = installer.install_navidrome_runtime(
                    {
                        "runtime_dir": str(runtime),
                        "release_version_enabled": True,
                        "release_version": "v0.65.0",
                    },
                    downloader=self.downloader,
                    target=target,
                )
            self.assertEqual(result["digest"], self.digest)
            (
                _,
                destination,
            ) = self.downloader.download_and_extract.call_args.args
            kwargs = self.downloader.download_and_extract.call_args.kwargs
            self.assertTrue(
                Path(destination).name.startswith(".runtime.dumb-candidate-")
            )
            self.assertEqual(kwargs["expected_sha256"], self.digest)
            self.assertNotIn("zip_folder_name", kwargs)
            self.assertTrue((runtime / ".dumb-navidrome.json").is_file())


if __name__ == "__main__":
    unittest.main()
