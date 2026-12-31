"""Generation selection and the paired React artifact share one transaction."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_audiobookshelf_runtime_cache as fixtures
from utils import audiobookshelf_client as react
from utils import audiobookshelf_installer as installer
from utils.audiobookshelf_settings import audiobookshelf_launch_config
from utils.major_updates import MajorUpdateRequired, major_update_scope
from utils.runtime_install_state import RuntimeInstallStateError


class InterruptedSwap(BaseException):
    """Model controller loss without running the ordinary exception handler."""


class AudiobookshelfGenerationsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = fixtures.AudiobookshelfRuntimeCacheTests()
        # A nested TestCase has no result object. Register its assertions and
        # cleanup on this test so failures are reported with their tracebacks.
        fixture.addCleanup = self.addCleanup
        fixture.setUp()
        self.runtime = fixture.runtime
        self.config = fixture.config
        self.config["repo_owner"] = "advplyr"
        self.client = fixture.downloader
        self.tag = "v1.1.0"
        self.digest = "d" * 64
        self.url = (
            "https://github.com/audiobookshelf/audiobookshelf-client-react/"
            "releases/download/v1.1.0/audiobookshelf-client-runtime.tar.gz"
        )
        self.asset = {
            "name": "audiobookshelf-client-runtime.tar.gz",
            "digest": "sha256:" + self.digest,
            "browser_download_url": self.url,
            "state": "uploaded",
        }
        self.client_release = {
            "tag_name": self.tag,
            "draft": False,
            "assets": [self.asset],
        }
        self.package = {
            "name": "audiobookshelf",
            "version": "3.0.1",
            "clientReactRelease": self.tag,
        }
        self.client.fetch_with_retries.return_value.json.side_effect = (
            lambda: self.package
        )
        self.client.fetch_github_release_info.side_effect = self.release
        self.client.download_and_extract.side_effect = self.download
        self.archives = []
        self.rewrite = self.enterContext(
            patch.object(installer, "_run", side_effect=self.prepare)
        )
        self.fixture.advance(version="3.0.1")

    def release(self, owner, repo, tag):
        self.assertEqual(owner, "audiobookshelf")
        if repo == "audiobookshelf-client-react":
            self.assertEqual(tag, self.tag)
            return self.client_release, None
        self.assertEqual(repo, "audiobookshelf")
        return {"tag_name": tag, "prerelease": False, "draft": False}, None

    def fresh(self):
        # Preserve the existing fixture's data, but use empty paths for this install.
        shutil.rmtree(self.runtime)
        self.config.update(
            config_dir=str(self.fixture.root / "new-config"),
            metadata_dir=str(self.fixture.root / "new-metadata"),
        )

    def manifests(self, root, base):
        for name, value in (
            ("routes-manifest.json", {"basePath": base}),
            ("required-server-files.json", {"config": {"basePath": base}}),
        ):
            path = root / ".next" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))

    def populate_client(self, root):
        client = root / "client-react"
        for path, contents in (
            (
                "package.json",
                '{"name":"audiobookshelf-client-react","version":"1.1.0"}',
            ),
            ("node_modules/next/package.json", '{"name":"next"}'),
            ("next.config.mjs", "fixture config"),
            ("scripts/rewriteBuildBasePath.mjs", "fixture rewrite"),
            (".next/BUILD_ID", "fixture"),
            (".next/server/index.js", "fixture server"),
            (".next/static/asset.js", "fixture static"),
            ("public/logo.svg", "fixture public"),
        ):
            target = client / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
        self.manifests(client, "/__ABS_BASE_PATH__")

    def download(self, url, target, **options):
        root = Path(target)
        if url != self.url:
            result = self.fixture.download(url, target, **options)
            if self.fixture.versions[
                (root / "fixture-source.txt").read_text()
            ].startswith("3."):
                shutil.rmtree(root / "client")
                (root / "package.json").write_text(json.dumps(self.package))
            return result
        self.archives.append(url)
        self.assertEqual(options["expected_sha256"], self.digest)
        self.assertNotIn("Authorization", options["headers"])
        with tempfile.TemporaryDirectory(dir=self.fixture.root) as temp:
            stage = Path(temp)
            self.populate_client(stage)
            self.assertTrue(options["staging_validator"](stage)[0])
            (stage / "client-react").rename(root / "client-react")
        options["verified_content_sha256"](self.digest)
        return True, None

    def prepare(self, command, cwd, env, **_):
        self.assertEqual("node", command[0])
        self.assertIn("rewriteBuildBasePath", command[-1])
        self.assertEqual("client-react", cwd.name)
        self.assertEqual("/audiobookshelf", env["ROUTER_BASE_PATH"])
        self.manifests(cwd, env["ROUTER_BASE_PATH"])

    def status(self):
        with patch.object(
            installer, "runtime_install_state", return_value=self.fixture.state
        ):
            return installer.audiobookshelf_target_status(
                self.config, downloader=self.client
            )

    def accepted_two(self):
        self.fixture.advance(commit="a" * 40, version="2.37.1")
        self.fixture.install()
        self.assertEqual("2.37.1", self.fixture.receipt()["identity"]["version"])
        return self.fixture.receipt()

    def interrupt_swap(
        self, *, accepted=False, same_major=False, previously_pinned=False
    ):
        if previously_pinned:
            self.config.update(release_version_enabled=True, release_version="v2.37.1")
        old = self.accepted_two()
        if previously_pinned:
            self.config["release_version_enabled"] = False
            self.fixture.remember()
            old = self.fixture.receipt()
            self.assertEqual("latest", old["selector"])
            self.assertEqual(
                "v2.37.1", installer._metadata(self.runtime)["install_selector"]
            )
        if not same_major:
            self.config.update(release_version_enabled=True, release_version="v3.0.1")
        self.fixture.advance(version="2.38.0" if same_major else "3.0.1")
        write = self.fixture.state.write

        def interrupt(*args, **kwargs):
            if accepted:
                write(*args, **kwargs)
            raise InterruptedSwap

        with patch.object(self.fixture.state, "write", side_effect=interrupt):
            with self.assertRaises(InterruptedSwap):
                self.fixture.install(force=True)
        (journal,) = (self.fixture.cache.root / "transactions").glob("program-*.json")
        record = json.loads(journal.read_bytes())
        self.assertEqual("activated", record["state"])
        self.assertEqual(
            self.fixture.head, (self.runtime / "fixture-source.txt").read_text()
        )
        self.assertEqual(accepted, old != self.fixture.receipt())
        self.fixture.probe.reset_mock()
        self.client.download_and_extract.reset_mock()
        return journal, Path(record["previous"])

    def assert_recovered(self, receipt, journal, previous):
        self.assertEqual(receipt, self.fixture.receipt())
        self.assertEqual(
            receipt["artifact_manifest_sha256"],
            installer.payload_digest(self.fixture.cache, self.runtime),
        )
        self.assertFalse(journal.exists())
        self.assertFalse(previous.exists())
        self.fixture.assert_application_data_unchanged()

    def test_interrupted_major_change_restores_accepted_two_before_reuse(self):
        journal, previous = self.interrupt_swap()
        accepted = self.fixture.receipt()
        self.assertFalse(self.fixture.remember())  # The operator still selected 3.x.
        self.assert_recovered(accepted, journal, previous)
        self.fixture.probe.assert_not_called()
        self.client.download_and_extract.assert_not_called()
        self.assertEqual("3.0.1", self.fixture.install()["version"])

    def test_interrupted_latest_change_uses_exact_accepted_commit_offline(self):
        journal, previous = self.interrupt_swap(same_major=True)
        accepted = self.fixture.receipt()
        self.fixture.offline()
        self.assertEqual("2.37.1", self.fixture.install()["version"])
        self.assert_recovered(accepted, journal, previous)
        self.fixture.probe.assert_not_called()
        self.client.download_and_extract.assert_not_called()

    def test_interrupted_latest_update_restores_reselected_pinned_payload(self):
        journal, previous = self.interrupt_swap(same_major=True, previously_pinned=True)
        accepted = self.fixture.receipt()
        self.fixture.offline()
        self.assertEqual("2.37.1", self.fixture.remember()["version"])
        self.assert_recovered(accepted, journal, previous)
        self.client.download_and_extract.assert_not_called()
        self.fixture.probe.assert_not_called()

    def test_interrupted_after_receipt_keeps_verified_three_and_finishes_cleanup(self):
        journal, previous = self.interrupt_swap(accepted=True)
        accepted = self.fixture.receipt()
        self.fixture.offline()
        self.assertEqual("3.0.1", self.fixture.remember()["version"])
        self.assert_recovered(accepted, journal, previous)
        self.assertEqual("3.0.1", self.fixture.install()["version"])
        self.client.download_and_extract.assert_not_called()

    def test_interrupted_cleanup_never_restores_a_partially_deleted_previous(self):
        journal, previous = self.interrupt_swap(accepted=True)
        record = json.loads(journal.read_bytes())
        record["state"] = "committing"
        journal.write_text(json.dumps(record))
        (previous / "dist-server/index.js").unlink()
        accepted = self.fixture.receipt()
        self.fixture.offline()
        self.assertEqual("3.0.1", self.fixture.install()["version"])
        self.assert_recovered(accepted, journal, previous)
        self.client.download_and_extract.assert_not_called()

    def test_missing_receipt_cannot_authorize_adoption_during_interrupted_swap(self):
        journal, previous = self.interrupt_swap()
        self.fixture.forget_authority()
        self.assert_swap_held(journal, previous)

    def test_tampered_new_program_never_restores_two_over_accepted_three(self):
        journal, previous = self.interrupt_swap(accepted=True)
        (self.runtime / "dist-server/index.js").write_text("changed new program")
        self.assert_swap_held(journal, previous)

    def test_receipt_error_after_publication_never_rolls_back_to_two(self):
        self.accepted_two()
        self.config.update(release_version_enabled=True, release_version="v3.0.1")
        self.fixture.advance(version="3.0.1")
        write = self.fixture.state.write

        def published_then_failed(*args, **kwargs):
            write(*args, **kwargs)
            raise RuntimeInstallStateError("receipt acknowledgement unavailable")

        with patch.object(
            self.fixture.state, "write", side_effect=published_then_failed
        ):
            with self.assertRaises(installer.AudiobookshelfInstallError):
                self.fixture.install(force=True)
        accepted = self.fixture.receipt()
        self.assertEqual("3.0.1", accepted["identity"]["version"])
        self.assertEqual(
            accepted["artifact_manifest_sha256"],
            installer.payload_digest(self.fixture.cache, self.runtime),
        )
        self.fixture.offline()
        self.assertEqual("3.0.1", self.fixture.install()["version"])
        self.assertEqual(accepted, self.fixture.receipt())
        self.fixture.assert_application_data_unchanged()

    def test_missing_target_between_renames_restores_previous_before_snapshot(self):
        accepted = self.accepted_two()
        transaction = installer.DirectoryReleaseTransaction(
            str(self.runtime), "Audiobookshelf"
        )
        transaction.prepare()
        transaction._write_journal("activating")
        self.runtime.rename(transaction.previous)
        self.fixture.offline()
        self.client.download_and_extract.reset_mock()
        self.fixture.probe.reset_mock()
        self.assertEqual("2.37.1", self.fixture.install()["version"])
        self.assert_recovered(accepted, transaction.journal, transaction.previous)
        self.assertFalse(transaction.candidate.exists())
        self.client.download_and_extract.assert_not_called()
        self.fixture.probe.assert_not_called()

    def interrupt_overlay_removal(self):
        accepted = self.accepted_two()
        transaction = installer.DirectoryReleaseTransaction(
            str(self.runtime), "Audiobookshelf"
        )
        transaction.prepare()
        (transaction.candidate / "candidate.txt").write_text("not yet activated")

        def partial_removal(target):
            self.assertEqual(self.runtime, target)
            (target / ".dumb-audiobookshelf.json").unlink()
            shutil.rmtree(target / "client")
            raise InterruptedSwap

        # Exercise the real rollback copy and journal transition, without
        # depending on whether the test filesystem itself raises EXDEV.
        with patch(
            "utils.transactional_install._guarded_rmtree", side_effect=partial_removal
        ):
            with self.assertRaises(InterruptedSwap):
                transaction._activate_overlay_fallback()
        self.assertEqual(
            "replacing_overlay_target",
            json.loads(transaction.journal.read_bytes())["state"],
        )
        self.assertFalse(installer.audiobookshelf_runtime_owned(self.runtime))
        self.assertEqual(
            accepted["artifact_manifest_sha256"],
            installer.payload_digest(self.fixture.cache, transaction.previous),
        )
        self.fixture.offline()
        self.client.download_and_extract.reset_mock()
        self.fixture.probe.reset_mock()
        return transaction, accepted

    def assert_overlay_restored(self, operation):
        transaction, accepted = self.interrupt_overlay_removal()
        self.assertEqual("2.37.1", operation()["version"])
        self.assert_recovered(accepted, transaction.journal, transaction.previous)
        self.assertFalse(transaction.candidate.exists())
        self.client.download_and_extract.assert_not_called()
        self.fixture.probe.assert_not_called()

    def restored_overlay(self):
        transaction, receipt = self.interrupt_overlay_removal()
        # A second crash after the restore rename but before journal cleanup.
        shutil.rmtree(self.runtime)
        transaction.previous.rename(self.runtime)
        return transaction, receipt

    def test_restored_overlay_can_finish_cleanup_during_remember(self):
        transaction, receipt = self.restored_overlay()
        self.assertEqual("2.37.1", self.fixture.remember()["version"])
        self.assert_recovered(receipt, transaction.journal, transaction.previous)
        self.assertFalse(transaction.candidate.exists())
        self.client.download_and_extract.assert_not_called()

    def test_restored_overlay_can_finish_cleanup_during_install(self):
        transaction, receipt = self.restored_overlay()
        self.assertEqual("2.37.1", self.fixture.install()["version"])
        self.assert_recovered(receipt, transaction.journal, transaction.previous)
        self.assertFalse(transaction.candidate.exists())
        self.client.download_and_extract.assert_not_called()

    def test_restored_overlay_must_match_even_after_candidate_cleanup(self):
        transaction, _ = self.restored_overlay()
        (self.runtime / "dist-server/index.js").write_text("changed")
        self.assert_overlay_held(transaction)
        shutil.rmtree(transaction.candidate)
        self.assert_overlay_held(transaction)

    def test_markerless_overlay_subset_restores_before_remember(self):
        self.assert_overlay_restored(self.fixture.remember)

    def test_markerless_overlay_subset_restores_before_install(self):
        self.assert_overlay_restored(self.fixture.install)

    def assert_overlay_held(self, transaction):
        def evidence():
            return {
                path: self.fixture.file_snapshot(path)
                for root in (
                    self.runtime,
                    transaction.previous,
                    transaction.candidate,
                    transaction.journal.parent,
                )
                for path in root.rglob("*")
                if path.is_file()
            }

        before, receipt = evidence(), self.fixture.receipt()
        for operation in (self.fixture.remember, self.fixture.install):
            with self.assertRaises(installer.AudiobookshelfInstallError):
                operation()
            self.assertEqual(before, evidence())
            self.assertEqual(receipt, self.fixture.receipt())
            self.fixture.assert_application_data_unchanged()
        self.client.download_and_extract.assert_not_called()
        self.fixture.probe.assert_not_called()

    def test_markerless_overlay_must_not_discard_a_changed_file(self):
        transaction, _ = self.interrupt_overlay_removal()
        (self.runtime / "dist-server/index.js").write_text("operator change")
        self.assert_overlay_held(transaction)

    def test_markerless_overlay_must_not_discard_an_unrelated_file(self):
        transaction, _ = self.interrupt_overlay_removal()
        (self.runtime / "dist-server/unrelated.txt").write_text("preserve me")
        self.assert_overlay_held(transaction)

    def test_markerless_overlay_requires_a_matching_journal(self):
        transaction, _ = self.interrupt_overlay_removal()
        transaction.journal.unlink()
        self.assert_overlay_held(transaction)

    def test_markerless_overlay_refuses_an_ordinary_activation_journal(self):
        transaction, _ = self.interrupt_overlay_removal()
        transaction._write_journal("activating")
        self.assert_overlay_held(transaction)

    def test_markerless_overlay_requires_an_accepted_receipt(self):
        transaction, _ = self.interrupt_overlay_removal()
        self.fixture.forget_authority()
        self.assert_overlay_held(transaction)

    def test_markerless_overlay_requires_the_exact_accepted_payload(self):
        transaction, accepted = self.interrupt_overlay_removal()
        self.fixture.state.write(
            "audiobookshelf",
            self.runtime,
            selector=accepted["selector"],
            identity=accepted["identity"],
            compatibility=accepted["compatibility"],
            artifact_manifest_sha256="0" * 64,
        )
        self.assert_overlay_held(transaction)

    def test_unmatched_previous_payload_blocks_both_paths_without_discarding_evidence(
        self,
    ):
        journal, previous = self.interrupt_swap()
        (previous / "dist-server/index.js").write_text("changed previous")
        self.assert_swap_held(journal, previous)

    def assert_swap_held(self, journal, previous):
        accepted = self.fixture.receipt()
        old = installer.payload_digest(self.fixture.cache, previous)
        live = installer.payload_digest(self.fixture.cache, self.runtime)
        journal_bytes = journal.read_bytes()
        for operation in (self.fixture.remember, self.fixture.install):
            with self.assertRaises(installer.AudiobookshelfInstallError):
                operation()
            self.assertEqual(journal_bytes, journal.read_bytes())
            self.assertEqual(
                old, installer.payload_digest(self.fixture.cache, previous)
            )
            self.assertEqual(
                live, installer.payload_digest(self.fixture.cache, self.runtime)
            )
            self.assertEqual(accepted, self.fixture.receipt())
            self.fixture.assert_application_data_unchanged()
        self.client.download_and_extract.assert_not_called()
        self.fixture.probe.assert_not_called()

    def test_fresh_three_uses_paired_runtime_and_offline_cache(self):
        self.fresh()
        status = self.status()
        self.assertEqual("3.0.1", status["available_version"])
        self.assertNotIn("major_update_version", status)
        result = self.fixture.install()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual([self.url], self.archives)
        self.rewrite.assert_called_once()
        accepted = self.fixture.receipt()
        self.assertEqual(self.digest, accepted["identity"]["client_sha256"])
        self.assertEqual(self.tag, accepted["identity"]["client_release"])
        self.assertTrue(self.status()["installed"])
        self.fixture.recreate()
        self.fixture.offline()
        self.client.download_and_extract.side_effect = AssertionError(
            "unexpected network"
        )
        self.assertEqual("restored", self.fixture.install()["runtime_cache_status"])
        self.assertEqual("reused", self.fixture.install()["runtime_cache_status"])
        self.rewrite.assert_called_once()
        self.assertEqual(accepted["identity"], self.fixture.receipt()["identity"])

    def test_only_three_receives_the_managed_react_path_after_activation(self):
        self.config["env"] = {"REACT_CLIENT_PATH": "/unrelated"}
        with patch(
            "utils.audiobookshelf_settings.shutil.which", return_value="/bin/example"
        ):
            self.assertEqual(
                "",
                audiobookshelf_launch_config(self.config)["env"]["REACT_CLIENT_PATH"],
            )
            self.config.update(release_version_enabled=True, release_version="v3.0.1")
            self.fixture.install()
            self.assertEqual(
                str(self.runtime / "client-react"),
                audiobookshelf_launch_config(self.config)["env"]["REACT_CLIENT_PATH"],
            )
        self.assertEqual("/unrelated", self.config["env"]["REACT_CLIENT_PATH"])

    def test_eviction_keeps_original_server_commit_and_client_digest(self):
        self.fresh()
        self.fixture.install()
        original = self.fixture.receipt()
        shutil.rmtree(self.fixture.artifact())
        self.fixture.recreate()
        self.fixture.advance(commit="c" * 40, version="3.1.0")
        self.fixture.offline()
        result = self.fixture.install()
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(original["identity"], self.fixture.receipt()["identity"])
        self.assertEqual([self.url, self.url], self.archives)

    def test_replaced_client_archive_cannot_override_accepted_digest(self):
        self.fresh()
        self.fixture.install()
        self.asset["digest"] = "sha256:" + "e" * 64
        accepted = self.fixture.receipt()
        before = Mock()
        with self.assertRaisesRegex(
            installer.AudiobookshelfInstallError, "archive changed"
        ):
            self.status()
        with self.assertRaisesRegex(
            installer.AudiobookshelfInstallError, "archive changed"
        ):
            self.fixture.install(force=True, before_activate=before)
        before.assert_not_called()
        self.assertEqual(accepted, self.fixture.receipt())

    def test_fresh_install_rechecks_data_before_activation(self):
        self.fresh()

        def populate():
            config = Path(self.config["config_dir"])
            config.mkdir()
            (config / "absdatabase.sqlite").write_bytes(b"other installation")

        with self.assertRaisesRegex(
            installer.AudiobookshelfInstallError, "matching release"
        ):
            self.fixture.install(before_activate=populate)
        self.assertFalse(self.runtime.exists())
        self.assertIsNone(self.fixture.receipt())

    def test_client_probe_and_rewrite_must_both_succeed(self):
        self.fresh()
        self.rewrite.side_effect = None
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "base path"):
            self.fixture.install()
        self.assertFalse(self.runtime.exists())
        self.assertIsNone(self.fixture.receipt())

    def test_server_checkout_must_match_metadata_before_client_download(self):
        self.fresh()

        def switch_release(url, target, **options):
            result = self.download(url, target, **options)
            package = Path(target) / "package.json"
            package.write_text(
                json.dumps({**self.package, "clientReactRelease": "v1.2.3"})
            )
            return result

        self.client.download_and_extract.side_effect = switch_release
        with self.assertRaisesRegex(
            installer.AudiobookshelfInstallError, "does not match"
        ):
            self.fixture.install()
        self.assertFalse(self.archives)
        self.rewrite.assert_not_called()

    def test_two_latest_never_crosses_major_and_verifies_last_v2_tag(self):
        self.client.get_ref_commit_sha.return_value = (installer._LAST_V2_COMMIT, None)
        self.client.get_ref_commit_sha.side_effect = None
        self.fixture.versions[installer._LAST_V2_COMMIT] = "2.39.0"
        status = self.status()
        self.assertEqual("2.39.0", status["available_version"])
        self.assertEqual("v3.0.1", status["major_update_version"])
        self.client.get_latest_release.assert_called_once()
        self.client.fetch_github_release_info.assert_called_once_with(
            "audiobookshelf", "audiobookshelf", "v2.39.0"
        )
        self.client.fetch_with_retries.assert_not_called()
        with major_update_scope():
            installed = self.fixture.install(force=True)
        self.assertEqual("2.39.0", installed["version"])
        self.assertEqual("latest", self.fixture.receipt()["selector"])
        self.assertNotIn("major_update_version", self.fixture.receipt()["identity"])
        self.assertNotIn("major_update_version", installer._metadata(self.runtime))
        status = self.status()
        self.assertTrue(status["installed"])
        self.assertEqual("v3.0.1", status["major_update_version"])
        self.assertFalse(self.archives)
        self.fixture.recreate()
        self.client.get_ref_commit_sha.return_value = ("f" * 40, None)
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "commit"):
            self.fixture.install(force=True)

    def test_latest_advisory_only_suggests_supported_stable_three(self):
        self.client.get_ref_commit_sha.side_effect = None
        self.client.get_ref_commit_sha.return_value = (installer._LAST_V2_COMMIT, None)
        for version in ("2.39.0", "3.0.1-rc.1", "3.01.0", "4.0.0"):
            with self.subTest(version=version):
                self.fixture.advance(version=version)
                status = self.status()
                self.assertEqual("2.39.0", status["available_version"])
                self.assertNotIn("major_update_version", status)

    def test_returning_a_pin_to_latest_retains_accepted_two_offline(self):
        self.fixture.advance(commit=installer._LAST_V2_COMMIT, version="2.39.0")
        self.config.update(release_version_enabled=True, release_version="v2.39.0")
        self.fixture.install()
        accepted = self.fixture.receipt()["identity"]
        self.assertNotIn("major_update_version", self.status())
        self.client.get_latest_release.assert_not_called()

        self.config.update(release_version_enabled=False, release_version="latest")
        self.fixture.advance(version="3.0.1")
        self.client.get_ref_commit_sha.side_effect = None
        self.client.get_ref_commit_sha.return_value = (installer._LAST_V2_COMMIT, None)
        self.fixture.remember()
        status = self.status()
        self.assertTrue(status["installed"])
        self.assertEqual("2.39.0", status["available_version"])
        self.assertEqual("v3.0.1", status["major_update_version"])
        self.assertEqual("latest", self.fixture.receipt()["selector"])
        self.assertEqual(accepted, self.fixture.receipt()["identity"])
        self.fixture.recreate()
        self.fixture.offline()
        restored = self.fixture.install()
        self.assertEqual("restored", restored["runtime_cache_status"])
        self.assertEqual("2.39.0", restored["version"])
        self.assertEqual(accepted, self.fixture.receipt()["identity"])

    def test_forced_release_review_uses_the_accepted_version_before_staging(self):
        accepted = self.accepted_two()
        self.fixture.recreate()
        self.fixture.advance(version="3.0.1")
        self.config.update(release_version_enabled=True, release_version="v3.0.1")
        status = self.status()
        self.assertFalse(status["installed"])
        self.assertEqual("2.37.1", status["current_package_version"])
        self.assertNotIn("major_update_version", status)
        before = Mock()
        for confirmed in (None, "3.0.0"):
            with self.subTest(confirmed=confirmed), major_update_scope(confirmed):
                with self.assertRaises(MajorUpdateRequired) as raised:
                    self.fixture.install(force=True, before_activate=before)
                self.assertEqual("2.37.1", raised.exception.payload["current_version"])
                self.assertEqual("3.0.1", raised.exception.payload["available_version"])
                before.assert_not_called()
                self.assertFalse(self.fixture.downloads)
                self.assertFalse(self.runtime.exists())
                self.assertEqual(accepted, self.fixture.receipt())
        with major_update_scope("v3.0.1"):
            installed = self.fixture.install(force=True, before_activate=before)
        self.assertEqual("3.0.1", installed["version"])
        before.assert_called_once()

    def test_tag_or_commit_can_opt_in_but_moving_branch_cannot(self):
        self.config.update(branch_enabled=True, branch="master")
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "Back up"):
            self.status()
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "Back up"):
            self.fixture.install(force=True)
        self.assertFalse(self.fixture.downloads)
        self.config.update(commit_sha=self.fixture.head)
        with major_update_scope():
            self.assertEqual("3.0.1", self.fixture.install()["version"])
        self.assertEqual("commit", self.fixture.receipt()["identity"]["source_kind"])
        self.config.update(commit_sha="")
        self.assertEqual("3.0.1", self.fixture.install(force=True)["version"])
        self.assertEqual("branch", self.fixture.receipt()["identity"]["source_kind"])

    def test_explicit_three_upgrade_blocks_downgrade_after_recreation(self):
        self.config.update(release_version_enabled=True, release_version="v3.0.1")
        self.assertEqual("3.0.1", self.fixture.install()["version"])
        accepted = self.fixture.receipt()
        self.fixture.recreate()
        self.config.update(release_version="v2.39.0")
        for operation in (self.status, self.fixture.install):
            with self.assertRaisesRegex(
                installer.AudiobookshelfInstallError, "downgraded"
            ):
                operation()
        self.assertEqual(accepted, self.fixture.receipt())
        self.assertFalse(self.fixture.downloads)

    def test_unidentified_existing_data_is_not_a_fresh_install(self):
        shutil.rmtree(self.runtime)
        for operation in (self.status, self.fixture.install):
            with self.assertRaisesRegex(
                installer.AudiobookshelfInstallError, "matching release"
            ):
                operation()
        self.client.get_latest_release.assert_not_called()
        self.config.update(release_version_enabled=True, release_version="v3.0.1")
        self.assertEqual("3.0.1", self.fixture.install()["version"])

    def test_client_release_and_archive_are_not_selected_by_untrusted_urls(self):
        self.fresh()
        for changes in (
            {"tag_name": "v1.1.1"},
            {"draft": True},
            {"assets": []},
            {"assets": [self.asset, self.asset]},
            {"assets": [{**self.asset, "state": "new"}]},
            {
                "assets": [
                    {
                        **self.asset,
                        "browser_download_url": "https://example.com/runtime.tar.gz",
                    }
                ]
            },
            {"assets": [{**self.asset, "digest": "sha256:invalid"}]},
        ):
            with patch.dict(self.client_release, changes):
                with self.assertRaises(installer.AudiobookshelfInstallError):
                    self.fixture.install()
        for changes in ({"clientReactRelease": "../other"}, {"version": "3.0.0"}):
            with patch.dict(self.package, changes):
                with self.assertRaises(installer.AudiobookshelfInstallError):
                    self.fixture.install()
        self.client.download_and_extract.assert_not_called()
        self.rewrite.assert_not_called()

    def test_archive_errors_never_stop_or_replace_two(self):
        self.config.update(release_version_enabled=True, release_version="v3.0.1")
        marker = self.runtime / ".dumb-audiobookshelf.json"
        previous = marker.read_bytes()
        before = Mock()

        def download(url, target, **options):
            if url == self.url:
                return False, "private upstream detail"
            return self.download(url, target, **options)

        self.client.download_and_extract.side_effect = download
        with self.assertRaisesRegex(
            installer.AudiobookshelfInstallError, "paired"
        ) as failure:
            self.fixture.install(force=True, before_activate=before)
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(previous, marker.read_bytes())
        before.assert_not_called()
        self.rewrite.assert_not_called()

    def test_unexpected_files_links_or_wrong_client_versions_fail_before_rewrite(self):
        identity = {"client_release": self.tag, "client_sha256": self.digest}
        with tempfile.TemporaryDirectory(dir=self.fixture.root) as name:
            root = Path(name)
            self.populate_client(root)
            for extra in (root / "other", root / "client-react" / "link"):
                extra.symlink_to(root / "client-react" / "next.config.mjs")
                self.assertFalse(react._validate_staging(root, identity)[0])
                extra.unlink()
            self.assertFalse(
                react._validate_staging(root, dict(identity, client_release="v1.2.0"))[
                    0
                ]
            )
            self.assertFalse(react.client_ready(root, identity))

    def test_client_receipt_fields_are_scoped_to_audiobookshelf_and_paired(self):
        self.fresh()
        self.fixture.install()
        receipt = self.fixture.receipt()
        for service, change in (
            ("chaptarr", {}),
            ("audiobookshelf", {"client_sha256": "bad"}),
            ("audiobookshelf", {"client_release": "../bad"}),
            ("audiobookshelf", {"version": "2.39.0"}),
        ):
            with self.assertRaises((RuntimeInstallStateError, ValueError)):
                self.fixture.state.validate_target(
                    service,
                    receipt["selector"],
                    {**receipt["identity"], **change},
                    receipt["compatibility"],
                )
