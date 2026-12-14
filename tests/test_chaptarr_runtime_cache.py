"""Qualified Chaptarr programs survive disposable containers, not cache trust."""

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import chaptarr_installer as installer
from utils.install_cache import InstallCache
from utils.runtime_artifacts import artifact_key, payload_digest, qualified_artifact_key
from utils.runtime_install_state import RuntimeInstallState, RuntimeInstallStateError


class ChaptarrRuntimeCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "program"
        self.data = self.root / "data"
        self.data.mkdir()
        (self.data / "chaptarr.db").write_text("operator database")
        self.config = {"runtime_dir": str(self.runtime), "config_dir": str(self.data)}
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.cache = InstallCache(root=self.root / "cache")
        self.compatibility = {
            "system": "Linux",
            "machine": "fixture",
            "dotnet_major": 10,
            "builder": "chaptarr-artifact-v1",
            "abi": "fixture-abi",
        }
        self.commit = "a" * 40
        self.flavour = "first"
        self.downloads, self.builds, self.executed = [], [], []
        self.downloader = Mock()
        self.downloader.download_and_extract.side_effect = self.download
        self.resolve = self.enterContext(
            patch.object(
                installer, "_resolve_target", side_effect=lambda *_: self.target()
            )
        )
        self.enterContext(
            patch.object(installer, "_build_candidate", side_effect=self.build)
        )
        self.enterContext(
            patch.object(
                installer, "validate_chaptarr_dotnet_runtime", side_effect=self.validate
            )
        )
        self.enterContext(
            patch.object(installer, "_probe_candidate", side_effect=self.probe)
        )
        self.enterContext(
            patch.object(installer, "install_cache_enabled", return_value=True)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )

    def target(self):
        return {
            "source_kind": "release",
            "version": "0.9.1000",
            "release_tag": "v0.9.1000",
            "branch": "",
            "commit_sha": self.commit,
        }

    @staticmethod
    def source_sha(commit):
        return hashlib.sha256(("source archive:" + commit).encode()).hexdigest()

    def download(self, url, destination, **options):
        commit = url.rsplit("/", 1)[-1].removesuffix(".tar.gz")
        self.downloads.append(
            (commit, options["cache_read"], options["expected_sha256"])
        )
        if options["expected_sha256"] not in {None, self.source_sha(commit)}:
            return False, "source archive changed"
        options["verified_content_sha256"](self.source_sha(commit))
        (Path(destination) / "commit").write_text(commit)
        return True, None

    def build(self, root, _env, version):
        commit = (Path(root) / "source/commit").read_text()
        self.builds.append(commit)
        for name in (
            "Chaptarr.dll",
            "Chaptarr.runtimeconfig.json",
            "Chaptarr.deps.json",
            "UI/index.html",
            "dotnet/dotnet",
            "libe_sqlite3.so",
            "LICENSE",
            "COPYRIGHT.md",
            "corresponding-source.tar.gz",
            "BUILD.md",
        ):
            path = Path(root) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"qualified:{commit}:{self.flavour}:{name}")
        for name in (
            "shared/Microsoft.AspNetCore.App",
            "shared/Microsoft.NETCore.App",
            "host/fxr",
        ):
            (Path(root) / "dotnet" / name / "10.0.13").mkdir(
                parents=True, exist_ok=True
            )
        (Path(root) / "package.json").write_text(
            json.dumps({"name": "chaptarr", "version": version})
        )
        shutil.rmtree(Path(root) / "source")

    def validate(self, root):
        self.assertTrue(
            (Path(root) / "dotnet/dotnet").read_text().startswith("qualified:")
        )
        self.executed.append("dotnet")

    def probe(self, root):
        self.assertTrue(
            (Path(root) / "Chaptarr.dll").read_text().startswith("qualified:")
        )
        self.executed.append("application")

    def install(self, **options):
        return installer.install_chaptarr_runtime(
            self.config,
            downloader=self.downloader,
            install_state=self.state,
            cache=self.cache,
            compatibility=options.pop("compatibility", self.compatibility),
            **options,
        )

    def receipt(self):
        return self.state.read("chaptarr", self.runtime)

    def recreate(self):
        shutil.rmtree(self.runtime)
        self.downloads.clear()
        self.builds.clear()
        self.executed.clear()
        self.resolve.reset_mock()

    def test_first_build_pins_real_payload_source_and_legal_evidence(self):
        self.assertEqual("built", self.install()["runtime_cache_status"])
        record = self.receipt()
        digest = payload_digest(self.cache, self.runtime, service_key="chaptarr")
        self.assertEqual(digest, record["artifact_manifest_sha256"])
        self.assertEqual(self.source_sha(self.commit), record["package_sha256"])
        profile = artifact_key(
            "chaptarr", "latest", record["identity"], self.compatibility
        )
        self.assertEqual(qualified_artifact_key(profile, digest), record["cache_key"])
        self.assertEqual([(self.commit, False, None)], self.downloads)
        for name in (
            "corresponding-source.tar.gz",
            "LICENSE",
            "COPYRIGHT.md",
            "BUILD.md",
            "dotnet/dotnet",
        ):
            self.assertTrue((self.runtime / name).is_file())
        self.assertFalse((self.runtime / "dotnet/sdk").exists())
        self.assertEqual("operator database", (self.data / "chaptarr.db").read_text())

    def test_recreation_restores_exact_bytes_without_resolver_build_download_or_sdk(
        self,
    ):
        self.install()
        old = self.receipt()
        self.recreate()
        with (
            patch.object(
                installer, "_resolve_target", side_effect=AssertionError("no latest")
            ),
            patch.object(
                installer, "_build_candidate", side_effect=AssertionError("no SDK")
            ),
            patch.object(
                installer,
                "_prepare_build_tools",
                side_effect=AssertionError("no tools"),
            ),
            patch.object(
                self.downloader,
                "download_and_extract",
                side_effect=AssertionError("no network"),
            ),
        ):
            result = self.install()
        self.assertEqual("restored", result["runtime_cache_status"])
        self.assertEqual(old["identity"], self.receipt()["identity"])
        self.assertEqual(
            old["artifact_manifest_sha256"], self.receipt()["artifact_manifest_sha256"]
        )
        self.assertEqual(["dotnet", "application"], self.executed)

    def test_cache_prune_preserves_selection_and_rebuilds_exact_source_not_latest(self):
        self.install()
        old = self.receipt()
        shutil.rmtree(self.cache.artifacts)
        self.recreate()
        self.commit = "b" * 40
        result = self.install()
        self.assertEqual("a" * 40, result["commit_sha"])
        self.resolve.assert_not_called()
        self.assertEqual([("a" * 40, True, old["package_sha256"])], self.downloads)

    def test_changed_abi_rebuilds_accepted_commit_without_running_old_artifact(self):
        self.install()
        self.recreate()
        self.commit = "b" * 40
        self.assertEqual(
            "built",
            self.install(compatibility={**self.compatibility, "abi": "changed"})[
                "runtime_cache_status"
            ],
        )
        self.resolve.assert_not_called()
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual([], self.executed)

    def test_self_consistent_poisoned_cache_never_executes_before_root_pin_check(self):
        self.install()
        record = self.receipt()
        artifact = self.cache.artifacts / "chaptarr" / record["cache_key"]
        (artifact / "files/dotnet/dotnet").write_text("poisoned executable")
        metadata = json.loads((artifact / "manifest.json").read_text())
        metadata["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(metadata))
        self.recreate()
        with (
            patch.object(
                self.downloader, "download_and_extract", return_value=(False, "offline")
            ),
            self.assertRaisesRegex(installer.ChaptarrInstallError, "offline"),
        ):
            self.install()
        self.assertEqual([], self.executed)
        self.assertEqual([], self.builds)
        self.assertFalse(self.runtime.exists())
        self.assertEqual(record, self.receipt())

    def test_same_profile_different_qualified_builds_coexist_and_old_receipt_restores(
        self,
    ):
        self.install()
        old = self.receipt()
        self.flavour = "second"
        self.install(force=True)
        new = self.receipt()
        self.assertNotEqual(old["cache_key"], new["cache_key"])
        for record in (old, new):
            self.assertTrue(
                (self.cache.artifacts / "chaptarr" / record["cache_key"]).is_dir()
            )
        self.state.write(
            "chaptarr",
            self.runtime,
            **{
                name: old[name]
                for name in (
                    "selector",
                    "identity",
                    "compatibility",
                    "cache_key",
                    "artifact_manifest_sha256",
                    "package_sha256",
                )
            },
        )
        self.recreate()
        with patch.object(
            self.downloader,
            "download_and_extract",
            side_effect=AssertionError("offline cache only"),
        ):
            self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertIn(":first:", (self.runtime / "Chaptarr.dll").read_text())

    def test_force_update_resolves_new_target_but_failed_build_preserves_receipt_and_state(
        self,
    ):
        self.install()
        old, program = self.receipt(), (self.runtime / "Chaptarr.dll").read_bytes()
        self.commit = "b" * 40
        with (
            patch.object(
                installer,
                "_build_candidate",
                side_effect=installer.ChaptarrInstallError("failed build"),
            ),
            self.assertRaisesRegex(installer.ChaptarrInstallError, "failed build"),
        ):
            self.install(force=True)
        self.assertEqual(old, self.receipt())
        self.assertEqual(program, (self.runtime / "Chaptarr.dll").read_bytes())
        self.assertEqual("operator database", (self.data / "chaptarr.db").read_text())

    def test_failed_receipt_write_rolls_back_program_only(self):
        self.install()
        old, program = self.receipt(), (self.runtime / "Chaptarr.dll").read_bytes()
        self.flavour = "replacement"
        with (
            patch.object(
                self.state,
                "write",
                side_effect=RuntimeInstallStateError("receipt denied"),
            ),
            self.assertRaisesRegex(installer.ChaptarrInstallError, "receipt denied"),
        ):
            self.install(force=True)
        self.assertEqual(old, self.receipt())
        self.assertEqual(program, (self.runtime / "Chaptarr.dll").read_bytes())

    def test_selector_mutation_during_build_refuses_before_service_stop(self):
        def change(*args):
            self.build(*args)
            self.config.update(commit_sha="b" * 40)

        callback = Mock()
        with (
            patch.object(installer, "_build_candidate", side_effect=change),
            self.assertRaisesRegex(
                installer.ChaptarrInstallError, "changed during preparation"
            ),
        ):
            self.install(before_activate=callback)
        callback.assert_not_called()
        self.assertFalse(self.runtime.exists())
        self.assertIsNone(self.receipt())

    def test_before_activate_runtime_mutation_is_preserved_and_activation_refused(self):
        self.install()
        old = self.receipt()

        def change():
            (self.runtime / "operator-change").write_text("preserve")

        with self.assertRaisesRegex(
            installer.ChaptarrInstallError, "changed during preparation"
        ):
            self.install(force=True, before_activate=change)
        self.assertEqual("preserve", (self.runtime / "operator-change").read_text())
        self.assertEqual(old, self.receipt())

    def test_contradictory_accepted_release_selector_fails_before_resolve_or_build(
        self,
    ):
        self.install()
        self.recreate()
        record = self.receipt()
        # Store schema validates field types; adapter must also validate semantics.
        record["selector"] = "v0.9.999"
        with (
            patch.object(self.state, "read", return_value=record),
            self.assertRaisesRegex(installer.ChaptarrInstallError, "contradicts"),
        ):
            self.install()
        self.resolve.assert_not_called()
        self.assertEqual([], self.builds)

    def test_legacy_runtime_adoption_probes_before_creating_executable_authority(self):
        self.install()
        receipt_path = next(
            (self.root / "runtime-installations").glob("chaptarr-*.json")
        )
        receipt_path.unlink()
        self.executed.clear()
        self.downloads.clear()
        self.resolve.reset_mock()
        self.assertEqual("reused", self.install()["runtime_cache_status"])
        self.assertEqual(["dotnet", "application"], self.executed)
        self.resolve.assert_not_called()
        self.assertEqual([], self.downloads)

    def test_unreadable_receipt_never_silently_resolves_latest(self):
        self.install()
        self.recreate()
        path = next((self.root / "runtime-installations").glob("chaptarr-*.json"))
        path.write_text("not valid json")
        with self.assertRaises(installer.ChaptarrInstallError):
            self.install()
        self.resolve.assert_not_called()
        self.assertEqual([], self.downloads)

    def test_partial_legacy_runtime_rebuilds_its_exact_source_not_latest(self):
        self.install()
        next((self.root / "runtime-installations").glob("chaptarr-*.json")).unlink()
        (self.runtime / "UI/index.html").unlink()
        self.downloads.clear()
        self.builds.clear()
        self.resolve.reset_mock()
        self.commit = "b" * 40
        result = self.install()
        self.assertEqual("a" * 40, result["commit_sha"])
        self.resolve.assert_not_called()
        self.assertEqual(["a" * 40], self.builds)
        # Legacy marker has no trusted source-archive SHA, so require fresh200.
        self.assertEqual([("a" * 40, False, None)], self.downloads)

    def test_adoption_probe_selection_and_path_races_cannot_write_stale_receipt(self):
        self.install()
        path = next((self.root / "runtime-installations").glob("chaptarr-*.json"))
        path.unlink()
        for field, value in (
            ("commit_sha", "b" * 40),
            ("runtime_dir", str(self.root / "replacement")),
            ("config_dir", str(self.root / "other-data")),
        ):
            with self.subTest(field=field):
                previous = dict(self.config)

                def change(_root):
                    self.config[field] = value

                with (
                    patch.object(installer, "_probe_candidate", side_effect=change),
                    self.assertRaisesRegex(
                        installer.ChaptarrInstallError, "changed during preparation"
                    ),
                ):
                    self.install()
                self.config.clear()
                self.config.update(previous)
                self.assertFalse(path.exists())
                self.assertTrue(installer.chaptarr_runtime_ready(self.runtime))

    def test_adoption_probe_program_change_is_preserved_without_receipt(self):
        self.install()
        path = next((self.root / "runtime-installations").glob("chaptarr-*.json"))
        path.unlink()

        def change(root):
            (Path(root) / "operator-change").write_text("preserve")

        with (
            patch.object(installer, "_probe_candidate", side_effect=change),
            self.assertRaisesRegex(
                installer.ChaptarrInstallError, "changed during preparation"
            ),
        ):
            self.install()
        self.assertFalse(path.exists())
        self.assertEqual("preserve", (self.runtime / "operator-change").read_text())

    def test_fast_cached_return_rechecks_selection_after_hashing(self):
        self.install()
        old = self.receipt()
        real_digest = installer.payload_digest

        def change(*args, **kwargs):
            result = real_digest(*args, **kwargs)
            self.config["commit_sha"] = "b" * 40
            return result

        with (
            patch.object(installer, "payload_digest", side_effect=change),
            self.assertRaisesRegex(
                installer.ChaptarrInstallError, "changed during preparation"
            ),
        ):
            self.install()
        self.assertEqual(old, self.receipt())


if __name__ == "__main__":
    unittest.main()
