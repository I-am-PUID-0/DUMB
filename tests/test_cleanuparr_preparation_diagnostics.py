"""Useful preparation failures must never expose native output or credentials."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from tests import test_cleanuparr_transition_creation as creation_fixture
from utils import cleanuparr_transition as transition
from utils import cleanuparr_transition_jobs as jobs
from utils import cleanuparr_transition_target as targets
from utils.cleanuparr_transition_errors import (
    PreparationFailure,
    failed_setup_result,
    failure_diagnostics,
    safe_failure_frames,
)
from utils.integration_ownership import read_ownership, write_ownership


class PreparationDiagnosticTests(unittest.TestCase):
    def test_exact_controlled_setup_refusal_is_actionable(self):
        failure = failed_setup_result(
            "Cleanuparr state requires owned parents without shared writes."
        )
        result = failure_diagnostics(failure, "installing_target")
        self.assertEqual(result["reason_code"], "state_permissions")
        self.assertEqual(result["failed_phase"], "native_setup")
        self.assertIn("permissions", result["error"])
        self.assertIn("NeutArr", result["error"])

    def test_arbitrary_native_output_and_exception_text_are_never_published(self):
        private = "fixture-private-response-password-do-not-export"
        for error in (ValueError(private), failed_setup_result(private)):
            with self.subTest(error_type=type(error).__name__):
                result = failure_diagnostics(error, "native_connections")
                self.assertNotIn(private, json.dumps(result))
                self.assertIn(
                    result["reason_code"], {"preparation_error", "native_setup_failed"}
                )

    def test_mutated_diagnostic_attributes_cannot_export_arbitrary_values(self):
        private = "fixture-private-diagnostic-do-not-export"
        error = PreparationFailure("state_permissions")
        error.reason_code = private
        error.failed_phase = private
        result = failure_diagnostics(error, private)
        self.assertEqual(result["reason_code"], "preparation_error")
        self.assertEqual(result["failed_phase"], "preparing")
        self.assertNotIn(private, json.dumps(result))

    def test_code_locations_exclude_exception_text_locals_and_source_lines(self):
        private = "fixture-private-trace-data-do-not-export"
        namespace = {}
        exec(  # noqa: S102 - fixed test function; the value is an argument, not code
            compile(
                "def fail(value):\n    private_local = value\n    raise ValueError(value)\n",
                "/utils/cleanuparr_diagnostic_fixture.py",
                "exec",
            ),
            namespace,
        )
        try:
            namespace["fail"](private)
        except ValueError as error:
            frames = safe_failure_frames(error)
        self.assertEqual(
            frames,
            [
                {
                    "file": "utils/cleanuparr_diagnostic_fixture.py",
                    "line": 3,
                    "function": "fail",
                }
            ],
        )
        self.assertNotIn(private, json.dumps(frames))
        self.assertTrue(
            all(set(frame) == {"file", "line", "function"} for frame in frames)
        )

    def test_failed_job_retains_safe_phase_and_hides_private_receipt_fields(self):
        private = "fixture-private-native-configuration-do-not-export"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ("a" * 32 + ".json")
            write_ownership(
                path,
                {
                    "prepared_id": "a" * 32,
                    "status": "preparing",
                    "phase": "installing_target",
                    "native_before": {"sensitive": private},
                },
            )
            jobs._mark_failed(path, ValueError(private))
            saved = read_ownership(path)
            public = transition._public(saved)
        self.assertEqual(public["status"], "prepare_failed")
        self.assertEqual(public["phase"], "prepare_failed")
        self.assertEqual(public["failed_phase"], "installing_target")
        self.assertEqual(public["reason_code"], "preparation_error")
        self.assertNotIn(private, json.dumps(public))
        self.assertEqual(saved["native_before"]["sensitive"], private)

    def check_failed_updater(self, message, code):
        fixture = creation_fixture.TargetCreationTests(
            "test_preview_proposes_missing_same_named_target_without_writes"
        )
        fixture.setUp()
        try:
            fixture.updater = SimpleNamespace(
                auto_update=lambda *_args, **_kw: (None, message)
            )
            original_source = fixture.native_file.read_bytes()
            with self.assertRaises(PreparationFailure):
                fixture.prepare()
            receipt = read_ownership(
                targets._receipt_path(fixture.source_name, fixture.directory)
            )
            self.assertEqual(receipt["stage"], "provision_failed")
            self.assertEqual(receipt["failed_stage"], "installing")
            self.assertEqual(receipt["failure"]["reason_code"], code)
            self.assertEqual(receipt["failure"]["failed_phase"], "native_setup")
            self.assertEqual(fixture.native_file.read_bytes(), original_source)
            self.assertTrue(fixture.handler.running)
            return receipt
        finally:
            fixture.doCleanups()

    def test_updater_refusal_survives_target_and_worker_wrappers(self):
        self.check_failed_updater(
            "Cleanuparr state requires owned parents without shared writes.",
            "state_permissions",
        )

    def test_unknown_updater_output_stays_generic_in_retained_failure(self):
        private = "fixture-private-updater-output-do-not-export"
        receipt = self.check_failed_updater(private, "native_setup_failed")
        self.assertNotIn(private, json.dumps(receipt))


if __name__ == "__main__":
    unittest.main()
