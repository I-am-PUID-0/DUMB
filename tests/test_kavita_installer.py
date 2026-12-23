import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import kavita_installer as installer


class KavitaInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-kavita-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "data_dir": str(self.root / "data"),
            "port": 5000,
            "release_version_enabled": True,
            "release_version": "v0.9.2",
        }
        self.digest = "sha256:" + "a" * 64
        self.asset = {
            "name": "kavita-linux-x64.tar.gz",
            "digest": self.digest,
            "browser_download_url": (
                "https://github.com/Kareadita/Kavita/releases/download/"
                "v0.9.2/kavita-linux-x64.tar.gz"
            ),
        }
        self.release = {
            "tag_name": "v0.9.2",
            "draft": False,
            "prerelease": False,
            "assets": [self.asset],
        }
        self.downloader = Mock()
        self.downloader.get_latest_release.return_value = ("v0.9.2", None)
        self.downloader.fetch_github_release_info.return_value = (self.release, None)

    def test_release_selector_accepts_latest_and_stable_tags_only(self):
        self.assertEqual(installer.kavita_install_selector({}), "latest")
        self.assertEqual(installer.kavita_install_selector(self.config), "v0.9.2")
        for value in ("main", "v0.9.1.4", "v0.9.2-beta", "v0.9.2+local"):
            with (
                self.subTest(value=value),
                self.assertRaises(installer.KavitaInstallError),
            ):
                installer.kavita_install_selector(
                    {"release_version_enabled": True, "release_version": value}
                )

    def test_selector_rejects_nonofficial_repositories_and_source_pins(self):
        for config in (
            {"repo_owner": "attacker"},
            {"repo_name": "fork"},
            {"branch_enabled": True},
            {"commit_sha": "a" * 40},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(installer.KavitaInstallError),
            ):
                installer.kavita_install_selector(config)

    def test_supported_release_resolves_exact_official_asset_and_digest(self):
        target = installer._resolve_release(self.downloader, "v0.9.2", "x64")
        self.assertEqual(target["version"], "0.9.2")
        self.assertEqual(target["release_tag"], "v0.9.2")
        self.assertEqual(target["digest"], self.digest)
        self.assertEqual(target["asset_name"], "kavita-linux-x64.tar.gz")

        arm_release = {
            **self.release,
            "assets": [
                {
                    **self.asset,
                    "name": "kavita-linux-arm64.tar.gz",
                    "browser_download_url": (
                        "https://github.com/Kareadita/Kavita/releases/download/"
                        "v0.9.2/kavita-linux-arm64.tar.gz"
                    ),
                }
            ],
        }
        self.downloader.fetch_github_release_info.return_value = (arm_release, None)
        self.assertEqual(
            installer._resolve_release(self.downloader, "v0.9.2", "arm64")[
                "architecture"
            ],
            "arm64",
        )

    def test_architecture_support_is_limited_to_linux_amd64_and_arm64(self):
        self.assertEqual(installer.kavita_architecture("x86_64", "Linux"), ("x64", 62))
        self.assertEqual(
            installer.kavita_architecture("aarch64", "Linux"), ("arm64", 183)
        )
        for machine, system in (("x86_64", "Windows"), ("riscv64", "Linux")):
            with (
                self.subTest(machine=machine, system=system),
                self.assertRaises(installer.KavitaInstallError),
            ):
                installer.kavita_architecture(machine, system)

    def test_existing_data_directory_must_be_private(self):
        if os.name != "posix":
            self.skipTest("Kavita data permissions are enforced on POSIX hosts")
        data_dir = Path(self.config["data_dir"])
        data_dir.mkdir(mode=0o700)
        data_dir.chmod(0o755)

        with self.assertRaisesRegex(
            installer.KavitaInstallError, "accessible to group"
        ):
            installer._safe_data_dir(self.config)

    def test_new_data_directory_is_created_with_private_permissions(self):
        if os.name != "posix":
            self.skipTest("Kavita data permissions are enforced on POSIX hosts")

        data_dir = installer._safe_data_dir(self.config)

        self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)

    def test_release_fails_closed_for_missing_digest_forged_url_and_prerelease(self):
        for changes in (
            {"digest": None},
            {"digest": "sha256:bad"},
            {"browser_download_url": "https://example.test/asset.tar.gz"},
        ):
            with self.subTest(changes=changes):
                self.downloader.fetch_github_release_info.return_value = (
                    {**self.release, "assets": [{**self.asset, **changes}]},
                    None,
                )
                with self.assertRaises(installer.KavitaInstallError):
                    installer._resolve_release(self.downloader, "v0.9.2", "x64")

        self.downloader.fetch_github_release_info.return_value = (
            {**self.release, "prerelease": True},
            None,
        )
        with self.assertRaises(installer.KavitaInstallError):
            installer._resolve_release(self.downloader, "v0.9.2", "x64")

    def test_elf_machine_check_rejects_wrong_architecture_and_non_elf_files(self):
        if os.name == "nt":
            self.skipTest(
                "the candidate preparation contract requires Linux symbolic links"
            )
        binary = self.root / "Kavita"
        header = bytearray(20)
        header[:6] = b"\x7fELF\x02\x01"
        header[18:20] = (62).to_bytes(2, "little")
        binary.write_bytes(header)
        self.assertEqual(installer._read_elf_machine(binary), 62)

        candidate = self.root / "candidate"
        candidate.mkdir()
        (candidate / "Kavita").write_bytes(header)
        (candidate / "appsettings-init.json").write_text(
            json.dumps({"TokenKey": "private-token", "Port": 5000, "BaseUrl": "/"})
        )
        (candidate / "wwwroot").mkdir()
        (candidate / "wwwroot" / "index.html").write_text("<html></html>")
        (candidate / "LICENSE.txt").write_text("license")
        data_dir = self.root / "data"
        data_dir.mkdir()
        with self.assertRaises(installer.KavitaInstallError):
            installer._prepare_candidate(candidate, data_dir, 5000, "arm64")

        binary.write_bytes(b"not an ELF executable")
        with self.assertRaises(ValueError):
            installer._read_elf_machine(binary)

    def test_install_requests_checksum_verification_before_activation(self):
        if os.name == "nt":
            self.skipTest("the managed Kavita runtime requires Linux symbolic links")

        target = installer._resolve_release(self.downloader, "v0.9.2", "x64")

        def download_and_extract(
            url, destination, zip_folder_name=None, expected_sha256=None
        ):
            self.assertEqual(zip_folder_name, "Kavita")
            candidate = Path(destination)
            binary = candidate / "Kavita"
            header = bytearray(20)
            header[:6] = b"\x7fELF\x02\x01"
            header[18:20] = (62).to_bytes(2, "little")
            binary.write_bytes(header)
            (candidate / "wwwroot").mkdir()
            (candidate / "wwwroot" / "index.html").write_text(
                '<html><head><base href="/"></head></html>'
            )
            (candidate / "LICENSE.txt").write_text("license")
            (candidate / "appsettings-init.json").write_text(
                json.dumps({"TokenKey": "private-token", "Port": 5000, "BaseUrl": "/"})
            )
            return True, None

        self.downloader.download_and_extract.side_effect = download_and_extract
        # The synthetic ELF must match the simulated host through readiness checks.
        self.enterContext(
            patch.object(installer, "kavita_architecture", return_value=("x64", 62))
        )
        with (
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.root / "cache",
            ),
        ):
            result = installer.install_kavita_runtime(
                self.config, downloader=self.downloader, target=target
            )

        self.assertEqual(result["digest"], self.digest)
        kwargs = self.downloader.download_and_extract.call_args.kwargs
        self.assertEqual(kwargs["expected_sha256"], self.digest)
        self.assertEqual(kwargs["zip_folder_name"], "Kavita")
        runtime = Path(self.config["runtime_dir"])
        self.assertTrue(
            installer.kavita_runtime_ready(runtime, self.config["data_dir"])
        )
        if os.name == "posix":
            service_uid = os.geteuid() + 1000
            service_gid = os.getegid() + 1000
            self.root.chmod(0o755)
            runtime.chmod(0o700)
            self.assertFalse(
                installer.kavita_runtime_ready(
                    runtime,
                    self.config["data_dir"],
                    service_uid=service_uid,
                    service_gid=service_gid,
                ),
                "a controller-owned 0700 runtime is not usable by the managed PUID",
            )
            runtime.chmod(0o755)
            self.assertTrue(
                installer.kavita_runtime_ready(
                    runtime,
                    self.config["data_dir"],
                    service_uid=service_uid,
                    service_gid=service_gid,
                )
            )
        first_run_settings = json.loads(
            (runtime / "appsettings-init.json").read_text(encoding="utf-8")
        )
        self.assertIn(
            '<base href="/kavita/">', (runtime / "wwwroot" / "index.html").read_text()
        )
        self.assertEqual(first_run_settings["BaseUrl"], "/kavita/")
        self.assertEqual(first_run_settings["Port"], self.config["port"])
        self.assertTrue(stat.S_ISLNK((runtime / "config").lstat().st_mode))


if __name__ == "__main__":
    unittest.main()
