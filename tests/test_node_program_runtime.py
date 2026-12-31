"""Program-only restoration must not adopt state, secrets or untrusted cache bytes."""

import base64
import ast
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import node_program_runtime as installer
from utils.install_cache import InstallCache
from utils.major_updates import (
    MajorUpdateRequired,
    check_major_update,
    major_update_scope,
)
from utils.runtime_install_state import RuntimeInstallState


class NodeProgramRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-node-program-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.program = self.root / "program"
        self.persisted = self.root / "persistent-data"
        self.persisted.mkdir(mode=0o700)
        self.sentinel = self.persisted / "retained.state"
        self.sentinel.write_bytes(b"not program cache material")
        self.sentinel.chmod(0o600)
        self.original_state = self.snapshot(self.sentinel)
        self.addCleanup(
            lambda: self.assertEqual(self.snapshot(self.sentinel), self.original_state)
        )
        self.cache = InstallCache(root=self.root / "cache")
        self.cache.ensure()
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.service = "phalanx_db"
        self.config = {
            "config_dir": str(self.program),
            "process_name": "Fixture program",
            "repo_owner": "godver3",
            "repo_name": "phalanx_db_hyperswarm",
        }
        self.compatibility = {
            "system": "Linux",
            "machine": platform.machine().lower(),
            "builder": "fixture-node-program-v1",
            "abi": "fixture-node24",
            "node_major": 24,
        }
        self.head = "a" * 40
        self.tag = "v0.50"
        self.packages = {self.head: "2.0.0", "b" * 40: "3.0.0"}
        self.downloads, self.builds, self.probes = [], [], []
        self.client = Mock()
        self.client.get_latest_release.side_effect = lambda *_args, **_kwargs: (
            self.tag,
            None,
        )
        self.client.fetch_github_release_info.side_effect = lambda _owner, _repo, tag: (
            {"tag_name": tag, "draft": False, "prerelease": False},
            None,
        )
        self.client.get_ref_commit_sha.side_effect = lambda *_args, **_kwargs: (
            self.head,
            None,
        )
        self.client.get_headers.return_value = {}
        response = Mock()
        response.json.side_effect = lambda: {
            "content": base64.b64encode(
                json.dumps({"version": self.packages[self.head]}).encode()
            ).decode()
        }
        self.client.fetch_with_retries.return_value = response
        self.client.download_and_extract.side_effect = self.download
        self._real_build = installer._build
        self.enterContext(patch.object(installer, "_build", side_effect=self.build))
        self.enterContext(patch.object(installer, "_smoke", side_effect=self.probe))
        self.enterContext(
            patch.object(installer, "install_cache_enabled", return_value=True)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )

    @staticmethod
    def snapshot(path):
        info = path.lstat()
        return (path.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))

    def download(self, url, destination, **kwargs):
        commit = url.rsplit("/", 1)[-1].removesuffix(".tar.gz")
        digest = hashlib.sha256(commit.encode()).hexdigest()
        self.assertEqual(
            kwargs.get("expected_sha256"), digest if kwargs.get("cache_read") else None
        )
        self.downloads.append(commit)
        destination = Path(destination)
        package = {
            "name": "fixture-program",
            "version": self.packages[commit],
            "dependencies": {},
        }
        (destination / "package.json").write_text(json.dumps(package))
        (destination / "package-lock.json").write_text(
            "fixture committed dependency lock"
        )
        (destination / "phalanx_db_rest_v4.js").write_text(
            "export const source = '" + commit + "'\n"
        )
        (destination / "source-id").write_text(commit)
        (destination / ".env").write_text("upstream example must not be cached")
        (destination / "data").mkdir()
        (destination / "data/unwanted.state").write_text("must not enter runtime")
        kwargs["verified_content_sha256"](digest)
        return True, None

    def build(self, service, root, _env):
        self.builds.append((service, (root / "source-id").read_text()))
        modules = root / "node_modules"
        modules.mkdir()
        (modules / "fixture.js").write_text("export const fixture = true\n")
        if service == "riven_frontend":
            (root / "build").mkdir()
            (root / "build/index.js").write_text("export const fixture = true\n")

    def probe(self, service, root, _env):
        installer._pure(service, root)
        self.probes.append(
            installer.payload_digest(self.cache, root, service_key=service)
        )

    def install(self, **kwargs):
        return installer.install_node_program(
            self.service,
            kwargs.pop("config", self.config),
            downloader=self.client,
            install_state=self.state,
            cache=self.cache,
            compatibility=self.compatibility,
            **kwargs,
        )

    def add_data_alias(self):
        self.program.mkdir()
        (self.program / "data").symlink_to(self.persisted, target_is_directory=True)

    def test_phalanx_corestore_storage_compatibility_updates_legacy_has_calls(self):
        corestore = self.root / "corestore-compat/node_modules/corestore"
        corestore.mkdir(parents=True)
        index = corestore / "index.js"
        index.write_text(
            "await this.storage.has(discoveryKey)\n" "await this.storage.has(name)\n",
            encoding="utf-8",
        )

        self.assertTrue(
            installer._patch_phalanx_corestore_storage_api(corestore.parents[1])
        )
        self.assertEqual(index.read_text(encoding="utf-8").count("hasCore("), 2)
        self.assertFalse(
            installer._patch_phalanx_corestore_storage_api(corestore.parents[1])
        )

    def test_phalanx_corestore_patch_is_skipped_when_package_is_absent(self):
        root = self.root / "phalanx-without-corestore"
        root.mkdir()

        self.assertFalse(installer._patch_phalanx_corestore_storage_api(root))

    def test_level_only_phalanx_release_skips_corestore_compatibility(self):
        root = self.root / "phalanx-level-release"
        root.mkdir()
        (root / "package.json").write_text(
            json.dumps({"name": "phalanx", "version": "0.50.0"}),
            encoding="utf-8",
        )
        (root / "package-lock.json").write_text("{}", encoding="utf-8")
        (root / "phalanx_db_rest_v4.js").write_text("export {}\n", encoding="utf-8")

        with (
            patch.object(installer, "_run") as run,
            patch.object(installer, "_pin_phalanx_storage_compatibility") as pin,
            patch.object(installer, "_patch_phalanx_corestore_storage_api") as adapt,
            patch.object(installer, "_build", self._real_build),
        ):
            installer._build("phalanx_db", root, {"PATH": "/usr/bin"})

        run.assert_called_once()
        pin.assert_not_called()
        adapt.assert_not_called()

    def test_corestore_compatibility_runs_when_selected_release_installs_corestore(
        self,
    ):
        root = self.root / "phalanx-corestore-release"
        root.mkdir()
        (root / "package.json").write_text(
            json.dumps(
                {
                    "name": "phalanx",
                    "version": "0.51.0",
                    "dependencies": {"corestore": "^6.0.0"},
                }
            ),
            encoding="utf-8",
        )
        (root / "package-lock.json").write_text("{}", encoding="utf-8")
        (root / "phalanx_db_rest_v4.js").write_text("export {}\n", encoding="utf-8")
        corestore = root / "node_modules/corestore"
        corestore.mkdir(parents=True)
        (corestore / "index.js").write_text("module.exports = {}\n", encoding="utf-8")

        with (
            patch.object(installer, "_run") as run,
            patch.object(installer, "_pin_phalanx_storage_compatibility") as pin,
            patch.object(installer, "_patch_phalanx_corestore_storage_api") as adapt,
            patch.object(installer, "_build", self._real_build),
        ):
            installer._build("phalanx_db", root, {"PATH": "/usr/bin"})

        run.assert_called_once()
        pin.assert_called_once_with(root, {"PATH": "/usr/bin"}, "npm")
        adapt.assert_called_once_with(root)

    def test_phalanx_corestore_storage_compatibility_rejects_unknown_api(self):
        corestore = self.root / "unsupported-compat/node_modules/corestore"
        corestore.mkdir(parents=True)
        (corestore / "index.js").write_text("this.storage.contains(key)\n")
        with self.assertRaisesRegex(
            installer.NodeProgramError, "unsupported storage API"
        ):
            installer._patch_phalanx_corestore_storage_api(corestore.parents[1])

    def test_phalanx_pin_resolves_storage_format_v2_dependencies(self):
        root = self.root / "phalanx-pinned"
        modules = root / "node_modules"
        (modules / "hypercore").mkdir(parents=True)
        (modules / "hypercore-storage").mkdir()
        (root / "package.json").write_text(
            json.dumps(
                {"dependencies": {"hypercore": "11.42.1", "hypercore-storage": "3.3.2"}}
            ),
            encoding="utf-8",
        )
        (root / "package-lock.json").write_text(
            json.dumps(
                {
                    "packages": {
                        "": {
                            "dependencies": {
                                "hypercore": "11.42.1",
                                "hypercore-storage": "3.3.2",
                            }
                        },
                        "node_modules/hypercore": {"version": "11.42.1"},
                        "node_modules/hypercore-storage": {"version": "3.3.2"},
                    }
                }
            ),
            encoding="utf-8",
        )
        (modules / "hypercore/package.json").write_text(
            json.dumps({"name": "hypercore", "version": "11.42.1"}),
            encoding="utf-8",
        )
        (modules / "hypercore-storage/package.json").write_text(
            json.dumps({"name": "hypercore-storage", "version": "3.3.2"}),
            encoding="utf-8",
        )
        (modules / "hypercore-storage/index.js").write_text(
            "const VERSION = 2\n",
            encoding="utf-8",
        )
        env = {"PATH": "/usr/bin"}
        with patch.object(installer, "_run") as run:
            installer._pin_phalanx_storage_compatibility(root, env, "npm")
        run.assert_called_once_with(
            [
                "npm",
                "install",
                "--save-exact",
                "--no-audit",
                "--no-fund",
                "hypercore@11.42.1",
                "hypercore-storage@3.3.2",
            ],
            root,
            env,
        )

    def test_phalanx_pin_rejects_storage_format_mismatch(self):
        root = self.root / "phalanx-wrong-storage"
        modules = root / "node_modules"
        (modules / "hypercore").mkdir(parents=True)
        (modules / "hypercore-storage").mkdir()
        (root / "package.json").write_text(
            json.dumps(
                {"dependencies": {"hypercore": "11.42.1", "hypercore-storage": "3.3.2"}}
            ),
            encoding="utf-8",
        )
        (root / "package-lock.json").write_text(
            json.dumps(
                {
                    "packages": {
                        "": {
                            "dependencies": {
                                "hypercore": "11.42.1",
                                "hypercore-storage": "3.3.2",
                            }
                        },
                        "node_modules/hypercore": {"version": "11.42.1"},
                        "node_modules/hypercore-storage": {"version": "1.14.0"},
                    }
                }
            ),
            encoding="utf-8",
        )
        (modules / "hypercore/package.json").write_text(
            json.dumps({"name": "hypercore", "version": "11.42.1"}),
            encoding="utf-8",
        )
        (modules / "hypercore-storage/package.json").write_text(
            json.dumps({"name": "hypercore-storage", "version": "1.14.0"}),
            encoding="utf-8",
        )
        (modules / "hypercore-storage/index.js").write_text(
            "const VERSION = 1\n",
            encoding="utf-8",
        )
        with (
            patch.object(installer, "_run"),
            self.assertRaisesRegex(
                installer.NodeProgramError, "storage format compatibility"
            ),
        ):
            installer._pin_phalanx_storage_compatibility(
                root, {"PATH": "/usr/bin"}, "npm"
            )

    def recreate(self):
        shutil.rmtree(self.program)
        self.add_data_alias()

    def test_recreation_uses_exact_accepted_payload_without_source_or_build(self):
        self.add_data_alias()
        first = self.install()
        accepted = self.state.read(self.service, self.program)
        original = (self.program / "source-id").read_bytes()
        self.recreate()
        self.head, self.tag = "b" * 40, "v9.0.0"
        with (
            patch.object(
                installer,
                "_resolve",
                side_effect=AssertionError("must not discover latest"),
            ),
            patch.object(
                installer, "_build", side_effect=AssertionError("must not build")
            ),
        ):
            second = self.install()
        self.assertEqual(first["runtime_cache_status"], "built")
        self.assertEqual(second["runtime_cache_status"], "restored")
        self.assertEqual((self.program / "source-id").read_bytes(), original)
        self.assertEqual(
            self.state.read(self.service, self.program)["artifact_manifest_sha256"],
            accepted["artifact_manifest_sha256"],
        )
        self.assertEqual(len(self.downloads), 1)
        self.assertTrue((self.program / "data").is_symlink())
        files = self.cache.artifacts / self.service / accepted["cache_key"] / "files"
        self.assertFalse((files / "data").exists())
        self.assertFalse((files / ".env").exists())

    def test_moving_release_retains_accepted_node_major_during_boot_and_recovery(self):
        self.add_data_alias()
        self.config.update(release_version_enabled=True, release_version="v2.0.0")
        self.install()
        saved = self.state.read(self.service, self.program)
        self.config.update(release_version_enabled=False, release_version="latest")
        self.head, self.tag = "b" * 40, "v3.0.0"
        with patch("utils.dependencies.get_api_state") as api:
            self.assertEqual("reused", self.install()["runtime_cache_status"])
            status = api.return_value.set_update_status.call_args.args
            self.assertEqual("Fixture program", status[0])
            self.assertEqual("3.0.0", status[1]["major_update_version"])
            (self.program / "source-id").write_text("changed")
            with self.assertRaisesRegex(installer.NodeProgramError, "bytes changed"):
                self.install()
            self.recreate()
            self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.assertEqual(
            saved["identity"], self.state.read(self.service, self.program)["identity"]
        )
        self.assertEqual("latest", self.config["release_version"])
        self.assertEqual(["a" * 40], self.downloads)
        before = Mock()
        with major_update_scope(), self.assertRaises(MajorUpdateRequired):
            self.install(force=True, before_activate=before)
        before.assert_not_called()
        with major_update_scope("v3.0.0", process_name="Fixture program"):
            self.assertEqual("built", self.install(force=True)["runtime_cache_status"])
        self.assertEqual(["a" * 40, "b" * 40], self.downloads)

    def _prepare_reviewed_upgrade(self, enabled):
        self.add_data_alias()
        self.config.update(release_version_enabled=enabled, release_version="latest")
        self.tag = "v1.9.0"
        self.packages[self.head] = "1.9.0"
        self.install()
        self.head = "b" * 40
        self.packages[self.head] = "2.0.0"
        self.client.get_latest_release.reset_mock()
        self.client.get_latest_release.side_effect = AssertionError(
            "a checked release must not float again"
        )
        self.client.get_ref_commit_sha.reset_mock()

    def _verify_reviewed_upgrade(self, enabled, *, temporary_tag=False):
        self._prepare_reviewed_upgrade(enabled)
        selected = (
            {**self.config, "release_version": "v2.0.0"}
            if temporary_tag
            else self.config
        )
        with major_update_scope("2.0.0", process_name=self.config["process_name"]):
            check_major_update("1.9.0", "v2.0.0")
            result = self.install(force=True, config=selected)
            self.assertEqual("v2.0.0", result["identity"]["release_tag"])
            self.assertEqual("reused", self.install()["runtime_cache_status"])
            accepted = self.state.read(self.service, self.program)
            self.assertEqual("v2.0.0", accepted["identity"]["release_tag"])
            self.assertEqual("latest", self.config["release_version"])
            with self.assertRaisesRegex(
                installer.NodeProgramError, "changed|contradicts"
            ):
                self.install(config={**self.config, "repo_owner": "other"})
            with self.assertRaisesRegex(
                installer.NodeProgramError, "changed|contradicts"
            ):
                self.install(config={**self.config, "branch_enabled": True})
            (self.program / "source-id").write_text("changed")
            with self.assertRaisesRegex(installer.NodeProgramError, "bytes changed"):
                self.install()
            self.recreate()
            self.assertEqual("restored", self.install()["runtime_cache_status"])
        if not temporary_tag:
            self.assertEqual(
                installer.node_program_selector(self.service, self.config),
                accepted["selector"],
            )
            self.recreate()
            self.assertEqual("restored", self.install()["runtime_cache_status"])
        self.client.get_latest_release.assert_not_called()
        self.client.get_ref_commit_sha.assert_called_once_with(
            self.config["repo_owner"], self.config["repo_name"], "v2.0.0"
        )
        self.assertEqual(["a" * 40, "b" * 40], self.downloads)

    def test_non_semver_checked_tag_does_not_float_at_install(self):
        self.add_data_alias()
        self.config.update(release_version_enabled=False, release_version="latest")
        self.client.get_latest_release.side_effect = AssertionError(
            "second channel lookup"
        )
        with major_update_scope(process_name=self.config["process_name"]):
            check_major_update("v0.49", "v0.50")
            result = self.install(force=True, resolved_release="v0.50")
            self.assertEqual("v0.50", result["identity"]["release_tag"])
            self.assertEqual("reused", self.install()["runtime_cache_status"])
            self.assertEqual("latest", self.config["release_version"])
            self.assertEqual(
                installer.node_program_selector(self.service, self.config),
                self.state.read(self.service, self.program)["selector"],
            )
        self.client.get_latest_release.assert_not_called()
        self.client.get_ref_commit_sha.assert_called_once_with(
            self.config["repo_owner"], self.config["repo_name"], "v0.50"
        )

    def test_bound_node_tag_cannot_replace_a_reviewed_major(self):
        self._prepare_reviewed_upgrade(True)
        with major_update_scope("v2.0.0", process_name=self.config["process_name"]):
            check_major_update("1.9.0", "v2.0.0")
            with self.assertRaisesRegex(installer.NodeProgramError, "changed"):
                self.install(force=True, resolved_release="v2.0.1")
            self.client.get_ref_commit_sha.assert_not_called()

    def test_reviewed_node_latest_survives_followup_setup_and_cold_start(self):
        self._verify_reviewed_upgrade(True)

    def test_reviewed_node_default_survives_followup_setup_and_cold_start(self):
        self._verify_reviewed_upgrade(False)

    def test_reviewed_temporary_tag_survives_followup_moving_selector(self):
        self._verify_reviewed_upgrade(True, temporary_tag=True)

    def test_reviewed_node_release_rejects_changed_target_and_live_selector(self):
        self._prepare_reviewed_upgrade(True)
        before = self.state.read(self.service, self.program)
        with major_update_scope("2.0.0", process_name=self.config["process_name"]):
            check_major_update("1.9.0", "v2.0.0")
            with self.assertRaisesRegex(
                installer.NodeProgramError, "changed|contradicts"
            ):
                self.install(
                    force=True, config={**self.config, "release_version": "v2.0.1"}
                )
            with patch.object(
                self.client,
                "fetch_github_release_info",
                return_value=({"tag_name": "v2.0.1"}, None),
            ):
                with self.assertRaisesRegex(
                    installer.NodeProgramError, "not published"
                ):
                    self.install(force=True)
            with self.assertRaisesRegex(installer.NodeProgramError, "changed during"):
                self.install(
                    force=True,
                    before_activate=lambda: self.config.update(
                        release_version="v2.0.1"
                    ),
                )
        self.assertEqual(before, self.state.read(self.service, self.program))
        self.assertEqual("a" * 40, (self.program / "source-id").read_text())

    def test_offline_unpin_reuses_and_restores_only_verified_node_bytes(self):
        self.add_data_alias()
        self.config.update(release_version_enabled=True, release_version="v2.0.0")
        self.install()
        saved = self.state.read(self.service, self.program)
        self.config["release_version"] = "latest"
        self.client.get_latest_release.side_effect = None
        self.client.get_latest_release.return_value = (None, "offline")
        self.assertEqual("reused", self.install()["runtime_cache_status"])
        with self.assertRaisesRegex(installer.NodeProgramError, "offline"):
            self.install(force=True)
        (self.program / "source-id").write_text("changed")
        with self.assertRaisesRegex(installer.NodeProgramError, "bytes changed"):
            self.install()
        self.recreate()
        self.client.get_latest_release.return_value = ("v3.0.0", None)
        self.client.fetch_with_retries.return_value = None
        self.assertEqual("restored", self.install()["runtime_cache_status"])
        receipt = self.state.read(self.service, self.program)
        self.assertEqual(saved["identity"], receipt["identity"])
        self.assertEqual(saved["selector"], receipt["selector"])
        self.assertEqual("latest", self.config["release_version"])
        self.assertEqual(["a" * 40], self.downloads)

    def test_unpin_does_not_hide_invalid_release_or_changed_node_source(self):
        self.add_data_alias()
        self.config.update(release_version_enabled=True, release_version="v2.0.0")
        self.install()
        self.config["release_version"] = "latest"
        self.client.get_ref_commit_sha.side_effect = lambda *_: ("invalid", None)
        with self.assertRaisesRegex(installer.NodeProgramError, "immutable commit"):
            self.install()
        self.config["repo_name"] = "other"
        self.client.get_latest_release.side_effect = lambda *_: (None, "offline")
        with self.assertRaisesRegex(installer.NodeProgramError, "repository"):
            self.install()
        self.config["repo_name"] = "phalanx_db_hyperswarm"

        def changed(*args):
            self.config["release_version"] = "v3.0.0"
            return None, "offline"

        self.client.get_latest_release.side_effect = changed
        with self.assertRaisesRegex(installer.NodeProgramError, "changed during"):
            self.install()
        self.assertEqual(["a" * 40], self.downloads)

    def _assert_cross_source_unpin_refused(self, previous, requested):
        self.add_data_alias()
        self.config.update(previous)
        self.install()
        saved = self.state.read(self.service, self.program)
        self.config.update(
            release_version_enabled=True,
            release_version="latest",
            branch_enabled=False,
            commit_sha="",
        )
        self.config.update(requested)
        self.head = "b" * 40
        self.client.get_latest_release.side_effect = None
        for discovery in (("v3.0.0", None), (None, "offline")):
            with (
                self.subTest(discovery=discovery),
                patch("utils.dependencies.get_api_state") as api,
            ):
                self.client.get_latest_release.return_value = discovery
                with self.assertRaisesRegex(
                    installer.NodeProgramError, "repository or source kind"
                ):
                    self.install()
                api.return_value.set_update_status.assert_not_called()
                self.assertEqual(saved, self.state.read(self.service, self.program))
                self.assertEqual("a" * 40, (self.program / "source-id").read_text())
                self.assertEqual(["a" * 40], self.downloads)

    def test_major_hold_cannot_retain_a_different_node_repository(self):
        self._assert_cross_source_unpin_refused(
            {"release_version_enabled": True, "release_version": "v2.0.0"},
            {"repo_owner": "other"},
        )

    def test_major_hold_cannot_retain_a_node_branch_as_a_release(self):
        self._assert_cross_source_unpin_refused(
            {"branch_enabled": True, "branch": "main"}, {}
        )

    def test_major_hold_cannot_retain_a_node_commit_as_a_release(self):
        self._assert_cross_source_unpin_refused({"commit_sha": self.head}, {})

    def test_cache_manifest_forgery_cannot_execute_modified_bytes(self):
        self.add_data_alias()
        self.install()
        accepted = self.state.read(self.service, self.program)
        artifact = self.cache.artifacts / self.service / accepted["cache_key"]
        (artifact / "files/source-id").write_text("poison")
        manifest = json.loads((artifact / "manifest.json").read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(manifest))
        poisoned = installer.payload_digest(
            self.cache, artifact / "files", service_key=self.service
        )
        self.recreate()
        result = self.install()
        self.assertEqual(result["runtime_cache_status"], "built")
        self.assertNotIn(poisoned, self.probes)
        self.assertEqual(self.downloads, ["a" * 40, "a" * 40])

    def test_cache_pruning_and_abi_changes_rebuild_same_accepted_source(self):
        self.add_data_alias()
        self.install()
        self.cache.clear_artifacts(self.service)
        self.recreate()
        self.head, self.tag = "b" * 40, "v9.0.0"
        self.install()
        self.compatibility = {**self.compatibility, "abi": "different-image-abi"}
        self.install()
        self.assertEqual(self.downloads, ["a" * 40] * 3)
        self.assertEqual(len(self.builds), 3)

    def test_explicit_force_build_bypasses_artifact_and_can_advance_selection(self):
        self.add_data_alias()
        self.install()
        self.head, self.tag = "b" * 40, "v0.51"
        result = self.install(force=True)
        self.assertEqual(result["runtime_cache_status"], "built")
        self.assertEqual((self.program / "source-id").read_text(), "b" * 40)
        self.assertEqual(self.downloads, ["a" * 40, "b" * 40])

    def test_selection_or_program_path_race_preserves_operator_changes(self):
        self.add_data_alias()
        self.install()
        original = (self.program / "source-id").read_bytes()

        def changed():
            self.config["repo_name"] = "another-repository"

        with self.assertRaisesRegex(installer.NodeProgramError, "changed during"):
            self.install(force=True, before_activate=changed)
        self.assertEqual((self.program / "source-id").read_bytes(), original)
        self.assertEqual(self.config["repo_name"], "another-repository")

    def test_real_data_directory_is_not_moved_or_cached(self):
        self.program.mkdir()
        (self.program / "data").mkdir()
        data = self.program / "data/original.db"
        data.write_bytes(b"unowned original data")
        before = self.snapshot(data)
        with self.assertRaisesRegex(installer.NodeProgramError, "cannot be moved"):
            self.install()
        self.assertEqual(self.snapshot(data), before)
        self.assertEqual(self.builds, [])

    def test_riven_private_config_and_env_never_enter_program_cache(self):
        self.service = "riven_frontend"
        self.config.update(repo_owner="rivenmedia", repo_name="riven-frontend")
        self.add_data_alias()
        config = self.program / "config"
        config.mkdir()
        private = config / "server.json"
        private.write_bytes(b'{"apiKey":"fixture-private-input"}')
        private.chmod(0o600)
        environment = self.program / ".env"
        environment.write_text("FIXTURE_SECRET=must-stay-private")
        environment.chmod(0o600)
        snapshots = {path: self.snapshot(path) for path in (private, environment)}
        self.install()
        accepted = self.state.read(self.service, self.program)
        files = self.cache.artifacts / self.service / accepted["cache_key"] / "files"
        self.assertFalse((files / "config").exists())
        self.assertFalse((files / ".env").exists())
        for path, before in snapshots.items():
            self.assertEqual(self.snapshot(path), before)

    def test_private_input_race_is_not_overwritten(self):
        self.service = "riven_frontend"
        self.config.update(repo_owner="rivenmedia", repo_name="riven-frontend")
        self.add_data_alias()
        environment = self.program / ".env"
        environment.write_text("original")
        environment.chmod(0o600)

        def changed():
            environment.write_text("operator edit")

        with self.assertRaisesRegex(installer.NodeProgramError, "changed during"):
            self.install(before_activate=changed)
        self.assertEqual(environment.read_text(), "operator edit")

    def test_receipt_write_failure_rolls_program_and_private_inputs_back(self):
        self.add_data_alias()
        self.install()
        before = (self.program / "source-id").read_bytes()
        self.head, self.tag = "b" * 40, "v0.51"
        with (
            patch.object(
                self.state, "write", side_effect=OSError("fixture disk failure")
            ),
            self.assertRaises(OSError),
        ):
            self.install(force=True)
        self.assertEqual((self.program / "source-id").read_bytes(), before)

    def test_legacy_unqualified_program_is_not_turned_into_execution_authority(self):
        self.add_data_alias()
        (self.program / "package.json").write_text('{"version":"2.0.0"}')
        (self.program / "phalanx_db_rest_v4.js").write_text("legacy program")
        result = self.install()
        self.assertEqual(result["runtime_cache_status"], "reused_untracked")
        self.assertIsNone(self.state.read(self.service, self.program))
        self.assertEqual(self.probes, [])
        self.assertEqual(self.downloads, [])

    def test_legacy_python_branch_does_not_require_new_build_interpreter(self):
        self.service = "riven_backend"
        self.config.update(
            repo_owner="rivenmedia",
            repo_name="riven",
            branch_enabled=True,
            branch="main",
        )
        self.add_data_alias()
        (self.program / "pyproject.toml").write_text(
            '[tool.poetry]\nversion="0.22.0"\n'
        )
        (self.program / "src").mkdir()
        (self.program / "src/main.py").write_text("legacy service")
        (self.program / "venv/bin").mkdir(parents=True)
        (self.program / "venv/bin/python").write_text("existing service interpreter")
        with patch.object(
            installer,
            "program_compatibility",
            side_effect=AssertionError("must not require new build tools"),
        ):
            result = installer.install_node_program(
                self.service,
                self.config,
                downloader=self.client,
                install_state=self.state,
                cache=self.cache,
            )
        self.assertEqual(result["runtime_cache_status"], "reused_untracked")
        self.assertIsNone(self.state.read(self.service, self.program))
        self.assertEqual(self.probes, [])

    def test_missing_untracked_program_uses_configured_first_install_not_userdata(self):
        self.add_data_alias()
        (self.persisted / "old-version.json").write_text(
            json.dumps({"commit_sha": "b" * 40, "release": "v999"})
        )
        self.install()
        accepted = self.state.read(self.service, self.program)
        self.assertEqual(accepted["identity"]["commit_sha"], "a" * 40)
        self.client.get_latest_release.assert_called_once()

    def test_private_build_hardlinks_are_materialized_without_accepting_external_links(
        self,
    ):
        source = self.root / "source"
        source.mkdir()
        (source / "output.js").write_text("qualified output")
        os.link(source / "output.js", source / "second.js")
        installer._project(self.service, source, self.root / "projection", fresh=True)
        self.assertEqual((self.root / "projection/output.js").stat().st_nlink, 1)
        os.link(source / "output.js", self.root / "outside.js")
        with self.assertRaisesRegex(installer.NodeProgramError, "links=3"):
            installer._project(self.service, source, self.root / "refused", fresh=True)

    def test_program_projection_materializes_only_contained_directory_links(self):
        source = self.root / "source"
        source.mkdir()
        physical = source / "physical"
        physical.mkdir()
        (physical / "program.js").write_text("valid source")
        (source / "linked").symlink_to(physical, target_is_directory=True)
        (source / "entry.js").symlink_to("physical/program.js")
        projected = self.root / "projection"
        installer._project(self.service, source, projected, fresh=True)
        self.assertFalse((projected / "linked").is_symlink())
        self.assertTrue((projected / "entry.js").is_symlink())
        self.assertEqual((projected / "linked/program.js").read_text(), "valid source")
        (source / "outside").symlink_to(self.persisted, target_is_directory=True)
        with self.assertRaisesRegex(installer.NodeProgramError, "outside"):
            installer._project(self.service, source, self.root / "refused", fresh=True)

    def test_nested_mount_is_rejected_before_projection_loses_mount_identity(self):
        source = self.root / "source"
        source.mkdir()
        with (
            patch(
                "utils.runtime_artifacts.open",
                return_value=io.StringIO(
                    f"1 0 0:1 / {source}/private-data rw - tmpfs tmpfs rw\n"
                ),
            ),
            self.assertRaisesRegex(ValueError, "nested mount"),
        ):
            installer._project(self.service, source, self.root / "refused", fresh=True)

    def test_nested_mount_blocks_observation_and_state_inspection_before_traversal(
        self,
    ):
        self.program.mkdir()
        for operation in (
            installer._program_observation,
            installer._private_inputs,
            installer._state_observation,
            installer._strip_fresh_state,
            installer._pure,
        ):
            with (
                self.subTest(operation=operation.__name__),
                patch(
                    "utils.runtime_artifacts.open",
                    side_effect=lambda *_args, **_kwargs: io.StringIO(
                        f"1 0 0:1 / {self.program}/data rw - ext4 /dev/fixture rw\n"
                    ),
                ),
                patch.object(
                    Path, "iterdir", side_effect=AssertionError("no traversal")
                ),
                patch.object(
                    installer.os, "walk", side_effect=AssertionError("no walk")
                ),
                self.assertRaisesRegex(ValueError, "nested mount"),
            ):
                operation(self.service, self.program)

    def test_nested_mount_blocks_force_and_damaged_legacy_before_transaction(self):
        self.program.mkdir()
        for force in (False, True):
            with (
                self.subTest(force=force),
                patch(
                    "utils.runtime_artifacts.open",
                    side_effect=lambda *_args, **_kwargs: io.StringIO(
                        f"1 0 0:1 / {self.program}/unknown-state rw - ext4 /dev/fixture rw\n"
                    ),
                ),
                patch.object(
                    installer.os, "walk", side_effect=AssertionError("no walk")
                ),
                patch.object(
                    installer.DirectoryReleaseTransaction, "prepare"
                ) as prepare,
                self.assertRaisesRegex(ValueError, "nested mount"),
            ):
                self.install(force=force)
            prepare.assert_not_called()

    def test_riven_python_restoration_is_image_bound_and_excludes_env(self):
        self.service = "riven_backend"
        unused = self.cache.root / "dependencies/node-program"
        unused.mkdir()
        unused.chmod(0o775)
        self.tag = "v0.23.6"
        self.config.update(
            repo_owner="rivenmedia",
            repo_name="riven",
            env={"PRIVATE_API_KEY": "never-a-build-input"},
        )
        self.compatibility = {
            "system": "Linux",
            "machine": platform.machine().lower(),
            "builder": "riven-python-program-v1",
            "abi": "fixture-python311",
            "python_abi": "fixture-soabi",
            "interpreter_sha256": "c" * 64,
            "runtime_path": str(self.program),
        }
        response = Mock()
        document = b'[tool.poetry]\nname="riven"\nversion="0.23.6"\n'
        response.json.return_value = {"content": base64.b64encode(document).decode()}
        self.client.fetch_with_retries.return_value = response
        original_download = self.download

        def download(url, destination, **kwargs):
            result = original_download(url, destination, **kwargs)
            root = Path(destination)
            (root / "pyproject.toml").write_bytes(document)
            (root / "src").mkdir()
            (root / "src/main.py").write_text(
                "raise AssertionError('must not launch the application during a library probe')"
            )
            (root / "src/.env").write_text("PRIVATE_API_KEY=never-cache-me")
            return result

        self.client.download_and_extract.side_effect = download

        def build(service, root, env):
            self.assertNotIn("PRIVATE_API_KEY", env)
            self.assertNotIn("npm_config_cache", env)
            self.builds.append((service, (root / "source-id").read_text()))
            (root / "venv/bin").mkdir(parents=True)
            python = root / "venv/bin/python"
            python.write_bytes(b"fixture protected image interpreter")
            python.chmod(0o755)

        self.add_data_alias()
        with (
            patch.object(installer, "_build", side_effect=build),
            patch.object(installer, "prepare_python_payload") as prepare,
            patch.object(
                installer, "python_compatibility", return_value=self.compatibility
            ),
        ):
            first = self.install()
            prepare.assert_called_once()
            self.recreate()
            with (
                patch.object(
                    installer, "_resolve", side_effect=AssertionError("no discovery")
                ),
                patch.object(
                    installer, "_build", side_effect=AssertionError("no build")
                ),
                patch.object(
                    installer,
                    "prepare_python_payload",
                    side_effect=AssertionError("never repair restored bytes"),
                ),
            ):
                second = self.install()
        self.assertEqual(first["runtime_cache_status"], "built")
        self.assertEqual(second["runtime_cache_status"], "restored")
        self.assertFalse((self.program / "src/.env").exists())
        self.assertEqual(unused.stat().st_mode & 0o777, 0o775)
        self.assertEqual(len(self.builds), 1)


