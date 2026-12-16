"""Retained f1 binding proofs survive one declared-default upgrade, not edits."""

from __future__ import annotations

import copy
from functools import wraps
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

_MODULE = "tests.test_cleanuparr_transition_binding_compat"
_CHILD = "DUMB_BINDING_COMPAT_TEST_ID"


def isolated_binding(method):
    @wraps(method)
    def run(self):
        identifier = f"{_MODULE}.{type(self).__name__}.{method.__name__}"
        if os.environ.get(_CHILD) == identifier:
            return method(self)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", identifier],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, _CHILD: identifier},
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    return run


class LegacyBindingCompatibilityTests(unittest.TestCase):
    def setUp(self):
        if not os.environ.get(_CHILD):
            return
        from tests.support.cleanuparr_legacy_binding_fixture import (
            LEGACY_TEMPLATE,
            isolated_controller_class,
            legacy_launch_config,
        )

        self.project = Path(__file__).resolve().parents[1]
        self.current_defaults = json.loads(
            (self.project / "utils/dumb_config.json").read_text()
        )
        self.controller_class = isolated_controller_class(
            self.project, self.current_defaults
        )
        from tests.test_cleanuparr_transition_creation import TargetCreationTests
        from utils import cleanuparr_runtime, cleanuparr_transition
        from utils import cleanuparr_transition_persistence
        from utils import cleanuparr_transition_target

        self.runtime = cleanuparr_runtime
        self.transition = cleanuparr_transition
        self.persistence = cleanuparr_transition_persistence
        self.targets = cleanuparr_transition_target
        self.legacy_launch = legacy_launch_config
        self.fixture = TargetCreationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        old_defaults = copy.deepcopy(self.current_defaults)
        old_defaults["cleanuparr"]["instances"]["Default"] = copy.deepcopy(
            LEGACY_TEMPLATE
        )
        self.old_defaults = self.fixture.root / "legacy-defaults.json"
        self.old_defaults.write_text(json.dumps(old_defaults))
        merger = object.__new__(self.controller_class)
        self.fixture.config = merger._prune_extraneous_keys(
            merger._merge_configs(self.fixture.config, old_defaults), old_defaults
        )
        self.fixture.manager.config = self.fixture.config
        self.fixture.manager.default_config_path = str(self.old_defaults)
        self.fixture.disk.write_text(json.dumps(self.fixture.config))
        self.fixture.source = self.fixture.config["neutarr"]["instances"][
            self.fixture.source_name
        ]
        self.install_calls = []
        self.failed_install = False
        self.render = self.legacy_launch

        def install(name, enable_update):
            self.install_calls.append((name, enable_update))
            if self.failed_install:
                return None, "Fixture legacy installation failed"
            target = self.target()
            target.update(self.render(target))
            self.fixture.manager._atomic_write(self.fixture.config)
            self.fixture.handler.process_names[name] = SimpleNamespace(
                poll=lambda: None
            )
            return True, None

        self.fixture.updater = SimpleNamespace(auto_update=install)

    def target(self):
        return self.fixture.config["cleanuparr"]["instances"][self.fixture.source_name]

    def native_bytes(self):
        return (
            self.fixture.native_file.read_bytes(),
            (self.fixture.root / "sonarr.xml").read_bytes(),
        )

    def record_bytes(self):
        roots = (Path(self.fixture.directory), self.fixture.root / "private")
        return {
            str(path.relative_to(self.fixture.root)): path.read_bytes()
            for root in roots
            if root.exists()
            for path in root.rglob("*.json")
        }

    def normalize(self, *, render=False, materialize=True):
        merger = object.__new__(self.controller_class)
        self.fixture.config = merger._prune_extraneous_keys(
            merger._merge_configs(self.fixture.config, self.current_defaults),
            self.current_defaults,
        )
        self.fixture.manager.config = self.fixture.config
        self.fixture.manager.default_config_path = str(
            self.project / "utils/dumb_config.json"
        )
        if render:
            self.target().update(self.runtime.cleanuparr_launch_config(self.target()))
        self.render = self.runtime.cleanuparr_launch_config
        if materialize:
            self.fixture.disk.write_text(json.dumps(self.fixture.config))

    def legacy(self, *, failed=False, late_failure=False):
        self.failed_install = failed
        plan = self.fixture.preview()
        with patch.object(self.runtime, "cleanuparr_launch_config", self.legacy_launch):
            if late_failure:
                with (
                    patch.object(
                        self.targets,
                        "_wait_ready",
                        side_effect=ValueError("Fixture native readiness failed"),
                    ),
                    self.assertRaisesRegex(
                        ValueError, "Fixture native readiness failed"
                    ),
                ):
                    self.fixture.prepare(plan)
                result = None
            elif failed:
                with self.assertRaisesRegex(
                    ValueError, "installation or configuration"
                ):
                    self.fixture.prepare(plan)
                result = None
            else:
                result = self.fixture.prepare(plan)
        self.failed_install = False
        self.render = self.runtime.cleanuparr_launch_config
        self.assertNotIn("bind_address", self.target())
        self.legacy_target = copy.deepcopy(self.target())
        self.original_plan = plan
        self.receipt_path = self.targets._receipt_path(
            self.fixture.source_name, self.fixture.directory
        )
        self.receipt = self.targets.read_ownership(self.receipt_path)
        self.assertEqual(self.receipt["protocol_version"], 1)
        self.assertNotIn("bind_address", self.receipt["proposal"])
        evidence = self.fixture.root / "original-receipt.evidence"
        evidence.write_bytes(self.receipt_path.read_bytes())
        self.evidence = evidence, evidence.read_bytes()
        return result

    def assert_evidence(self, native):
        self.assertEqual(self.native_bytes(), native)
        self.assertEqual(self.evidence[0].read_bytes(), self.evidence[1])

    def prepared_record(self, prepared):
        path = self.transition._path(
            prepared["prepared_id"], directory=self.fixture.directory
        )
        return path, self.transition.read_ownership(path)

    @isolated_binding
    def test_frozen_legacy_producer_has_pre_c8_failed_receipt_layout(self):
        self.legacy(failed=True)
        self.assertEqual(self.receipt["stage"], "provision_failed")
        self.assertTrue(self.receipt["configuration_written"])
        self.assertEqual(self.receipt["failed_stage"], "installing")
        self.assertNotIn("runtime_identity", self.receipt)
        self.assertEqual(
            self.fixture.preview()["source_fingerprint"],
            self.original_plan["source_fingerprint"],
        )

    @isolated_binding
    def test_failed_preview_after_actual_default_merge_is_read_only(self):
        self.legacy(failed=True)
        native, records = self.native_bytes(), self.record_bytes()
        for materialize in (False, True):
            with self.subTest(materialize=materialize):
                self.normalize(materialize=materialize)
                changed = {
                    key
                    for key in set(self.legacy_target) | set(self.target())
                    if self.legacy_target.get(key) != self.target().get(key)
                }
                self.assertEqual(changed, {"bind_address"})
                self.assertEqual(self.target()["bind_address"], "0.0.0.0")
                raw = json.loads(self.fixture.disk.read_text())
                self.assertEqual(
                    "bind_address"
                    in raw["cleanuparr"]["instances"][self.fixture.source_name],
                    materialize,
                )
                self.fixture.preview()
                self.assertEqual(self.record_bytes(), records)
        self.assertEqual(len(self.install_calls), 1)
        self.assert_evidence(native)

    def check_failed_retry(self, *, materialize):
        self.legacy(failed=True)
        native = self.native_bytes()
        self.normalize(materialize=materialize)
        prepared = self.fixture.prepare(self.original_plan)
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "0.0.0.0")
        self.assertEqual(len(self.install_calls), 2)
        self.assertTrue(self.fixture.handler.running)
        self.assertFalse(self.fixture.api.policy["seeker"]["searchEnabled"])
        self.assert_evidence(native)

    @isolated_binding
    def test_failed_retry_with_ram_hydration_reaches_current_native_setup(self):
        self.check_failed_retry(materialize=False)

    @isolated_binding
    def test_failed_retry_with_materialized_default_reaches_current_native_setup(self):
        self.check_failed_retry(materialize=True)

    def check_running_legacy_retry_then_restart(self, *, action, materialize=True):
        self.legacy(late_failure=True)
        native = self.native_bytes()
        self.assertEqual(self.receipt["stage"], "provision_failed")
        self.assertEqual(self.receipt["failed_stage"], "awaiting_native_api")
        self.assertEqual(self.receipt["runtime_identity"], "fixture-runtime")
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "127.0.0.1")
        target_process = self.fixture.handler.process_names[
            self.target()["process_name"]
        ]
        self.assertIsNone(target_process.poll())
        self.assertFalse(list(Path(self.fixture.directory).glob("*.json")))
        self.normalize(materialize=materialize)
        self.assertEqual(self.target()["bind_address"], "0.0.0.0")
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "127.0.0.1")
        raw_before = json.loads(self.fixture.disk.read_text())
        try:
            prepared = self.fixture.prepare(self.original_plan)
        finally:
            self.assertEqual(
                len(self.install_calls), 1, "Running legacy retry must skip installer"
            )
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(
            len(self.install_calls), 1, "Running legacy retry must skip installer"
        )
        path, record = self.prepared_record(prepared)
        self.assertIn("target_identity", record)
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "0.0.0.0")
        expected_raw = copy.deepcopy(raw_before)
        expected_raw["cleanuparr"]["instances"][self.fixture.source_name]["env"][
            "BIND_ADDRESS"
        ] = "0.0.0.0"
        raw_after = json.loads(self.fixture.disk.read_text())
        self.assertEqual(raw_after, expected_raw)
        self.assertEqual(
            "bind_address"
            in raw_after["cleanuparr"]["instances"][self.fixture.source_name],
            materialize,
        )
        self.assertIs(
            self.fixture.handler.process_names[self.target()["process_name"]],
            target_process,
        )
        self.target().update(self.runtime.cleanuparr_launch_config(self.target()))
        self.fixture.manager._atomic_write(self.fixture.config)
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "0.0.0.0")
        if action == "cutover":
            result = self.transition.cutover_transition(
                self.fixture.manager,
                self.fixture.handler,
                prepared["prepared_id"],
                prepared["source_fingerprint"],
                True,
                directory=self.fixture.directory,
                client_factory=self.fixture.api.factory,
            )
            self.assertEqual(result["status"], "cutover_complete")
        else:
            result = self.transition.rollback_transition(
                self.fixture.manager,
                self.fixture.handler,
                prepared["prepared_id"],
                directory=self.fixture.directory,
                client_factory=self.fixture.api.factory,
            )
            self.assertEqual(result["status"], "rolled_back")
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual(
            self.transition.read_ownership(path)["target_identity"],
            record["target_identity"],
        )
        self.assert_evidence(native)

    @isolated_binding
    def test_running_legacy_failure_retry_then_rendered_restart_can_cut_over(self):
        self.check_running_legacy_retry_then_restart(action="cutover")

    @isolated_binding
    def test_running_legacy_failure_retry_then_rendered_restart_can_roll_back(self):
        self.check_running_legacy_retry_then_restart(action="rollback")

    @isolated_binding
    def test_running_legacy_failure_ram_only_retry_then_restart_can_roll_back(self):
        self.check_running_legacy_retry_then_restart(
            action="rollback", materialize=False
        )

    @isolated_binding
    def test_prepared_preview_and_configuration_guard_preserve_legacy_records(self):
        prepared = self.legacy()
        _path, record = self.prepared_record(prepared)
        native, records = self.native_bytes(), self.record_bytes()
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "127.0.0.1")
        for materialize in (False, True):
            with self.subTest(materialize=materialize):
                self.normalize(materialize=materialize)
                self.fixture.preview()
                self.persistence.validate_configuration(
                    self.fixture.manager, copy.deepcopy(record["configuration_guard"])
                )
                self.assertEqual(self.record_bytes(), records)
        self.assert_evidence(native)

    def check_prepared_rollback(self, *, materialize):
        prepared = self.legacy()
        path, record = self.prepared_record(prepared)
        native = self.native_bytes()
        self.normalize(render=True, materialize=materialize)
        self.assertEqual(self.target()["env"]["BIND_ADDRESS"], "0.0.0.0")
        self.persistence.validate_configuration(
            self.fixture.manager, copy.deepcopy(record["configuration_guard"])
        )
        result = self.transition.rollback_transition(
            self.fixture.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        self.assertEqual(result["status"], "rolled_back")
        retained = self.transition.read_ownership(path)
        self.assertEqual(retained["target_identity"], record["target_identity"])
        self.assertEqual(retained["source_fingerprint"], record["source_fingerprint"])
        self.assert_evidence(native)

    @isolated_binding
    def test_prepared_hydrated_rendered_listener_can_rollback_without_relabelling(self):
        self.check_prepared_rollback(materialize=False)

    @isolated_binding
    def test_prepared_materialized_rendered_listener_can_rollback_without_relabelling(
        self,
    ):
        self.check_prepared_rollback(materialize=True)

    def check_prepared_cutover(self, *, materialize):
        prepared = self.legacy()
        native = self.native_bytes()
        self.normalize(render=True, materialize=materialize)
        result = self.transition.cutover_transition(
            self.fixture.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        self.assertEqual(result["status"], "cutover_complete")
        self.assertFalse(self.fixture.handler.running)
        self.assertFalse(
            self.fixture.config["neutarr"]["instances"][self.fixture.source_name][
                "enabled"
            ]
        )
        self.assert_evidence(native)

    @isolated_binding
    def test_prepared_hydrated_listener_can_cut_over_with_exact_leaf_preimages(self):
        self.check_prepared_cutover(materialize=False)

    @isolated_binding
    def test_prepared_materialized_listener_can_cut_over_with_exact_leaf_preimages(
        self,
    ):
        self.check_prepared_cutover(materialize=True)

    @isolated_binding
    def test_legacy_unrelated_target_edits_remain_refused(self):
        prepared = self.legacy()
        _path, record = self.prepared_record(prepared)
        self.normalize()
        original = copy.deepcopy(self.fixture.config)
        native, records = self.native_bytes(), self.record_bytes()
        edits = {
            "environment": lambda target: target["env"].update(
                UNRELATED_OPTION="changed"
            ),
            "port": lambda target: target.update(port=12099),
            "core": lambda target: target.update(core_service="riven"),
            "path": lambda target: target.update(config_dir="/reserved-example/other"),
            "credential": lambda target: target.update(api_key="fixture-changed-key"),
        }
        for name, edit in edits.items():
            with self.subTest(name=name):
                self.fixture.config = copy.deepcopy(original)
                self.fixture.manager.config = self.fixture.config
                edit(self.target())
                self.fixture.disk.write_text(json.dumps(self.fixture.config))
                with self.assertRaises(ValueError):
                    self.fixture.preview()
                with self.assertRaises(ValueError):
                    self.persistence.validate_configuration(
                        self.fixture.manager,
                        copy.deepcopy(record["configuration_guard"]),
                    )
        self.assertEqual(self.record_bytes(), records)
        self.assert_evidence(native)

    @isolated_binding
    def test_legacy_explicit_loopback_selection_is_not_a_default_upgrade(self):
        self.legacy()
        self.normalize()
        self.target()["bind_address"] = "127.0.0.1"
        self.fixture.disk.write_text(json.dumps(self.fixture.config))
        with self.assertRaises(ValueError):
            self.fixture.preview()

    @isolated_binding
    def test_current_receipt_binding_edits_are_not_accepted_as_legacy(self):
        self.normalize()
        prepared = self.fixture.prepare()
        _path, record = self.prepared_record(prepared)
        original = copy.deepcopy(self.fixture.config)
        for field in ("declared", "environment"):
            with self.subTest(field=field):
                self.fixture.config = copy.deepcopy(original)
                self.fixture.manager.config = self.fixture.config
                if field == "declared":
                    self.target()["bind_address"] = "127.0.0.1"
                else:
                    self.target()["env"]["BIND_ADDRESS"] = "127.0.0.1"
                self.fixture.disk.write_text(json.dumps(self.fixture.config))
                with self.assertRaises(ValueError):
                    self.fixture.preview()
                with self.assertRaises(ValueError):
                    self.persistence.validate_configuration(
                        self.fixture.manager,
                        copy.deepcopy(record["configuration_guard"]),
                    )

    @isolated_binding
    def test_legacy_upgrade_never_exempts_source_or_arr_edits(self):
        prepared = self.legacy()
        _path, record = self.prepared_record(prepared)
        self.normalize()
        original = copy.deepcopy(self.fixture.config)
        for family, instance, field, value in (
            ("neutarr", self.fixture.source_name, "core_service", "riven"),
            ("sonarr", "Library", "port", 8999),
        ):
            with self.subTest(family=family):
                self.fixture.config = copy.deepcopy(original)
                self.fixture.manager.config = self.fixture.config
                self.fixture.config[family]["instances"][instance][field] = value
                self.fixture.disk.write_text(json.dumps(self.fixture.config))
                with self.assertRaises(ValueError):
                    self.persistence.validate_configuration(
                        self.fixture.manager,
                        copy.deepcopy(record["configuration_guard"]),
                    )

    @isolated_binding
    def test_default_upgrade_does_not_relax_exact_raw_owned_leaf_preimages(self):
        prepared = self.legacy()
        _path, record = self.prepared_record(prepared)
        self.normalize()
        original = copy.deepcopy(self.fixture.config)
        records = self.record_bytes()
        for field, value in (
            ("arr_instances", ["sonarr.changed"]),
            ("auto_setup", True),
        ):
            with self.subTest(field=field):
                self.fixture.config = copy.deepcopy(original)
                self.fixture.manager.config = self.fixture.config
                self.target()[field] = value
                self.fixture.disk.write_text(json.dumps(self.fixture.config))
                with self.assertRaises(ValueError):
                    self.persistence.validate_configuration(
                        self.fixture.manager,
                        copy.deepcopy(record["configuration_guard"]),
                        owned_ram_changes=True,
                    )
        self.assertEqual(self.record_bytes(), records)

    @isolated_binding
    def test_explicit_legacy_native_loopback_is_refused_without_file_rewrite(self):
        state = self.fixture.root / "native-state"
        state.mkdir(mode=0o700)
        native = state / "cleanuparr.json"
        native.write_text(json.dumps({"BIND_ADDRESS": "127.0.0.1"}) + "\n")
        native.chmod(0o600)
        before = native.read_bytes(), native.stat()
        with self.assertRaisesRegex(
            self.runtime.CleanuparrConfigurationError, "native PORT, BIND_ADDRESS"
        ):
            self.runtime.prepare_cleanuparr_configuration(
                {
                    "runtime_dir": str(self.fixture.root / "native-program"),
                    "config_dir": str(state),
                    "port": 11011,
                    "bind_address": "0.0.0.0",
                },
                {"puid": os.geteuid(), "pgid": os.getegid()},
            )
        after = native.stat()
        self.assertEqual(native.read_bytes(), before[0])
        self.assertEqual(
            (after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_gid),
            (
                before[1].st_dev,
                before[1].st_ino,
                before[1].st_mode,
                before[1].st_uid,
                before[1].st_gid,
            ),
        )

    @isolated_binding
    def test_state_wrapper_compatibility_is_scoped_only_to_cleanuparr_targets(self):
        from utils.cleanuparr_transition_identity import target_state_identity_matches
        from utils.integration_ownership import fingerprint

        old = {"present": True, "value": {"enabled": True, "port": 11011}}
        current = copy.deepcopy(old)
        current["value"]["bind_address"] = "0.0.0.0"
        expected = fingerprint(old)
        self.assertTrue(
            target_state_identity_matches(
                ("cleanuparr", "instances", "Legacy"), current, expected
            )
        )
        for path in (
            ("sonarr", "instances", "Legacy"),
            ("neutarr", "instances", "Legacy"),
            ("cleanuparr",),
        ):
            with self.subTest(path=path):
                self.assertFalse(target_state_identity_matches(path, current, expected))


if __name__ == "__main__":
    unittest.main()
