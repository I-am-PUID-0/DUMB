"""Accepted source identity survives disposable runtimes and untrusted caches."""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import silo_installer as installer
from utils import silo_runtime_cache as runtime_cache
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState, RuntimeInstallStateError


class SiloRuntimeCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "program"),
            "config_dir": str(self.root / "state"),
            "commit_sha": "",
            "branch_enabled": True,
            "branch": "main",
        }
        self.runtime = Path(self.config["runtime_dir"])
        Path(self.config["config_dir"]).mkdir()
        (Path(self.config["config_dir"]) / "retained-key").write_text("fixture-state")
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.cache = InstallCache(root=self.root / "cache")
        self.compatibility = {
            "system": "Linux",
            "machine": platform.machine().lower(),
            "abi": "fixture-abi",
            "builder": "silo-artifact-v1",
        }
        self.head = "a" * 40
        self.downloader = Mock()
        self.downloader.get_ref_commit_sha.side_effect = lambda *_args: (
            self.head,
            None,
        )
        self.downloader.download_and_extract.side_effect = self.download
        self.downloads, self.builds, self.executed = [], [], []
        self.enterContext(
            patch.object(installer, "_build_candidate", side_effect=self.build)
        )
        self.enterContext(
            patch.object(installer, "_smoke_candidate", side_effect=self.smoke)
        )
        self.enterContext(
            patch.object(installer, "install_cache_enabled", return_value=True)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.root / "cache",
            )
        )

    @staticmethod
    def source_sha(commit):
        return hashlib.sha256(("fixture-archive:" + commit).encode()).hexdigest()

    def download(self, url, target, **options):
        commit = url.rsplit("/", 1)[1].removesuffix(".tar.gz")
        self.downloads.append(
            (commit, options["cache_read"], options["expected_sha256"])
        )
        if options["expected_sha256"] and options["expected_sha256"] != self.source_sha(
            commit
        ):
            return False, "source digest mismatch"
        options["verified_content_sha256"](self.source_sha(commit))
        Path(target, "source.txt").write_text(commit)
        Path(target, "LICENSE").write_text("fixture license")
        return True, None

    def build(self, root, _env, commit):
        self.builds.append(commit)
        binary = Path(root) / "silo"
        binary.write_bytes(b"\x7fELFcompiled-" + commit.encode())
        binary.chmod(0o755)
        return {"go_version": "1.27.4", "pnpm_version": "10.32.1"}

    def smoke(self, root, _env):
        binary = Path(root, "silo").read_bytes()
        self.assertTrue(binary.startswith(b"\x7fELFcompiled-"), binary)
        self.executed.append(binary)

    def install(self, **kwargs):
        return installer.install_silo_runtime(
            self.config,
            downloader=self.downloader,
            install_state=self.state,
            cache=self.cache,
            compatibility=kwargs.pop("compatibility", self.compatibility),
            **kwargs,
        )

    def receipt(self):
        return self.state.read("silo", self.runtime)

    def recreate(self):
        shutil.rmtree(self.runtime)
        self.downloads.clear()
        self.builds.clear()
        self.executed.clear()
        self.downloader.get_ref_commit_sha.reset_mock()

    def test_first_build_pins_real_payload_and_source_bytes(self):
        result = self.install()
        receipt = self.receipt()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(self.head, receipt["identity"]["commit_sha"])
        self.assertEqual(self.source_sha(self.head), receipt["package_sha256"])
        self.assertEqual([(self.head, False, None)], self.downloads)
        self.assertEqual(
            installer.payload_digest(self.cache, self.runtime),
            receipt["artifact_manifest_sha256"],
        )
        self.assertTrue((self.cache.artifacts / "silo" / receipt["cache_key"]).is_dir())

    def test_recreation_restores_exact_payload_offline_without_resolving_branch(self):
        self.install()
        accepted = self.receipt()
        self.recreate()
        self.head = "b" * 40
        self.downloader.get_ref_commit_sha.side_effect = AssertionError(
            "network resolution"
        )
        self.downloader.download_and_extract.side_effect = AssertionError("download")
        result = self.install()
        self.assertEqual("restored", result["runtime_cache_status"])
        self.assertEqual(accepted["identity"], self.receipt()["identity"])
        self.assertFalse(self.builds)
        self.assertEqual([b"\x7fELFcompiled-" + ("a" * 40).encode()], self.executed)

    def test_same_profile_distinct_qualified_builds_preserve_both_receipts(self):
        self.install()
        first = self.receipt()
        first_binary = (self.runtime / "silo").read_bytes()
        second_runtime = self.root / "second-program"
        self.config["runtime_dir"] = str(second_runtime)

        def second_build(root, env, commit):
            toolchain = self.build(root, env, commit)
            (root / "silo").write_bytes(first_binary + b"-second-qualified-build")
            return toolchain

        with patch.object(installer, "_build_candidate", side_effect=second_build):
            self.install()
        second = self.state.read("silo", second_runtime)
        self.assertEqual(first["identity"], second["identity"])
        self.assertEqual(first["compatibility"], second["compatibility"])
        self.assertNotEqual(first["cache_key"], second["cache_key"])
        for receipt in (first, second):
            self.assertTrue(
                (self.cache.artifacts / "silo" / receipt["cache_key"]).is_dir()
            )

        self.config["runtime_dir"] = str(self.runtime)
        self.recreate()
        self.downloader.get_ref_commit_sha.side_effect = AssertionError("network")
        self.downloader.download_and_extract.side_effect = AssertionError("download")
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertEqual(first_binary, (self.runtime / "silo").read_bytes())
        self.assertEqual(first["cache_key"], self.receipt()["cache_key"])
        self.assertTrue((self.cache.artifacts / "silo" / second["cache_key"]).is_dir())

    def test_explicit_force_rebuilds_even_when_resolved_source_is_unchanged(self):
        self.install()
        accepted = self.receipt()
        self.builds.clear()
        self.downloads.clear()
        self.downloader.get_ref_commit_sha.reset_mock()
        result = self.install(force=True)
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual([self.head], self.builds)
        self.downloader.get_ref_commit_sha.assert_called_once()
        self.assertEqual(accepted["identity"], self.receipt()["identity"])

    def test_legacy_adoption_rechecks_selection_after_native_probe(self):
        self.install()
        record = (
            self.state.parent
            / "runtime-installations"
            / self.state._name("silo", self.runtime)
        )
        record.unlink()
        before = (self.runtime / "silo").read_bytes()
        with patch.object(
            installer,
            "_smoke_candidate",
            side_effect=lambda *_: self.config.update(branch="changed-during-probe"),
        ):
            with self.assertRaisesRegex(installer.SiloInstallError, "changed"):
                self.install()
        self.assertIsNone(self.receipt())
        self.assertEqual(before, (self.runtime / "silo").read_bytes())

    def test_accepted_runtime_rechecks_selection_after_digest(self):
        self.install()
        accepted = self.receipt()
        original = installer.payload_digest

        def changed_after_hash(*args):
            digest = original(*args)
            self.config.update(branch="changed-during-hash")
            return digest

        with patch.object(installer, "payload_digest", side_effect=changed_after_hash):
            with self.assertRaisesRegex(installer.SiloInstallError, "changed"):
                self.install()
        self.assertEqual(accepted, self.receipt())

    def test_legacy_profile_only_cache_key_still_restores_accepted_payload(self):
        self.install()
        accepted = self.receipt()
        legacy_key = runtime_cache.artifact_key(
            accepted["selector"], accepted["identity"], accepted["compatibility"]
        )
        self.cache.store_artifact("silo", legacy_key, self.runtime)
        self.state.write(
            "silo",
            self.runtime,
            selector=accepted["selector"],
            identity=accepted["identity"],
            compatibility=accepted["compatibility"],
            cache_key=legacy_key,
            artifact_manifest_sha256=accepted["artifact_manifest_sha256"],
            package_sha256=accepted["package_sha256"],
        )
        self.recreate()
        self.downloader.get_ref_commit_sha.side_effect = AssertionError("network")
        self.downloader.download_and_extract.side_effect = AssertionError("download")
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertEqual(
            accepted["artifact_manifest_sha256"],
            self.receipt()["artifact_manifest_sha256"],
        )

    def test_cache_clear_does_not_change_running_program_or_accepted_choice(self):
        self.install()
        before = self.receipt()
        program = (self.runtime / "silo").read_bytes()
        shutil.rmtree(self.cache.artifacts / "silo")
        self.downloads.clear()
        self.builds.clear()
        self.executed.clear()
        self.head = "b" * 40
        self.assertEqual("reused", self.install()["runtime_cache_status"])
        self.assertEqual(before, self.receipt())
        self.assertEqual(program, (self.runtime / "silo").read_bytes())
        self.assertFalse(self.builds or self.downloads or self.executed)

    def test_pruned_cache_rebuilds_accepted_commit_from_bound_source_not_new_head(self):
        self.install()
        accepted = self.receipt()
        shutil.rmtree(self.cache.artifacts / "silo")
        self.recreate()
        self.head = "b" * 40
        self.assertEqual("built", self.install()["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual([("a" * 40, True, accepted["package_sha256"])], self.downloads)
        self.downloader.get_ref_commit_sha.assert_not_called()

    def test_changed_abi_rebuilds_same_accepted_source_without_executing_old_cache(
        self,
    ):
        self.install()
        self.recreate()
        changed = {**self.compatibility, "abi": "different-userspace"}
        result = self.install(compatibility=changed)
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual(changed, self.receipt()["compatibility"])
        self.downloader.get_ref_commit_sha.assert_not_called()

    def test_self_consistent_compiled_cache_poison_is_rejected_before_execution(self):
        self.install()
        accepted = self.receipt()
        artifact = self.cache.artifacts / "silo" / accepted["cache_key"]
        (artifact / "files" / "silo").write_bytes(b"\x7fELFPOISON")
        manifest_path = artifact / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        manifest_path.write_text(json.dumps(manifest))
        self.recreate()
        self.downloader.download_and_extract.return_value = (False, "offline")
        self.downloader.download_and_extract.side_effect = None
        with self.assertRaises(installer.SiloInstallError):
            self.install()
        self.assertFalse(self.executed or self.builds)
        self.assertEqual(accepted, self.receipt())

    def test_source_digest_failure_never_builds_or_advances_receipt(self):
        self.install()
        accepted = self.receipt()
        self.recreate()
        shutil.rmtree(self.cache.artifacts / "silo")
        self.downloader.download_and_extract.side_effect = lambda *_args, **_kwargs: (
            False,
            "pinned source digest mismatch",
        )
        with self.assertRaises(installer.SiloInstallError):
            self.install()
        self.assertFalse(self.executed or self.builds)
        self.assertEqual(accepted, self.receipt())

    def test_force_update_resolves_new_head_but_failed_activation_preserves_old(self):
        self.install()
        accepted = self.receipt()
        before = (self.runtime / "silo").read_bytes()
        self.head = "b" * 40
        with self.assertRaisesRegex(ValueError, "before activation"):
            self.install(
                force=True,
                before_activate=Mock(side_effect=ValueError("before activation")),
            )
        self.assertEqual(before, (self.runtime / "silo").read_bytes())
        self.assertEqual(accepted, self.receipt())
        self.assertEqual(
            "fixture-state", Path(self.config["config_dir"], "retained-key").read_text()
        )
        self.assertEqual("b" * 40, self.builds[-1])

    def test_receipt_write_failure_rolls_program_back_without_promoting_selection(self):
        self.install()
        accepted = self.receipt()
        self.head = "b" * 40
        with patch.object(
            self.state,
            "write",
            side_effect=RuntimeInstallStateError("receipt unavailable"),
        ):
            with self.assertRaisesRegex(
                installer.SiloInstallError, "receipt unavailable"
            ):
                self.install(force=True)
        self.assertEqual("a" * 40, installer._metadata(self.runtime)["commit_sha"])
        self.assertEqual(accepted, self.receipt())

    def test_explicit_selector_change_is_the_upgrade_intent(self):
        self.install()
        self.config.update(commit_sha="b" * 40, branch_enabled=False)
        self.head = "b" * 40
        result = self.install()
        self.assertEqual("b" * 40, result["commit_sha"])
        self.assertEqual("commit:" + "b" * 40, self.receipt()["selector"])
        self.assertEqual(("b" * 40, False, None), self.downloads[-1])

    def test_existing_qualified_program_seeds_identity_without_network_or_build(self):
        self.install()
        for path in (self.root / "runtime-installations").glob("silo-*.json"):
            path.unlink()
        self.downloader.get_ref_commit_sha.side_effect = AssertionError("network")
        self.downloads.clear()
        self.builds.clear()
        result = installer.remember_silo_runtime(
            self.config,
            install_state=self.state,
            cache=self.cache,
            compatibility=self.compatibility,
        )
        self.assertEqual("reused", result["runtime_cache_status"])
        self.assertEqual("a" * 40, self.receipt()["identity"]["commit_sha"])
        self.assertFalse(self.downloads or self.builds)

    def test_unreadable_receipt_never_falls_through_to_branch_resolution(self):
        self.install()
        path = next((self.root / "runtime-installations").glob("silo-*.json"))
        path.write_text("retained-invalid-state")
        self.recreate()
        with self.assertRaises(installer.SiloInstallError):
            self.install()
        self.downloader.get_ref_commit_sha.assert_not_called()
        self.assertFalse(self.downloads or self.builds or self.executed)
        self.assertEqual("retained-invalid-state", path.read_text())

    def test_first_adoption_requires_fresh_native_smoke(self):
        self.install()
        for path in (self.root / "runtime-installations").glob("silo-*.json"):
            path.unlink()
        with patch.object(
            installer,
            "_smoke_candidate",
            side_effect=installer.SiloInstallError("current ABI smoke failed"),
        ) as smoke:
            with self.assertRaisesRegex(installer.SiloInstallError, "current ABI"):
                installer.remember_silo_runtime(
                    self.config,
                    install_state=self.state,
                    cache=self.cache,
                    compatibility=self.compatibility,
                )
        smoke.assert_called_once()
        self.assertIsNone(self.receipt())

    def test_contradictory_accepted_identity_is_refused_before_resolution(self):
        self.install()
        accepted = self.receipt()
        self.state.write(
            "silo",
            self.runtime,
            selector="commit:" + "b" * 40,
            identity=accepted["identity"],
            compatibility=self.compatibility,
        )
        self.downloader.get_ref_commit_sha.reset_mock()
        self.downloads.clear()
        self.builds.clear()
        self.executed.clear()
        with self.assertRaisesRegex(installer.SiloInstallError, "contradicts"):
            self.install(force=True)
        self.downloader.get_ref_commit_sha.assert_not_called()
        self.assertFalse(self.downloads or self.builds or self.executed)

    def test_selector_change_during_build_does_not_stop_or_replace_old_runtime(self):
        self.install()
        accepted = self.receipt()
        self.head = "b" * 40
        callback = Mock()

        def mutate(root, env, commit):
            result = self.build(root, env, commit)
            self.config["branch"] = "changed-during-build"
            return result

        with patch.object(installer, "_build_candidate", side_effect=mutate):
            with self.assertRaisesRegex(installer.SiloInstallError, "changed while"):
                self.install(force=True, before_activate=callback)
        callback.assert_not_called()
        self.assertEqual(accepted, self.receipt())
        self.assertEqual("a" * 40, installer._metadata(self.runtime)["commit_sha"])

    def test_runtime_change_during_build_is_preserved_without_activation(self):
        self.install()
        accepted = self.receipt()
        self.head = "b" * 40
        callback = Mock()

        def mutate(root, env, commit):
            result = self.build(root, env, commit)
            (self.runtime / "silo").write_bytes(b"operator replacement")
            return result

        with patch.object(installer, "_build_candidate", side_effect=mutate):
            with self.assertRaisesRegex(installer.SiloInstallError, "changed while"):
                self.install(force=True, before_activate=callback)
        callback.assert_not_called()
        self.assertEqual(b"operator replacement", (self.runtime / "silo").read_bytes())
        self.assertEqual(accepted, self.receipt())

    def test_callback_cannot_redirect_the_prepared_runtime(self):
        self.install()
        accepted = self.receipt()
        self.head = "b" * 40
        other = self.root / "unrelated-target"

        def redirect():
            self.config["runtime_dir"] = str(other)

        with self.assertRaisesRegex(installer.SiloInstallError, "changed while"):
            self.install(force=True, before_activate=redirect)
        self.assertFalse(other.exists())
        self.assertEqual(accepted, self.receipt())
        self.assertEqual("a" * 40, installer._metadata(self.runtime)["commit_sha"])

    def test_tar_0664_sources_are_normalized_before_smoke_and_cache(self):
        def archive_modes(url, target, **options):
            result = self.download(url, target, **options)
            Path(target, "source.txt").chmod(0o664)
            Path(target, "LICENSE").chmod(0o644)
            return result

        def smoke(root, env):
            self.assertEqual(0o644, Path(root, "source.txt").stat().st_mode & 0o777)
            self.assertEqual(0o644, Path(root, "version.txt").stat().st_mode & 0o777)
            self.assertFalse(installer._metadata(Path(root))["smoke_verified"])
            self.smoke(root, env)

        self.downloader.download_and_extract.side_effect = archive_modes
        with patch.object(installer, "_smoke_candidate", side_effect=smoke):
            self.install()
        self.assertTrue(installer._metadata(self.runtime)["smoke_verified"])
        self.assertIsNotNone(self.receipt()["artifact_manifest_sha256"])

    def test_candidate_normalization_preserves_execute_intent(self):
        candidate = self.root / "new-candidate"
        candidate.mkdir(mode=0o700)
        for name, mode in (
            ("regular", 0o664),
            ("already-safe", 0o644),
            ("executable", 0o775),
        ):
            Path(candidate, name).write_text(name)
            Path(candidate, name).chmod(mode)
        runtime_cache.normalize_candidate(candidate)
        self.assertEqual(0o700, candidate.stat().st_mode & 0o777)
        self.assertEqual(0o644, Path(candidate, "regular").stat().st_mode & 0o777)
        self.assertEqual(0o644, Path(candidate, "already-safe").stat().st_mode & 0o777)
        self.assertEqual(0o755, Path(candidate, "executable").stat().st_mode & 0o777)

    def test_candidate_normalization_refuses_links_before_permission_changes(self):
        candidate = self.root / "new-candidate"
        candidate.mkdir(mode=0o700)
        regular = candidate / "regular"
        regular.write_text("retained")
        regular.chmod(0o664)
        os.link(regular, candidate / "linked")
        with self.assertRaisesRegex(ValueError, "link"):
            runtime_cache.normalize_candidate(candidate)
        self.assertEqual(0o664, regular.stat().st_mode & 0o777)
        Path(candidate, "linked").unlink()
        Path(candidate, "redirected").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            runtime_cache.normalize_candidate(candidate)
        self.assertEqual(0o664, regular.stat().st_mode & 0o777)

    def legacy_0664(self):
        self.install()
        for path in (self.root / "runtime-installations").glob("silo-*.json"):
            path.unlink()
        Path(self.runtime, "source.txt").chmod(0o664)
        shutil.rmtree(self.cache.artifacts / "silo")
        self.downloads.clear()
        self.builds.clear()
        return installer.remember_silo_runtime(
            self.config,
            install_state=self.state,
            cache=self.cache,
            compatibility=self.compatibility,
        )

    def test_legacy_0664_runtime_reuses_offline_without_blessing_whole_tree(self):
        result = self.legacy_0664()
        self.assertEqual("reused_uncached", result["runtime_cache_status"])
        self.downloader.get_ref_commit_sha.side_effect = AssertionError("network")
        self.downloader.download_and_extract.side_effect = AssertionError("download")
        self.assertEqual("reused_uncached", self.install()["runtime_cache_status"])
        self.assertEqual(0o664, Path(self.runtime, "source.txt").stat().st_mode & 0o777)
        self.assertEqual("a" * 40, self.receipt()["identity"]["commit_sha"])
        self.assertIsNone(self.receipt()["cache_key"])
        self.assertIsNone(self.receipt()["artifact_manifest_sha256"])
        self.assertFalse(self.downloads or self.builds)
        self.assertFalse((self.cache.artifacts / "silo").exists())

    def test_legacy_0664_explicit_update_can_prepare_and_failure_keeps_old_tree(self):
        self.legacy_0664()
        accepted = self.receipt()
        self.head = "b" * 40
        with self.assertRaisesRegex(ValueError, "activation denied"):
            self.install(
                force=True,
                before_activate=Mock(side_effect=ValueError("activation denied")),
            )
        self.assertEqual(accepted, self.receipt())
        self.assertEqual("a" * 40, installer._metadata(self.runtime)["commit_sha"])
        self.assertEqual(0o664, Path(self.runtime, "source.txt").stat().st_mode & 0o777)
        self.assertEqual("b" * 40, self.builds[-1])