class NodeProgramSetupRoutingTests(unittest.TestCase):
    def function(self, name, namespace):
        source = Path(__file__).parents[1] / "utils/setup.py"
        node = next(
            node
            for node in ast.parse(source.read_text()).body
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        exec(  # noqa: S102 - isolate actual setup routing without loading global state.
            compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"),
            namespace,
        )
        return namespace[name]

    def test_startup_and_manual_routes_use_the_same_program_owner(self):
        for key in ("phalanx_db", "riven_frontend", "riven_backend"):
            with self.subTest(service=key):
                config = {"config_dir": "/fixture/program"}
                manager = Mock()
                manager.find_key_for_process.return_value = (key, None)
                manager.get_instance.return_value = config
                client = Mock()
                namespace = {"CONFIG_MANAGER": manager, "downloader": client}
                startup = self.function("_setup_project_inner", namespace)
                with patch.object(installer, "install_node_program") as install:
                    self.assertEqual(
                        startup(object(), "Fixture", True, False), (True, None)
                    )
                    self.assertFalse(install.call_args.kwargs.get("force", False))
                for method in ("setup_release_version", "setup_branch_version"):
                    function = self.function(method, {"downloader": client})
                    with patch.object(installer, "install_node_program") as install:
                        self.assertEqual(
                            function(object(), config, "Fixture", key), (True, None)
                        )
                        self.assertTrue(install.call_args.kwargs["force"])
                with patch.object(installer, "install_node_program") as install:
                    release = self.function(
                        "setup_release_version", {"downloader": client}
                    )
                    self.assertEqual(
                        release(
                            object(), config, "Fixture", key, resolved_release="v0.50"
                        ),
                        (True, None),
                    )
                    self.assertIs(install.call_args.args[1], config)
                    self.assertEqual(
                        "v0.50", install.call_args.kwargs["resolved_release"]
                    )


if __name__ == "__main__":
    unittest.main()
