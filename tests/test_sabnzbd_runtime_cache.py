"""SAB runtime reuse never treats prunable cache bytes as execution authority."""

import shutil
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_sabnzbd_installer as fixtures
from utils import sabnzbd_installer as installer
from utils import sabnzbd_cache


class SABnzbdRuntimeCacheTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SABnzbdInstallerTests(
            "test_selection_precedence_and_official_source_validation"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.config = self.fixture.config
        self.runtime = Path(self.config["runtime_dir"])
        self.state = self.fixture.state
        self.cache = self.fixture.cache
        self.build = self.enterContext(
            patch.object(installer, "_build_candidate", side_effect=self.fixture._build)
        )

    def install(self, **kwargs):
        return installer.install_sabnzbd_runtime(
            self.config, downloader=self.fixture.client, **kwargs
        )

    def receipt(self):
        return self.state.read("sabnzbd", self.runtime)

    def test_recreated_environment_restores_exact_program_offline(self):
        self.assertEqual("built", self.install()["runtime_cache_status"])
        before = self.receipt()
        shutil.rmtree(self.runtime)
        self.build.reset_mock()
        self.fixture.client.get_latest_release.side_effect = AssertionError("network")
        self.fixture.client.download_and_extract.side_effect = AssertionError(
            "download"
        )
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.build.assert_not_called()
        self.assertEqual(
            before["artifact_manifest_sha256"],
            self.receipt()["artifact_manifest_sha256"],
        )
        self.assertEqual(
            b"native queue and downloads stay unchanged",
            self.fixture.sentinel.read_bytes(),
        )

    def test_self_consistent_poison_is_rejected_before_python_execution(self):
        self.install()
        accepted = self.receipt()
        artifact = self.cache.artifacts / "sabnzbd" / accepted["cache_key"]
        (artifact / "files/SABnzbd.py").write_text("poisoned")
        manifest_path = artifact / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        manifest_path.write_text(json.dumps(manifest))
        shutil.rmtree(self.runtime)
        with (
            patch.object(sabnzbd_cache, "_probe") as probe,
            self.assertRaises(installer.SABnzbdInstallError),
        ):
            self.fixture.client.download_and_extract.side_effect = AssertionError(
                "offline"
            )
            self.install()
        probe.assert_not_called()
        self.assertEqual(accepted, self.receipt())

    def test_explicit_rebuild_does_not_restore_a_same_target(self):
        self.install()
        self.build.reset_mock()
        self.assertEqual("built", self.install(force=True)["runtime_cache_status"])
        self.build.assert_called_once()

    def test_forced_legacy_rebuild_rejects_same_device_mounted_data_before_walking(
        self,
    ):
        self.fixture._installed()
        original_open = open
        mountinfo = (
            f"51 1 0:1 / {self.runtime}/mounted-state rw - ext4 /dev/example rw\n"
        )
        import io

        def observed_open(path, *args, **kwargs):
            if str(path) == "/proc/self/mountinfo":
                return io.StringIO(mountinfo)
            return original_open(path, *args, **kwargs)

        with (
            patch("builtins.open", side_effect=observed_open),
            self.assertRaisesRegex(ValueError, "mount"),
        ):
            self.install(force=True)
        self.build.assert_not_called()
        self.fixture.client.download_and_extract.assert_not_called()

    def test_removed_release_pin_rebuilds_prior_release_without_moving_major(self):
        self.config.update(release_version_enabled=True, release_version="5.1.3")
        self.install()
        shutil.rmtree(self.runtime)
        self.config.update(release_version_enabled=False, release_version="latest")
        self.fixture.client.get_latest_release.side_effect = AssertionError(
            "unreviewed release"
        )
        self.install()
        self.assertEqual(self.receipt()["identity"]["version"], "5.1.3")
        self.assertEqual(self.receipt()["selector"], "latest")

    def test_same_release_pin_is_recorded_without_rebuilding_and_restores_offline(self):
        self.install()
        self.config.update(release_version_enabled=True, release_version="5.1.3")
        self.build.reset_mock()
        self.assertEqual("reused", self.install()["runtime_cache_status"])
        self.assertEqual("5.1.3", self.receipt()["selector"])
        shutil.rmtree(self.runtime)
        self.fixture.client.download_and_extract.side_effect = AssertionError("network")
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.build.assert_not_called()

    def test_unrelated_source_only_receipt_does_not_bind_old_archive_to_legacy_tree(
        self,
    ):
        self.fixture._installed()
        identity = {
            "source_kind": "release",
            "version": "5.0.0",
            "release_tag": "5.0.0",
            "branch": "",
            "commit_sha": "b" * 40,
        }
        self.state.write(
            "sabnzbd",
            self.runtime,
            selector="5.0.0",
            identity=identity,
            compatibility={"system": "Linux", "builder": "fixture-python-v1"},
            package_sha256="e" * 64,
        )
        self.assertEqual("reused_uncached", self.install()["runtime_cache_status"])
        self.assertEqual("5.1.3", self.receipt()["identity"]["version"])
        self.assertIsNone(self.receipt()["package_sha256"])

    def test_abi_change_rebuilds_accepted_source_not_latest(self):
        self.install()
        self.fixture.client.get_latest_release.side_effect = AssertionError(
            "new latest"
        )
        changed = {"system": "Linux", "builder": "different-python-abi"}
        self.assertEqual(
            "built", self.install(compatibility=changed)["runtime_cache_status"]
        )
        self.assertEqual("a" * 40, self.receipt()["identity"]["commit_sha"])

    def test_failed_receipt_publication_restores_prior_program(self):
        self.install()
        before = (self.runtime / "SABnzbd.py").read_bytes()
        accepted = self.receipt()
        with (
            patch.object(
                self.state, "write", side_effect=RuntimeError("publication failure")
            ),
            self.assertRaises(RuntimeError),
        ):
            self.install(force=True)
        self.assertEqual(before, (self.runtime / "SABnzbd.py").read_bytes())
        self.assertEqual(accepted, self.receipt())

    def test_selector_change_during_build_cannot_replace_program(self):
        self.install()
        accepted = self.receipt()

        def changed(root, env, version):
            self.fixture._build(root, env, version)
            self.config.update(commit_sha="b" * 40)

        with (
            patch.object(installer, "_build_candidate", side_effect=changed),
            self.assertRaisesRegex(installer.SABnzbdInstallError, "changed"),
        ):
            self.install(force=True)
        self.assertEqual(accepted, self.receipt())
