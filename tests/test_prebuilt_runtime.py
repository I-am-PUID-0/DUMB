"""Prebuilt directory and mixed-state binary artifacts share strict authority."""

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import prebuilt_runtime as runtime
from utils.install_cache import InstallCache
from utils.major_updates import MajorUpdateRequired, major_update_scope
from utils.runtime_install_state import RuntimeInstallState, RuntimeInstallStateError


class PrebuiltRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = InstallCache(root=self.root / "cache")
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.compatibility = {
            "system": "Linux",
            "machine": "fixture",
            "builder": "prebuilt-artifact-v1",
        }
        self.directory = self.root / "program"
        self.binary = self.root / "state/binary"
        self.binary.parent.mkdir()
        (self.binary.parent / "credentials.yaml").write_text("operator credentials")
        self.version = "1.2.3"
        self.downloads, self.executed = [], []
        self.enterContext(
            patch.object(runtime, "install_cache_enabled", return_value=True)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )

    def identity(self):
        return {
            "source_kind": "release",
            "version": self.version,
            "release_tag": "v" + self.version,
            "architecture": "amd64",
            "repo_owner": "example",
            "repo_name": "project",
            "package_url": "https://github.com/example/project/releases/download/v"
            + self.version
            + "/program.tar.gz",
        }

    def download(self, candidate, identity, expected, report):
        contents = "qualified-program:" + identity["version"]
        digest = hashlib.sha256(contents.encode()).hexdigest()
        self.downloads.append((identity["version"], expected))
        if expected is not None and expected != digest:
            raise RuntimeError("changed archive")
        report(digest)
        (candidate / "binary").write_text(contents)
        (candidate / "binary").chmod(0o755)

    def probe(self, candidate, identity):
        self.assertEqual(
            "qualified-program:" + identity["version"],
            (candidate / "binary").read_text(),
        )
        self.assertNotEqual(self.binary.parent, candidate)
        self.executed.append(identity["version"])

    def install(self, single=False, **options):
        return runtime.install_prebuilt_runtime(
            "cloudflared" if single else "sonarr",
            self.binary if single else self.directory,
            selector=options.pop("selector", "latest"),
            resolve=options.pop("resolve", self.identity),
            download=options.pop("download", self.download),
            probe=options.pop("probe", self.probe),
            install_state=self.state,
            cache=self.cache,
            compatibility=options.pop("compatibility", self.compatibility),
            single_file=single,
            filename="binary",
            **options,
        )

    def record(self, single=False):
        return self.state.read(
            "cloudflared" if single else "sonarr",
            self.binary if single else self.directory,
        )

    def remove(self, single):
        self.binary.unlink() if single else shutil.rmtree(self.directory)
        self.executed.clear()
        self.downloads.clear()

    def test_directory_and_single_file_restore_exact_offline_without_resolution(self):
        for single in (False, True):
            with self.subTest(single=single):
                self.assertEqual("built", self.install(single)["runtime_cache_status"])
                old = self.record(single)
                self.remove(single)
                result = self.install(
                    single,
                    resolve=Mock(side_effect=AssertionError("no latest")),
                    download=Mock(side_effect=AssertionError("no network")),
                )
                self.assertEqual("restored", result["runtime_cache_status"])
                self.assertEqual(old["identity"], self.record(single)["identity"])
                self.assertEqual(
                    old["artifact_manifest_sha256"],
                    self.record(single)["artifact_manifest_sha256"],
                )
                self.assertEqual(
                    "operator credentials",
                    (self.binary.parent / "credentials.yaml").read_text(),
                )

    def test_pruning_retains_exact_package_and_abi_change_cannot_execute_old_artifact(
        self,
    ):
        self.install()
        old = self.record()
        self.remove(False)
        shutil.rmtree(self.cache.artifacts)
        self.version = "9.9.9"
        self.install(
            resolve=Mock(side_effect=AssertionError("no latest")),
            compatibility={**self.compatibility, "abi": "new"},
        )
        self.assertEqual([("1.2.3", old["package_sha256"])], self.downloads)
        self.assertEqual(["1.2.3"], self.executed)

    def test_poisoned_self_consistent_artifact_is_refused_before_any_native_probe(self):
        self.install(True)
        old = self.record(True)
        artifact = self.cache.artifacts / "cloudflared" / old["cache_key"]
        (artifact / "files/binary").write_text("poisoned executable")
        manifest = json.loads((artifact / "manifest.json").read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(manifest))
        self.remove(True)
        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "offline"):
            self.install(True, download=Mock(side_effect=RuntimeError("offline")))
        self.assertEqual([], self.executed)
        self.assertEqual(old, self.record(True))
        self.assertFalse(self.binary.exists())

    def test_unknown_mixed_legacy_stays_uncached_without_controller_execution(self):
        self.binary.write_text("legacy program")
        result = self.install(
            True,
            legacy_untrusted_identity=lambda _binary: {"version": "legacy"},
            probe=Mock(side_effect=AssertionError("no ROOT legacy probe")),
            resolve=Mock(side_effect=AssertionError("no unexpected upgrade")),
        )
        self.assertEqual("reused_uncached", result["runtime_cache_status"])
        self.assertIsNone(self.record(True))
        self.assertEqual("legacy program", self.binary.read_text())

    def test_changed_installed_file_refuses_before_probe_and_preserves_operator_bytes(
        self,
    ):
        self.install(True)
        self.binary.write_text("operator change")
        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "differs"):
            self.install(True, probe=Mock(side_effect=AssertionError("no probe")))
        self.assertEqual("operator change", self.binary.read_text())

    def test_receipt_failure_rolls_back_program_only_for_both_activation_types(self):
        for single in (False, True):
            with self.subTest(single=single):
                self.install(single)
                old = self.record(single)
                program = self.binary if single else self.directory / "binary"
                before = program.read_bytes()
                self.version = "2.0.0"
                with (
                    patch.object(
                        self.state,
                        "write",
                        side_effect=RuntimeInstallStateError("receipt denied"),
                    ),
                    self.assertRaisesRegex(
                        runtime.PrebuiltRuntimeError, "receipt denied"
                    ),
                ):
                    self.install(single, force=True)
                self.assertEqual(before, program.read_bytes())
                self.assertEqual(old, self.record(single))
                self.assertEqual(
                    "operator credentials",
                    (self.binary.parent / "credentials.yaml").read_text(),
                )

    def test_callback_mutation_refuses_activation_and_preserves_changes(self):
        self.install(True)
        old = self.record(True)

        def change():
            self.binary.write_text("operator change")

        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "changed"):
            self.install(True, force=True, before_activate=change)
        self.assertEqual(old, self.record(True))
        self.assertEqual("operator change", self.binary.read_text())

    def test_single_file_payload_cannot_accidentally_capture_credentials(self):
        def extra(*args):
            self.download(*args)
            (args[0] / "credentials.yaml").write_text("never archive")

        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "only"):
            self.install(True, download=extra)
        self.assertFalse(self.binary.exists())
        self.assertIsNone(self.record(True))

    def test_symlinked_installed_program_is_never_followed(self):
        target = self.root / "untouched"
        target.write_text("preserve")
        self.binary.symlink_to(target)
        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "symbolic link"):
            self.install(True)
        self.assertEqual("preserve", target.read_text())

    def test_removed_pin_keeps_verified_program_and_restores_it_offline(self):
        for single in (False, True):
            with self.subTest(single=single):
                self.install(single, selector="v1.2.3")
                old = self.record(single)
                self.executed.clear()
                self.downloads.clear()
                offline = Mock(side_effect=ConnectionError("offline"))
                guard = Mock()
                result = self.install(
                    single, resolve=offline, configuration_guard=guard
                )
                self.assertEqual("reused", result["runtime_cache_status"])
                guard.assert_called_once()
                self.assertEqual([], self.executed)
                self.assertEqual(old, self.record(single))
                self.remove(single)
                result = self.install(single, resolve=offline)
                self.assertEqual("restored", result["runtime_cache_status"])
                self.assertEqual(["1.2.3"], self.executed)
                self.assertEqual([], self.downloads)
                self.assertEqual(old["selector"], self.record(single)["selector"])
                self.assertEqual(old["identity"], self.record(single)["identity"])

    def test_offline_pin_removal_still_rejects_changed_program_and_stale_config(self):
        self.install(True, selector="1.2.3")
        old = self.record(True)
        offline = Mock(side_effect=runtime.PrebuiltReleaseUnavailable("offline"))
        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "stale"):
            self.install(
                True,
                resolve=offline,
                configuration_guard=Mock(side_effect=ValueError("stale")),
            )
        self.binary.write_text("changed")
        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "differs"):
            self.install(True, resolve=offline)
        self.assertEqual(old, self.record(True))
        self.assertEqual("changed", self.binary.read_text())

    def test_offline_reuse_never_overrides_other_selection_force_or_abi(self):
        original = {"owner": "example", "repository": "project", "release": "v1.2.3"}
        moving = {**original, "release": "latest"}
        self.install(selector=json.dumps(original))
        old = self.record()
        self.remove(False)
        offline = Mock(side_effect=ConnectionError("offline"))
        for selected, options in (
            ({**moving, "owner": "different"}, {}),
            ({**moving, "family": "different"}, {}),
            ({**moving, "release": "v1.2.4"}, {}),
            (moving, {"force": True}),
            (moving, {"compatibility": {**self.compatibility, "abi": "new"}}),
        ):
            with (
                self.subTest(selected=selected, options=options),
                self.assertRaisesRegex(
                    (runtime.PrebuiltRuntimeError, OSError), "offline"
                ),
            ):
                self.install(selector=json.dumps(selected), resolve=offline, **options)
            self.assertFalse(self.directory.exists())
            self.assertEqual(old, self.record())
        self.assertEqual([], self.executed)
        self.assertEqual([], self.downloads)

    def test_offline_fallback_does_not_swallow_bad_metadata_or_change_channels(self):
        self.install(selector="v1.2.3")
        with self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "invalid release"):
            self.install(
                resolve=Mock(
                    side_effect=runtime.PrebuiltRuntimeError("invalid release")
                )
            )
        self.install(True, selector="nightly")
        with self.assertRaisesRegex(runtime.PrebuiltReleaseUnavailable, "offline"):
            self.install(
                True,
                resolve=Mock(side_effect=runtime.PrebuiltReleaseUnavailable("offline")),
            )

    def test_removing_pin_cannot_advance_a_cold_start_to_another_major(self):
        self.install(selector="v1.2.3")
        receipt = self.record()
        self.remove(False)
        self.version = "2.0.0"
        with patch("utils.dependencies.get_api_state") as api:
            result = self.install(process_name="Sonarr Family")
        self.assertEqual(
            "Sonarr Family", api.return_value.set_update_status.call_args.args[0]
        )
        self.assertEqual(result["runtime_cache_status"], "restored")
        self.assertEqual(self.record()["identity"], receipt["identity"])
        self.assertEqual(self.record()["selector"], "v1.2.3")
        self.assertEqual(
            api.return_value.set_update_status.call_args.args[1][
                "major_update_version"
            ],
            "2.0.0",
        )
        self.assertEqual(self.downloads, [])

    def test_forced_resolution_rechecks_before_replacing_an_accepted_program(self):
        self.install()
        receipt = self.record()
        self.downloads.clear()
        self.version = "2.1.0"
        activate = Mock()
        with major_update_scope("v2.0.0"), self.assertRaises(MajorUpdateRequired):
            self.install(force=True, before_activate=activate)
        activate.assert_not_called()
        self.assertFalse(self.downloads)
        self.assertEqual(receipt, self.record())
        with major_update_scope("v2.1.0"):
            self.install(force=True, before_activate=activate)
        activate.assert_called_once()
        self.assertEqual(self.record()["identity"]["version"], "2.1.0")

    def test_explicit_new_selector_is_not_misclassified_as_unknown_legacy(self):
        self.install(True)
        self.version = "2.0.0"
        legacy = Mock(side_effect=AssertionError("a ROOTrecord is not legacy"))
        self.install(True, selector="v2.0.0", legacy_untrusted_identity=legacy)
        self.assertEqual("2.0.0", self.record(True)["identity"]["version"])
        self.assertEqual("qualified-program:2.0.0", self.binary.read_text())
        legacy.assert_not_called()

    def test_unknown_legacy_without_marker_is_not_executed_or_given_authority(self):
        self.binary.write_text("unknown legacy")
        result = self.install(
            True,
            legacy_untrusted_identity=lambda _path: None,
            probe=Mock(side_effect=AssertionError("no ROOTprobe")),
        )
        self.assertEqual("reused_uncached", result["runtime_cache_status"])
        self.assertIsNone(result["identity"])
        self.assertIsNone(self.record(True))

    def test_known_legacy_pin_mismatch_prepares_explicit_target(self):
        self.binary.write_text("known old legacy")
        result = self.install(True, legacy_untrusted_identity=lambda _path: False)
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual("1.2.3", self.record(True)["identity"]["version"])

    def test_invalid_resolved_target_is_rejected_before_download_or_probe(self):
        download, probe = Mock(), Mock()
        with self.assertRaises(runtime.PrebuiltRuntimeError):
            self.install(
                True,
                resolve=lambda: {
                    **self.identity(),
                    "package_url": "http://example.invalid/program",
                },
                download=download,
                probe=probe,
            )
        download.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(self.binary.exists())

    def test_parent_swap_after_last_preparation_check_cannot_redirect_file_activation(
        self,
    ):
        original_activate = runtime._FileReleaseTransaction.activate_file
        other = self.root / "other-state"
        other.mkdir()
        (other / "operator-sentinel").write_text("untouched")
        saved = self.binary.parent.with_name("original-state")

        def swapped(transaction, source, **options):
            self.binary.parent.rename(saved)
            self.binary.parent.symlink_to(other, target_is_directory=True)
            return original_activate(transaction, source, **options)

        with (
            patch.object(runtime._FileReleaseTransaction, "activate_file", swapped),
            self.assertRaisesRegex(runtime.PrebuiltRuntimeError, "parent changed"),
        ):
            self.install(True)
        self.assertFalse((other / "binary").exists())
        self.assertEqual("untouched", (other / "operator-sentinel").read_text())
        self.assertEqual(
            "operator credentials", (saved / "credentials.yaml").read_text()
        )
        self.assertIsNone(self.record(True))


if __name__ == "__main__":
    unittest.main()
