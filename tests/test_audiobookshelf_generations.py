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
from utils.runtime_install_state import RuntimeInstallStateError


class AudiobookshelfGenerationsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = fixtures.AudiobookshelfRuntimeCacheTests()
        self.addCleanup(fixture.doCleanups)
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

    def test_fresh_three_uses_paired_runtime_and_offline_cache(self):
        self.fresh()
        self.assertEqual("3.0.1", self.status()["available_version"])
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
        self.assertEqual("2.39.0", self.status()["available_version"])
        installed = self.fixture.install(force=True)
        self.assertEqual("2.39.0", installed["version"])
        self.assertEqual("latest", self.fixture.receipt()["selector"])
        self.assertTrue(self.status()["installed"])
        self.assertFalse(self.archives)
        self.fixture.recreate()
        self.client.get_ref_commit_sha.return_value = ("f" * 40, None)
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "commit"):
            self.fixture.install(force=True)

    def test_tag_or_commit_can_opt_in_but_moving_branch_cannot(self):
        self.config.update(branch_enabled=True, branch="master")
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "Back up"):
            self.status()
        with self.assertRaisesRegex(installer.AudiobookshelfInstallError, "Back up"):
            self.fixture.install(force=True)
        self.assertFalse(self.fixture.downloads)
        self.config.update(commit_sha=self.fixture.head)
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
