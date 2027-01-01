"""Root-bound Audiobookshelf runtimes survive cache eviction, not source drift."""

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

from utils import audiobookshelf_installer as installer
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState, RuntimeInstallStateError


class AudiobookshelfRuntimeCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-abs-cache-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "program"
        self.config = {
            "runtime_dir": str(self.runtime),
            "config_dir": str(self.root / "config"),
            "metadata_dir": str(self.root / "metadata"),
            "process_name": "Audiobookshelf",
        }
        self.data = {}
        for field, name in (
            ("config_dir", "absdatabase.sqlite"),
            ("metadata_dir", "retained-metadata"),
        ):
            directory = Path(self.config[field])
            directory.mkdir(mode=0o700)
            path = directory / name
            path.write_bytes(b"retained application state")
            path.chmod(0o600)
            self.data[path] = self.file_snapshot(path)
        self.addCleanup(self.assert_application_data_unchanged)
        # The fixture has live data: retain evidence of its 2.x generation
        # while exercising a rebuild of the missing disposable program.
        self.runtime.mkdir(mode=0o700)
        (self.runtime / ".dumb-audiobookshelf.json").write_text(
            json.dumps(
                {
                    "version": "2.36.0",
                    "install_selector": "v2.36.0",
                    "node_major": 24,
                    "release_tag": "v2.36.0",
                    "commit_sha": "f" * 40,
                }
            )
        )
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.cache = InstallCache(root=self.root / "cache")
        self.compatibility = {
            "system": "Linux",
            "machine": platform.machine().lower(),
            "abi": "fixture-userspace-abi",
            "builder": "audiobookshelf-artifact-v1",
            "node_major": 24,
            "node_abi": "fixture-node24-abi",
            "napi": "10",
            "npm_version": "11.6.0",
        }
        self.head = "a" * 40
        self.version = "2.37.1"
        self.versions = {self.head: self.version}
        self.downloader = Mock()
        self.downloader.get_latest_release.side_effect = lambda *_args, **_kwargs: (
            "v" + self.version,
            None,
        )
        self.downloader.fetch_github_release_info.side_effect = (
            lambda _owner, _repo, tag: (
                {"tag_name": tag, "draft": False, "prerelease": False},
                None,
            )
        )
        self.downloader.get_ref_commit_sha.side_effect = lambda *_args: (
            self.head,
            None,
        )
        self.downloader.get_headers.return_value = {}
        response = Mock(status_code=200)
        response.json.side_effect = lambda: {
            "name": "audiobookshelf",
            "version": self.version,
        }
        self.downloader.fetch_with_retries.return_value = response
        self.downloader.download_and_extract.side_effect = self.download
        self.downloads, self.builds, self.executed = [], [], []
        self.expected_restored_digest = None
        self.enterContext(patch.object(installer, "_check_node"))
        self.enterContext(
            patch.object(installer, "_build_candidate", side_effect=self.build)
        )
        self.probe = self.enterContext(
            patch.object(installer, "_smoke_candidate", side_effect=self.smoke)
        )
        self.enterContext(
            patch.object(installer, "install_cache_enabled", return_value=True)
        )
        self.enterContext(
            patch.object(installer, "install_cache_root", return_value=self.cache.root)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )

    @staticmethod
    def file_snapshot(path):
        info = path.lstat()
        return (
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            path.read_bytes(),
        )

    def assert_application_data_unchanged(self):
        self.assertEqual(
            self.data, {path: self.file_snapshot(path) for path in self.data}
        )

    @staticmethod
    def source_sha(commit):
        return hashlib.sha256(
            ("official-fixture-archive:" + commit).encode()
        ).hexdigest()

    def advance(self, commit="b" * 40, version="2.38.0"):
        self.head, self.version = commit, version
        self.versions[commit] = version

    def source(self, root, commit):
        root = Path(root)
        for directory, name in (
            (root, "audiobookshelf"),
            (root / "client", "audiobookshelf-client"),
        ):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "package.json").write_text(
                json.dumps({"name": name, "version": self.versions[commit]})
            )
            (directory / "package-lock.json").write_text('{"lockfileVersion":3}')
        (root / "fixture-source.txt").write_text(commit)

    def download(self, url, target, **options):
        self.assertTrue(
            url.startswith("https://github.com/audiobookshelf/audiobookshelf/archive/")
        )
        commit = url.rsplit("/", 1)[1].removesuffix(".tar.gz")
        self.assertIn(commit, self.versions)
        self.downloads.append(
            (commit, options["cache_read"], options["expected_sha256"])
        )
        actual = self.source_sha(commit)
        if options["expected_sha256"] and options["expected_sha256"] != actual:
            return False, "fixture source digest mismatch"
        options["verified_content_sha256"](actual)
        self.source(target, commit)
        return True, None

    def build(self, root, env, expected_version):
        root = Path(root)
        commit = (root / "fixture-source.txt").read_text()
        self.assertEqual(self.versions[commit], expected_version)
        self.assertEqual("production", env["NODE_ENV"])
        self.assertEqual("/audiobookshelf", env["ROUTER_BASE_PATH"])
        self.builds.append(commit)
        payloads = {
            "dist-server/index.js": b"'use strict'; module.exports = "
            + json.dumps({"fixture_commit": commit}).encode()
            + b";\n",
            "client/dist/index.html": b"<html>fixture client "
            + commit.encode()
            + b"</html>",
            "node_modules/sqlite3/package.json": b'{"name":"sqlite3","version":"5.1.7","main":"lib/sqlite3.js"}',
            "node_modules/sqlite3/lib/sqlite3.js": b"module.exports = {fixture: true};\n",
            "node_modules/sqlite3/build/Release/node_sqlite3.node": b"\x7fELFfixture-native-"
            + commit.encode(),
        }
        for relative, payload in payloads.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

    def smoke(self, root, _env):
        root = Path(root)
        digest = installer.payload_digest(self.cache, root)
        if self.expected_restored_digest is not None:
            self.assertEqual(
                self.expected_restored_digest,
                digest,
                "No native SQLite probe may execute an unbound copied artifact",
            )
        commit = (root / "fixture-source.txt").read_text()
        self.assertTrue(
            (root / "node_modules/sqlite3/build/Release/node_sqlite3.node")
            .read_bytes()
            .startswith(b"\x7fELFfixture-native-")
        )
        self.assertTrue(installer.audiobookshelf_runtime_ready(root))
        self.executed.append((commit, digest))

    def install(self, **kwargs):
        return installer.install_audiobookshelf_runtime(
            self.config,
            downloader=self.downloader,
            install_state=self.state,
            cache=self.cache,
            compatibility=kwargs.pop("compatibility", self.compatibility),
            **kwargs,
        )

    def remember(self):
        return installer.remember_audiobookshelf_runtime(
            self.config,
            install_state=self.state,
            cache=self.cache,
            compatibility=self.compatibility,
        )

    def receipt(self):
        return self.state.read("audiobookshelf", self.runtime)

    def artifact(self):
        return self.cache.artifacts / "audiobookshelf" / self.receipt()["cache_key"]

    def forget_authority(self):
        for path in (self.root / "runtime-installations").glob("audiobookshelf-*.json"):
            path.unlink()

    def offline(self):
        for name in (
            "get_latest_release",
            "fetch_github_release_info",
            "get_ref_commit_sha",
            "fetch_with_retries",
        ):
            getattr(self.downloader, name).side_effect = AssertionError(
                "Disposable-runtime recovery must not resolve moving metadata"
            )

    def recreate(self):
        shutil.rmtree(self.runtime)
        self.downloads.clear()
        self.builds.clear()
        self.executed.clear()
        self.probe.reset_mock()
        for name in (
            "get_latest_release",
            "fetch_github_release_info",
            "get_ref_commit_sha",
            "fetch_with_retries",
        ):
            getattr(self.downloader, name).reset_mock()

    def test_first_release_binds_version_tag_commit_source_and_complete_payload(self):
        result = self.install()
        receipt = self.receipt()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual("release", receipt["identity"]["source_kind"])
        self.assertEqual("2.37.1", receipt["identity"]["version"])
        self.assertEqual("v2.37.1", receipt["identity"]["release_tag"])
        self.assertEqual("a" * 40, receipt["identity"]["commit_sha"])
        self.assertEqual(self.source_sha("a" * 40), receipt["package_sha256"])
        self.assertEqual([("a" * 40, False, None)], self.downloads)
        self.assertEqual(
            installer.payload_digest(self.cache, self.runtime),
            receipt["artifact_manifest_sha256"],
        )
        self.assertTrue(self.artifact().is_dir())
        self.assertEqual(1, len(self.executed))

    def test_latest_recreation_restores_offline_without_metadata_or_npm_build(self):
        self.install()
        accepted = self.receipt()
        self.recreate()
        self.advance()
        self.offline()
        self.downloader.download_and_extract.side_effect = AssertionError("download")
        self.expected_restored_digest = accepted["artifact_manifest_sha256"]
        result = self.install()
        self.assertEqual("restored", result["runtime_cache_status"])
        self.assertEqual(accepted["identity"], self.receipt()["identity"])
        self.assertEqual([("a" * 40, self.expected_restored_digest)], self.executed)
        self.assertFalse(self.downloads or self.builds)

    def test_branch_recreation_uses_accepted_commit_not_current_remote_head(self):
        self.config.update(branch_enabled=True, branch="master")
        self.install()
        accepted = self.receipt()
        self.recreate()
        self.advance(version="2.37.1")
        self.offline()
        self.expected_restored_digest = accepted["artifact_manifest_sha256"]
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertEqual("branch", self.receipt()["identity"]["source_kind"])
        self.assertEqual("a" * 40, self.receipt()["identity"]["commit_sha"])
        self.assertFalse(self.builds or self.downloads)

    def test_cache_clear_leaves_live_program_and_accepted_selection_untouched(self):
        self.install()
        accepted = self.receipt()
        program = (self.runtime / "dist-server/index.js").read_bytes()
        shutil.rmtree(self.cache.artifacts / "audiobookshelf")
        self.builds.clear()
        self.executed.clear()
        self.offline()
        result = self.install()
        self.assertEqual("reused", result["runtime_cache_status"])
        self.assertEqual(program, (self.runtime / "dist-server/index.js").read_bytes())
        self.assertEqual(accepted, self.receipt())
        self.assertFalse(self.builds or self.executed)

    def test_pruned_cache_rebuilds_exact_accepted_latest_release_and_archive_hash(self):
        self.install()
        accepted = self.receipt()
        shutil.rmtree(self.cache.artifacts / "audiobookshelf")
        self.recreate()
        self.advance()
        self.offline()
        result = self.install()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual([("a" * 40, True, accepted["package_sha256"])], self.downloads)
        self.assertEqual(accepted["identity"], self.receipt()["identity"])

    def test_pruned_branch_cache_rebuilds_without_package_or_branch_head_lookup(self):
        self.config.update(branch_enabled=True, branch="master")
        self.install()
        accepted = self.receipt()
        shutil.rmtree(self.cache.artifacts / "audiobookshelf")
        self.recreate()
        self.advance()
        self.offline()
        self.assertEqual("built", self.install()["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual(accepted["identity"], self.receipt()["identity"])

    def test_changed_node_abi_rebuilds_accepted_source_without_probing_old_cache(self):
        self.install()
        accepted = self.receipt()
        self.recreate()
        self.advance()
        self.offline()
        changed = {**self.compatibility, "node_abi": "different-node24-abi"}
        self.assertEqual(
            "built", self.install(compatibility=changed)["runtime_cache_status"]
        )
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual(1, len(self.executed))
        self.assertEqual(changed, self.receipt()["compatibility"])
        self.assertEqual(accepted["identity"], self.receipt()["identity"])

    def test_manual_force_resolves_new_release_while_selector_change_pins_source(self):
        self.install()
        self.advance()
        result = self.install(force=True)
        self.assertEqual("2.38.0", result["version"])
        self.assertEqual("b" * 40, self.receipt()["identity"]["commit_sha"])
        self.config.update(commit_sha="b" * 40)
        self.assertEqual("built", self.install()["runtime_cache_status"])
        self.assertEqual("commit", self.receipt()["identity"]["source_kind"])
        self.assertEqual("commit:" + "b" * 40, self.receipt()["selector"])

    def test_unbound_coherent_artifact_cannot_be_used_as_offline_authority(self):
        self.install()
        artifact = self.artifact()
        self.forget_authority()
        self.recreate()
        self.downloader.get_latest_release.side_effect = None
        self.downloader.get_latest_release.return_value = (None, "offline")
        with self.assertRaises(installer.AudiobookshelfInstallError):
            self.install()
        self.assertTrue(artifact.exists())
        self.assertIsNone(self.receipt())
        self.assertFalse(self.builds or self.executed)

    def test_partial_owned_legacy_marker_pins_rebuild_without_resolving_latest(self):
        self.install()
        self.forget_authority()
        (self.runtime / "dist-server/index.js").unlink()
        (self.runtime / "node_modules/sqlite3/build/Release/node_sqlite3.node").unlink()
        self.assertFalse(installer.audiobookshelf_runtime_ready(self.runtime))
        self.assertTrue(installer.audiobookshelf_runtime_owned(self.runtime))
        self.builds.clear()
        self.downloads.clear()
        self.executed.clear()
        self.probe.reset_mock()
        self.advance()
        self.offline()
        with patch.object(
            installer, "_resolve_target", side_effect=AssertionError("moving lookup")
        ) as resolve:
            result = self.install()
        resolve.assert_not_called()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual([("a" * 40, False, None)], self.downloads)
        self.assertEqual("a" * 40, self.receipt()["identity"]["commit_sha"])
        self.assertEqual("2.37.1", self.receipt()["identity"]["version"])
        self.assertEqual(self.source_sha("a" * 40), self.receipt()["package_sha256"])
        self.probe.assert_called_once()
        self.assertNotEqual(self.runtime, Path(self.probe.call_args.args[0]))

    def test_explicit_force_same_commit_builds_instead_of_restoring_artifact(self):
        self.install()
        accepted = self.receipt()
        self.assertTrue(self.artifact().is_dir())
        self.builds.clear()
        self.downloads.clear()
        self.executed.clear()
        self.probe.reset_mock()
        self.downloader.get_latest_release.reset_mock()
        with patch.object(
            self.cache, "restore_artifact", wraps=self.cache.restore_artifact
        ) as restore:
            result = self.install(force=True)
        restore.assert_not_called()
        self.downloader.get_latest_release.assert_called_once()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual(1, len(self.downloads))
        self.assertEqual("a" * 40, self.downloads[0][0])
        self.assertIn(self.downloads[0][2], (None, accepted["package_sha256"]))
        self.assertEqual(self.source_sha("a" * 40), self.receipt()["package_sha256"])
        self.assertEqual(accepted["identity"], self.receipt()["identity"])
        self.probe.assert_called_once()

    def test_self_consistent_cache_poison_is_rejected_before_any_native_probe(self):
        self.install()
        accepted = self.receipt()
        artifact = self.artifact()
        native = artifact / "files/node_modules/sqlite3/build/Release/node_sqlite3.node"
        native.write_bytes(b"\x7fELFuntrusted-native")
        manifest_path = artifact / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        manifest_path.write_text(json.dumps(manifest))
        self.recreate()
        self.downloader.download_and_extract.side_effect = None
        self.downloader.download_and_extract.return_value = (False, "offline")
        with self.assertRaises(installer.AudiobookshelfInstallError):
            self.install()
        self.assertFalse(self.executed or self.builds)
        self.probe.assert_not_called()
        self.assertEqual(accepted, self.receipt())

    def test_payload_mutated_after_cache_copy_is_not_executed_or_accepted(self):
        self.install()
        accepted = self.receipt()
        self.recreate()
        original = self.cache.restore_artifact

        def mutate(service, key, target):
            success, error = original(service, key, target)
            if success:
                Path(target, "dist-server/index.js").write_text("untrusted copied JS")
            return success, error

        self.downloader.download_and_extract.side_effect = None
        self.downloader.download_and_extract.return_value = (False, "offline")
        with patch.object(self.cache, "restore_artifact", side_effect=mutate):
            with self.assertRaises(installer.AudiobookshelfInstallError):
                self.install()
        self.assertFalse(self.executed or self.builds)
        self.probe.assert_not_called()
        self.assertEqual(accepted, self.receipt())

    def test_missing_source_digest_callback_never_builds_or_accepts_first_source(self):
        def unsigned(_url, target, **_options):
            self.source(target, self.head)
            return True, None

        self.downloader.download_and_extract.side_effect = unsigned
        with self.assertRaises(installer.AudiobookshelfInstallError):
            self.install()
        self.assertIsNone(self.receipt())
        self.assertFalse(self.executed or self.builds)
        self.probe.assert_not_called()

    def test_bound_archive_digest_failure_preserves_the_accepted_target(self):
        self.install()
        accepted = self.receipt()
        shutil.rmtree(self.cache.artifacts / "audiobookshelf")
        self.recreate()
        self.downloader.download_and_extract.side_effect = None
        self.downloader.download_and_extract.return_value = (
            False,
            "accepted source hash mismatch",
        )
        with self.assertRaises(installer.AudiobookshelfInstallError):
            self.install()
        self.assertFalse(self.executed or self.builds)
        self.assertEqual(accepted, self.receipt())

    def test_receipt_write_failure_rolls_program_back_without_advancing_identity(self):
        self.install()
        accepted = self.receipt()
        original = (self.runtime / "dist-server/index.js").read_bytes()
        self.advance()
        with patch.object(
            self.state,
            "write",
            side_effect=RuntimeInstallStateError("receipt unavailable"),
        ):
            with self.assertRaisesRegex(
                installer.AudiobookshelfInstallError, "receipt unavailable"
            ):
                self.install(force=True)
        self.assertEqual(original, (self.runtime / "dist-server/index.js").read_bytes())
        self.assertEqual(accepted, self.receipt())

    def test_validation_failure_does_not_stop_or_replace_the_previous_runtime(self):
        self.install()
        accepted = self.receipt()
        before = (self.runtime / "dist-server/index.js").read_bytes()
        self.advance()
        activate = Mock()
        with patch.object(
            installer,
            "_smoke_candidate",
            side_effect=installer.AudiobookshelfInstallError("native probe failed"),
        ):
            with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "native"):
                self.install(force=True, before_activate=activate)
        activate.assert_not_called()
        self.assertEqual(before, (self.runtime / "dist-server/index.js").read_bytes())
        self.assertEqual(accepted, self.receipt())

    def test_safe_legacy_adoption_qualifies_native_payload_without_network_or_build(
        self,
    ):
        self.install()
        self.forget_authority()
        self.builds.clear()
        self.downloads.clear()
        self.executed.clear()
        self.offline()
        result = self.remember()
        self.assertEqual("reused", result["runtime_cache_status"])
        self.assertEqual("a" * 40, self.receipt()["identity"]["commit_sha"])
        self.assertIsNotNone(self.receipt()["artifact_manifest_sha256"])
        self.assertEqual(1, len(self.executed))
        self.assertFalse(self.downloads or self.builds)

    def test_unsafe_healthy_legacy_runtime_remains_uncached_without_root_native_probe(
        self,
    ):
        self.install()
        self.forget_authority()
        shutil.rmtree(self.cache.artifacts / "audiobookshelf")
        legacy = self.runtime / "node_modules/sqlite3/build/Release/node_sqlite3.node"
        legacy.chmod(0o664)
        before = self.file_snapshot(legacy)
        self.builds.clear()
        self.downloads.clear()
        self.executed.clear()
        self.probe.reset_mock()
        self.offline()
        self.assertEqual("reused_uncached", self.remember()["runtime_cache_status"])
        self.assertEqual("reused_uncached", self.install()["runtime_cache_status"])
        self.assertIsNone(self.receipt()["cache_key"])
        self.assertIsNone(self.receipt()["artifact_manifest_sha256"])
        self.assertEqual(before, self.file_snapshot(legacy))
        self.assertFalse(self.builds or self.downloads or self.executed)
        self.probe.assert_not_called()

    def test_only_new_candidate_archive_permissions_are_normalized_before_probe(self):
        def archive_modes(url, target, **options):
            result = self.download(url, target, **options)
            Path(target, "fixture-source.txt").chmod(0o664)
            return result

        def smoke(root, env):
            self.assertEqual(
                0o644, Path(root, "fixture-source.txt").stat().st_mode & 0o777
            )
            self.smoke(root, env)

        self.downloader.download_and_extract.side_effect = archive_modes
        with patch.object(installer, "_smoke_candidate", side_effect=smoke):
            self.install()
        self.assertIsNotNone(self.receipt()["artifact_manifest_sha256"])

    def test_changed_abi_rebuilds_source_only_legacy_receipt_without_old_native_probe(
        self,
    ):
        self.install()
        self.forget_authority()
        shutil.rmtree(self.cache.artifacts / "audiobookshelf")
        legacy = self.runtime / "node_modules/sqlite3/build/Release/node_sqlite3.node"
        legacy.chmod(0o664)
        self.assertEqual("reused_uncached", self.remember()["runtime_cache_status"])
        accepted = self.receipt()
        self.assertIsNone(accepted["artifact_manifest_sha256"])
        before = self.file_snapshot(legacy)
        self.builds.clear()
        self.downloads.clear()
        self.executed.clear()
        self.probe.reset_mock()
        self.advance()
        self.offline()
        changed = {**self.compatibility, "node_abi": "changed-legacy-node-abi"}
        before_activate = Mock(
            side_effect=lambda: self.assertEqual(before, self.file_snapshot(legacy))
        )

        result = self.install(compatibility=changed, before_activate=before_activate)

        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(["a" * 40], self.builds)
        self.assertEqual([("a" * 40, False, None)], self.downloads)
        self.probe.assert_called_once()
        self.assertNotEqual(self.runtime, Path(self.probe.call_args.args[0]))
        before_activate.assert_called_once_with()
        self.assertEqual(accepted["identity"], self.receipt()["identity"])
        self.assertEqual(changed, self.receipt()["compatibility"])
        self.assertIsNotNone(self.receipt()["artifact_manifest_sha256"])

    def test_source_change_during_build_cannot_stop_or_replace_the_old_runtime(self):
        self.install()
        accepted = self.receipt()
        self.advance()
        activate = Mock()

        def mutate(root, env, version):
            self.build(root, env, version)
            self.config["commit_sha"] = "c" * 40

        with patch.object(installer, "_build_candidate", side_effect=mutate):
            with self.assertRaisesRegex(
                installer.AudiobookshelfInstallError, "changed"
            ):
                self.install(force=True, before_activate=activate)
        activate.assert_not_called()
        self.assertEqual(accepted, self.receipt())

    def test_operator_payload_change_during_build_is_preserved_without_activation(self):
        self.install()
        accepted = self.receipt()
        self.advance()
        activate = Mock()

        def mutate(root, env, version):
            self.build(root, env, version)
            (self.runtime / "dist-server/index.js").write_text("operator replacement")

        with patch.object(installer, "_build_candidate", side_effect=mutate):
            with self.assertRaisesRegex(
                installer.AudiobookshelfInstallError, "changed"
            ):
                self.install(force=True, before_activate=activate)
        activate.assert_not_called()
        self.assertEqual(
            "operator replacement", (self.runtime / "dist-server/index.js").read_text()
        )
        self.assertEqual(accepted, self.receipt())

    def test_activation_callback_cannot_redirect_a_prepared_runtime(self):
        self.install()
        accepted = self.receipt()
        self.advance()
        other = self.root / "unrelated-runtime"

        def redirect():
            self.config["runtime_dir"] = str(other)

        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "changed"):
            self.install(force=True, before_activate=redirect)
        self.assertFalse(other.exists())
        self.assertEqual(accepted, self.receipt())

    def test_unreadable_authority_never_falls_back_to_moving_release_lookup(self):
        self.install()
        authority = next(
            (self.root / "runtime-installations").glob("audiobookshelf-*.json")
        )
        authority.write_text("retained invalid authority")
        self.recreate()
        self.offline()
        with self.assertRaises(installer.AudiobookshelfInstallError):
            self.install()
        self.assertFalse(self.downloads or self.builds or self.executed)
        self.assertEqual("retained invalid authority", authority.read_text())
