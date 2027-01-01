"""Bazarr caches program/venv only, never its PUID-writable helper directory."""

from contextlib import nullcontext
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from utils import bazarr_runtime as bazarr
from utils import download
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState, RuntimeInstallStateError


class BazarrRuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = self.root / "program"
        self.data = self.root / "data"
        self.data.mkdir()
        (self.data / "bazarr.db").write_text("retained operator database")
        self.config = {
            "config_dir": str(self.runtime),
            "command": ["python", "bazarr.py", "--config", str(self.data)],
            "postgres_enabled": False,
        }
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.cache = InstallCache(root=self.root / "cache")
        self.version = "v1.5.6"
        self.executed, self.built = [], []
        self.compatibility = {
            "system": "Linux",
            "machine": "fixture",
            "builder": "bazarr-artifact-v1",
            "build_flags": "sqlite",
        }
        self.client = download.Downloader()
        self.client.get_latest_release = Mock(
            side_effect=lambda *_args, **_kwargs: (self.version, None)
        )
        self.client.fetch_github_release_info = Mock(side_effect=self.release)
        self.client.fetch_with_retries = Mock(side_effect=self.response)
        self.enterContext(patch.object(download, "INSTALL_CACHE", self.cache))
        self.enterContext(
            patch.object(bazarr, "_build_candidate", side_effect=self.build)
        )
        self.enterContext(
            patch.object(bazarr, "_probe_candidate", side_effect=self.probe)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )
        self.enterContext(
            patch("utils.prebuilt_runtime.install_cache_enabled", return_value=True)
        )

    def archive(self, version):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            entries = {
                "bazarr.py": "qualified official program:" + version,
                "VERSION": version,
                "requirements.txt": "fixture dependencies",
                "bazarr/app/get_args.py": "fixture arguments",
                "bin/upstream-helper-seed": "not cache authority",
            }
            for name, contents in entries.items():
                info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_STORED
                archive.writestr(info, contents)
        return output.getvalue()

    def release(self, owner, repository, tag):
        body = self.archive(tag)
        return {
            "tag_name": tag,
            "assets": [
                {
                    "name": "bazarr.zip",
                    "browser_download_url": f"https://github.com/{owner}/{repository}/releases/download/{tag}/bazarr.zip",
                    "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
                }
            ],
        }, None

    def response(self, url, *_args, **_kwargs):
        version = url.split("/")[-2]
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"Content-Type": "application/zip"},
            content=self.archive(version),
        )

    def build(self, candidate, runtime, config):
        self.built.append((bazarr._version(candidate), config.get("postgres_enabled")))
        shutil.rmtree(candidate / "bin")
        python = candidate / "venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text("qualified private image-bound Python")
        python.chmod(0o755)

    def probe(self, candidate, identity, _config):
        self.assertEqual(identity["version"], bazarr._version(candidate))
        self.assertEqual(
            "qualified private image-bound Python",
            (candidate / "venv/bin/python").read_text(),
        )
        self.assertFalse((candidate / "bin").exists())
        self.executed.append(identity["version"])

    def install(self, **options):
        return bazarr.install_bazarr_runtime(
            self.config,
            downloader=self.client,
            install_state=self.state,
            cache=self.cache,
            compatibility=options.pop("compatibility", self.compatibility),
            **options,
        )

    def receipt(self):
        return self.state.read("bazarr", self.runtime)

    def mutable(self):
        helpers = self.runtime / "bin"
        helpers.mkdir(parents=True, exist_ok=True)
        (helpers / "operator-helper.db").write_text("private helper state")
        (helpers / "do-not-follow").symlink_to(self.data / "bazarr.db")
        return helpers, helpers.stat().st_ino

    def test_first_archive_and_venv_cached_without_mutable_helpers_or_data(self):
        helpers, inode = self.mutable()
        result = self.install()
        self.assertEqual("built", result["runtime_cache_status"])
        receipt = self.receipt()
        self.assertEqual(
            hashlib.sha256(self.archive(self.version)).hexdigest(),
            receipt["package_sha256"],
        )
        payload = self.cache.artifacts / "bazarr" / receipt["cache_key"] / "files"
        self.assertFalse((payload / "bin").exists())
        self.assertTrue((payload / "venv/bin/python").is_file())
        self.assertEqual(inode, helpers.stat().st_ino)
        self.assertEqual(
            "private helper state", (helpers / "operator-helper.db").read_text()
        )
        self.assertEqual(
            "retained operator database", (self.data / "bazarr.db").read_text()
        )

    def test_unpin_keeps_accepted_program_and_reports_configured_instance(self):
        self.config.update(
            process_name="Bazarr Family",
            release_version_enabled=True,
            release_version=self.version,
        )
        self.install()
        old = self.receipt()
        self.config["release_version_enabled"] = False
        self.version = "v2.0.0"
        with patch("utils.dependencies.get_api_state") as api:
            result = self.install()
        self.assertEqual("reused", result["runtime_cache_status"])
        name, status = api.return_value.set_update_status.call_args.args
        self.assertEqual("Bazarr Family", name)
        self.assertEqual(self.version, status["major_update_version"])
        shutil.rmtree(self.runtime)
        self.client.get_latest_release.side_effect = lambda *a, **kw: (None, "offline")
        self.client.fetch_with_retries.side_effect = AssertionError("no download")
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertEqual(old["identity"], self.receipt()["identity"])

    def test_private_program_and_dependencies_restore_offline_without_pip_or_latest(
        self,
    ):
        self.install()
        old = self.receipt()
        shutil.rmtree(self.runtime)
        self.client.get_latest_release.side_effect = AssertionError("no latest")
        self.client.fetch_github_release_info.side_effect = AssertionError(
            "no release lookup"
        )
        self.client.fetch_with_retries.side_effect = AssertionError("no download")
        with patch.object(
            bazarr, "_build_candidate", side_effect=AssertionError("no pip")
        ):
            self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertEqual(
            old["artifact_manifest_sha256"], self.receipt()["artifact_manifest_sha256"]
        )
        self.assertEqual(
            "retained operator database", (self.data / "bazarr.db").read_text()
        )

    def test_changed_puid_helper_contents_do_not_invalidate_or_enter_root_authority(
        self,
    ):
        self.install()
        helpers, _inode = self.mutable()
        original = self.receipt()
        (helpers / "operator-helper.db").write_text("changed by PUID")
        (helpers / "new-helper").write_text("downloaded while running")
        self.assertEqual("reused", self.install()["runtime_cache_status"])
        self.assertEqual(original, self.receipt())
        self.assertEqual(
            "changed by PUID", (helpers / "operator-helper.db").read_text()
        )

    def test_failed_receipt_write_rolls_back_only_program_never_helper_directory(self):
        self.install()
        helpers, inode = self.mutable()
        old, program = self.receipt(), (self.runtime / "bazarr.py").read_text()
        self.version = "v1.5.7"
        with (
            patch.object(
                self.state,
                "write",
                side_effect=RuntimeInstallStateError("receipt denied"),
            ),
            self.assertRaisesRegex(bazarr.BazarrRuntimeError, "receipt denied"),
        ):
            self.install(force=True)
        self.assertEqual(old, self.receipt())
        self.assertEqual(program, (self.runtime / "bazarr.py").read_text())
        self.assertEqual(inode, helpers.stat().st_ino)
        self.assertEqual(
            "private helper state", (helpers / "operator-helper.db").read_text()
        )
        self.assertFalse(list(self.root.glob(".program.dumb-rollback-*")))

    def test_poisoned_cached_python_is_rejected_before_any_controller_probe(self):
        self.install()
        receipt = self.receipt()
        artifact = self.cache.artifacts / "bazarr" / receipt["cache_key"]
        (artifact / "files/venv/bin/python").write_text("poisoned")
        manifest = json.loads((artifact / "manifest.json").read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(manifest))
        shutil.rmtree(self.runtime)
        self.executed.clear()
        self.client.fetch_with_retries.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(bazarr.BazarrRuntimeError, "offline"):
            self.install()
        self.assertEqual([], self.executed)
        self.assertEqual(receipt, self.receipt())

    def test_cache_cannot_smuggle_unbound_helper_bytes_even_with_valid_program_hash(
        self,
    ):
        self.install()
        receipt = self.receipt()
        artifact = self.cache.artifacts / "bazarr" / receipt["cache_key"]
        (artifact / "files/bin").mkdir()
        (artifact / "files/bin/foreign").write_text("untrusted mutable helper")
        manifest = json.loads((artifact / "manifest.json").read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(manifest))
        shutil.rmtree(self.runtime)
        self.executed.clear()
        self.client.fetch_with_retries.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(bazarr.BazarrRuntimeError, "offline"):
            self.install()
        self.assertEqual([], self.executed)

    def test_postgres_profile_rebuilds_accepted_package_not_new_latest(self):
        self.install()
        old = self.receipt()
        self.config["postgres_enabled"] = True
        self.version = "v9.9.9"
        self.client.get_latest_release.side_effect = AssertionError("no latest")
        self.install(compatibility={**self.compatibility, "build_flags": "postgres"})
        self.assertEqual(("v1.5.6", True), self.built[-1])
        self.assertEqual(old["identity"], self.receipt()["identity"])
        self.assertEqual(old["package_sha256"], self.receipt()["package_sha256"])

    def test_unknown_legacy_python_is_never_executed_or_blessed_on_startup(self):
        (self.runtime / "venv/bin").mkdir(parents=True)
        (self.runtime / "bazarr.py").write_text("legacy")
        (self.runtime / "venv/bin/python").write_text(
            "unknown service-owned interpreter"
        )
        self.assertEqual("reused_uncached", self.install()["runtime_cache_status"])
        self.assertIsNone(self.receipt())
        self.assertEqual([], self.executed)
        self.client.get_latest_release.assert_not_called()


if __name__ == "__main__":
    unittest.main()
