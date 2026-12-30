"""The reviewed converter is neither a moving release nor a user-supplied pin."""

import hashlib
from pathlib import Path
import stat
import json
import sqlite3
import unittest
from unittest.mock import patch

from tests import test_infinidysk_v2_execution as execution
from tests import test_infinidysk_v2_import_report as reports
from tests import test_infinidysk_v2_migration as migration
from tests import test_infinidysk_v2_prepared as prepared
from utils import infinidysk_v2_importer as importer
from utils import infinidysk_v2_runtime as runtime
from utils.infinidysk_v2_execution import ContainedImportError
from utils.infinidysk_v2_prepared import verified_activation_runtime
from utils.infinidysk_v2_support import LEGACY_IMPORTER, V2_RELEASE


class ImporterPlanTests(unittest.TestCase):
    setUp = migration.InfiniDyskV2MigrationTests.setUp
    tearDown = migration.InfiniDyskV2MigrationTests.tearDown
    new_manager = migration.InfiniDyskV2MigrationTests.new_manager
    preview_request = migration.InfiniDyskV2MigrationTests.preview_request
    wait = migration.InfiniDyskV2MigrationTests.wait
    install_runtime = prepared.PreparedMigrationTests.install_runtime

    def add_history_links(self):
        with sqlite3.connect(self.source / "db.sqlite") as db:
            db.execute("CREATE TABLE DavItems(Id TEXT, HistoryItemId TEXT)")

    def test_wal_aware_preview_selects_schema_not_release_preference(self):
        self.assertEqual(self.manager.status()["importer_version"], "v2.4.0")
        legacy, request = self.preview_request()
        self.assertEqual(legacy["importer_version"], LEGACY_IMPORTER)
        database = sqlite3.connect(self.source / "db.sqlite")
        self.addCleanup(database.close)
        database.execute("PRAGMA journal_mode=WAL")
        database.execute("CREATE TABLE DavItems(Id TEXT, HistoryItemId TEXT)")
        database.commit()
        current = self.manager.preview(
            {"mode": "migrate", "importer_version": LEGACY_IMPORTER}
        )
        self.assertTrue(current["ready"], current["blockers"])
        self.assertEqual(current["target"]["importer_version"], V2_RELEASE)
        self.assertEqual(current["importer_version"], V2_RELEASE)
        self.assertTrue(any(V2_RELEASE in warning for warning in current["warnings"]))
        self.assertNotEqual(current["plan_fingerprint"], legacy["plan_fingerprint"])
        with self.assertRaisesRegex(migration.InfiniDyskV2MigrationError, "changed"):
            self.manager._request_plan(request)
        self.assertEqual(self.executor.calls, [])

    def test_inconclusive_live_read_blocks_before_quiescing(self):
        _, request = self.preview_request()
        with patch("utils.infinidysk_v2_migration.observe_queue", return_value=None):
            preview = self.manager.preview({"mode": "migrate"})
            self.assertFalse(preview["ready"])
            self.assertIsNone(preview["importer_version"])
            self.assertNotIn("uses None", str(preview["warnings"]))
            with self.assertRaisesRegex(
                migration.InfiniDyskV2MigrationError, "source schema"
            ):
                self.manager._request_plan(request)
        self.assertEqual(self.executor.calls, [])

    def test_retained_legacy_program_blocks_new_pin_before_downtime(self):
        self.add_history_links()
        _, request = self.preview_request()
        program = self.install_runtime(legacy_marker=True)
        original = (program / "infinidysk").read_bytes()
        preview = self.manager.preview({"mode": "migrate"})
        self.assertFalse(preview["ready"])
        self.assertIn("native program directory", " ".join(preview["blockers"]))
        with self.assertRaisesRegex(
            migration.InfiniDyskV2MigrationError, "native program directory"
        ):
            self.manager._request_plan(request)
        self.assertEqual(original, (program / "infinidysk").read_bytes())
        self.assertEqual(self.executor.calls, [])

    def final_observations(self, values):
        from utils import infinidysk_v2_migration as controller

        observe = controller.observe_queue
        reads = []
        preview, request = self.preview_request()

        def inspect(*args, **kwargs):
            if not self.executor.calls:
                return observe(*args, **kwargs)
            reads.append(1)
            links = values[len(reads) - 1]
            return None if links is None else {"count": 0, "history_links": links}

        with patch.object(controller, "observe_queue", side_effect=inspect):
            job = self.wait(self.manager.rehearse(request))
        self.assertEqual(self.executor.calls, ["rehearse"])
        self.assertEqual(len(values), len(reads))
        return job, preview, request

    def test_transient_final_observation_reuses_the_verified_rehearsal(self):
        job, preview, request = self.final_observations([None, False])
        self.assertEqual(job["status"], "rehearsed", job)
        self.assertEqual(job["result"]["plan_fingerprint"], preview["plan_fingerprint"])
        plan, _, _ = self.manager._request_plan(request)
        self.assertEqual(plan["target"]["importer_version"], LEGACY_IMPORTER)

    def test_final_observation_exhausted_cannot_authorize_cutover_or_repeat_restore(
        self,
    ):
        job, _, request = self.final_observations([None, None, None])
        self.assertEqual(job["status"], "failed_restored", job)
        self.assertIn("could not be verified after rehearsal", job["error"])
        self.assertFalse(job["result"]["validated"])
        with self.assertRaises(migration.InfiniDyskV2MigrationError):
            self.manager.start({**request, "rehearsal_job_id": job["job_id"]})
        self.assertEqual(self.executor.calls, ["rehearse"])

    def test_confirmed_final_schema_change_is_not_retried_or_rebound(self):
        job, _, _ = self.final_observations([True])
        self.assertEqual(job["status"], "failed_restored", job)
        self.assertIn("source plan changed", job["error"])

    def test_postgres_preview_uses_the_verified_catalog(self):
        self.config.config["infinidysk"]["postgres_enabled"] = True
        self.executor.supported_source_providers = ("sqlite", "postgres")
        columns = [["Id", "uuid"]]
        binding = {
            "physical_identity": {"system_identifier": "123", "database_oid": "456"},
            "schema_fingerprint": "a" * 64,
            "migration_history_fingerprint": "b" * 64,
            "terminal_migration": "20260824160000_Example",
            "session_timezone": "UTC",
            "database_size_bytes": 1024,
            "tables": {"public.DavItems": {"columns": columns}},
        }
        self.executor.preflight = lambda plan: {"source_binding": binding}
        with patch.dict(binding, tables={}):
            self.assertFalse(self.manager.preview({"mode": "migrate"})["ready"])
        first, _ = self.preview_request()
        columns.append(["HistoryItemId", "uuid"])
        second, _ = self.preview_request()
        self.assertEqual(first["importer_version"], LEGACY_IMPORTER)
        self.assertEqual(second["importer_version"], V2_RELEASE)
        self.assertNotEqual(first["plan_fingerprint"], second["plan_fingerprint"])
        self.assertNotIn("HistoryItemId", json.dumps(second))

    def test_fresh_setup_has_no_importer_and_ignores_request_pin(self):
        (self.source / "db.sqlite").unlink()
        (self.source / "db-contract.json").unlink()
        preview = self.manager.preview(
            {"mode": "fresh", "importer_version": V2_RELEASE}
        )
        self.assertIsNone(preview["importer_version"])
        self.assertIsNone(preview["target"]["importer_version"])

    def test_pre_versioned_job_accepts_only_legacy_artifact(self):
        service = self.config.config["infinidysk"]
        self.install_runtime(legacy_marker=True)
        plan = {"mode": "migrate", "target": {}}
        self.assertEqual(verified_activation_runtime(plan, service), LEGACY_IMPORTER)
        for release in (None, "latest", "v2.99.0", V2_RELEASE):
            plan["target"]["importer_version"] = release
            self.assertIsNone(verified_activation_runtime(plan, service))

    def test_stable_preparation_survives_restart_and_rolls_back_unchanged(self):
        self.add_history_links()
        original = (self.source / "db.sqlite").read_bytes()
        self.executor = prepared.PreparedExecutor()
        self.manager.executor = self.executor
        original_receipt = self.executor.receipt
        self.executor.receipt = lambda plan: {
            **original_receipt(plan),
            "importer_version": V2_RELEASE,
        }
        program = self.install_runtime(V2_RELEASE)
        marker = program / runtime.MARKER
        metadata = json.loads(marker.read_text())
        metadata["commit"] = importer.IMPORTER_COMMIT
        (program / "commit.txt").write_text(importer.IMPORTER_COMMIT)
        marker.write_text(json.dumps(metadata))
        with patch.dict(
            importer._ASSETS,
            {metadata["architecture"]: (100, "b" * 64, metadata["binary_sha256"])},
        ):
            _, request = self.preview_request()
            job = self.wait(self.manager.prepare(request))
            self.assertEqual(job["status"], "prepared", job)
            self.manager = self.new_manager()
            self.managers.append(self.manager)
            self.assertEqual(self.manager.status()["importer_version"], V2_RELEASE)
            saved = self.manager._read(self.manager._job_path(job["job_id"]))
            receipt = self.executor.receipt(saved["plan"])
            for version in (None, LEGACY_IMPORTER, "latest"):
                receipt["importer_version"] = version
                with self.assertRaisesRegex(
                    migration.InfiniDyskV2MigrationError, "importer version"
                ):
                    self.manager._validate_receipt(saved, receipt)
            # Changing both binary and local hash cannot replace the official pin.
            changed = b"replacement executable"
            (program / "infinidysk").write_bytes(changed)
            metadata["binary_sha256"] = hashlib.sha256(changed).hexdigest()
            marker.write_text(json.dumps(metadata))
            service = self.config.config["infinidysk"]
            self.assertEqual(runtime.installed_active_v2_version(service), V2_RELEASE)
            self.assertIsNone(verified_activation_runtime(saved["plan"], service))
            rolled = self.wait(
                self.manager.rollback(
                    {
                        "job_id": job["job_id"],
                        "confirmation": job["rollback_confirmation_text"],
                    }
                )
            )
        self.assertEqual(rolled["status"], "rolled_back", rolled)
        self.assertEqual(original, (self.source / "db.sqlite").read_bytes())
        self.assertEqual(self.executor.calls, ["native_conversion", "rollback"])

    def test_importer_install_never_discovers_latest_or_replaces_another_program(self):
        service = self.config.config["infinidysk"]
        program = self.install_runtime(legacy_marker=True)
        original = (program / "infinidysk").read_bytes()
        with patch.object(runtime, "resolve_v2_release") as discover:
            installed, _ = runtime.install_selected_v2_runtime(
                self.handler, "InfiniDysk", service, qualified_import=True
            )
            self.assertFalse(installed)
            discover.assert_not_called()
        self.assertEqual(original, (program / "infinidysk").read_bytes())


class ImporterExecutionTests(unittest.TestCase):
    setUp = execution.ExecutionTests.setUp
    tearDown = execution.ExecutionTests.tearDown
    resume_consumers = execution.ExecutionTests.resume_consumers

    def test_stable_activation_rechecks_the_binary_before_publishing_data(self):
        self.plan["target"]["importer_version"] = V2_RELEASE
        receipt = {"importer_version": V2_RELEASE}
        with (
            patch("utils.infinidysk_v2_execution.verified_importer", return_value=None),
            self.assertRaisesRegex(ContainedImportError, "before activation"),
        ):
            self.executor.activate(self.plan, self.workspace, self.progress, receipt)
        self.workspace["activate_config"].assert_not_called()
        self.assertFalse(self.handler.calls)

    def test_unknown_pin_refuses_before_stop(self):
        self.plan["target"]["importer_version"] = "latest"
        with self.assertRaisesRegex(ContainedImportError, "unsupported"):
            self.executor.prepare(self.plan, self.workspace, self.progress)
        self.assertFalse(self.handler.calls)
        self.native.assert_not_called()

    def test_cold_source_must_still_support_reviewed_pin(self):
        self.plan["target"]["importer_version"] = V2_RELEASE
        with self.assertRaisesRegex(ContainedImportError, "captured source"):
            self.executor.prepare(self.plan, self.workspace, self.progress)
        self.native.assert_not_called()

    def test_new_legacy_pin_refuses_newer_cold_projection(self):
        self.plan["target"]["importer_version"] = LEGACY_IMPORTER
        capture = self.workspace["capture_source"]

        def capture_linked(**kwargs):
            snapshot = capture(**kwargs)
            snapshot["source_schema"]["history_links"] = True
            return snapshot

        self.workspace["capture_source"] = capture_linked
        with self.assertRaisesRegex(ContainedImportError, "captured source"):
            self.executor.prepare(self.plan, self.workspace, self.progress)
        self.native.assert_not_called()

    def test_qualified_importer_prepares_and_activates_only_the_verified_receipt(self):
        self.plan["target"]["importer_version"] = V2_RELEASE
        capture = self.workspace["capture_source"]

        def capture_linked(**kwargs):
            snapshot = capture(**kwargs)
            snapshot["source_schema"]["history_links"] = True
            return snapshot

        self.workspace["capture_source"] = capture_linked
        with (
            patch("utils.infinidysk_v2_execution.install_v2_runtime") as legacy,
            patch(
                "utils.infinidysk_v2_execution.install_selected_v2_runtime",
                return_value=(True, None),
            ) as stable,
            patch(
                "utils.infinidysk_v2_execution.verified_importer",
                return_value=V2_RELEASE,
            ),
        ):
            receipt = self.executor.prepare(self.plan, self.workspace, self.progress)
            self.assertTrue(receipt["candidate_prepared"])
            self.assertEqual(receipt["importer_version"], V2_RELEASE)
            self.assertEqual(stable.call_args.kwargs, {"qualified_import": True})
            legacy.assert_not_called()
            candidate = Path(self.workspace["candidate_data"])
            stamp = candidate.stat()
            self.workspace["snapshot"] = {
                "candidate_identity": {
                    "device": stamp.st_dev,
                    "inode": stamp.st_ino,
                    "mode": stat.S_IFDIR,
                }
            }
            wrong = dict(receipt, importer_version=LEGACY_IMPORTER)
            with self.assertRaisesRegex(ContainedImportError, "before activation"):
                self.executor.activate(self.plan, self.workspace, self.progress, wrong)
            self.assertTrue(candidate.is_dir())
            self.workspace["activate_config"].assert_not_called()
            result = self.executor.activate(
                self.plan, self.workspace, self.progress, receipt
            )
        self.assertTrue(result["generation_2_started"])
        self.assertEqual(self.native.call_count, 1)
        self.assertEqual(self.candidate.wait_import.call_count, 1)

    def test_stable_importer_never_falls_back_on_failed_verification(self):
        self.plan["target"]["importer_version"] = V2_RELEASE
        capture = self.workspace["capture_source"]

        def capture_linked(**kwargs):
            snapshot = capture(**kwargs)
            snapshot["source_schema"]["history_links"] = True
            return snapshot

        self.workspace["capture_source"] = capture_linked
        with (
            patch("utils.infinidysk_v2_execution.install_v2_runtime") as legacy,
            patch(
                "utils.infinidysk_v2_execution.install_selected_v2_runtime",
                return_value=(True, None),
            ) as stable,
            patch("utils.infinidysk_v2_execution.verified_importer", return_value=None),
            self.assertRaisesRegex(ContainedImportError, "installed safely"),
        ):
            self.executor.prepare(self.plan, self.workspace, self.progress)
        self.assertEqual(stable.call_args.kwargs, {"qualified_import": True})
        legacy.assert_not_called()
        self.native.assert_not_called()


class ImporterHistoryCensusTests(unittest.TestCase):
    setUp = reports.ImportReportTests.setUp
    verify = reports.ImportReportTests.verify

    def test_review_proof_binds_changed_source_history_links(self):
        report = reports.native_report(
            1, skipped=[("/content/second.mkv", "no metadata blob")]
        )
        with sqlite3.connect(self.source) as database:
            database.execute("ALTER TABLE DavItems ADD COLUMN HistoryItemId TEXT")
        before = self.verify(report)["omission_proof"]
        with sqlite3.connect(self.source) as database:
            database.execute(
                "UPDATE DavItems SET HistoryItemId=? WHERE Id=?",
                (str(self.history), str(self.first)),
            )
        after = self.verify(report)["omission_proof"]
        with self.assertRaisesRegex(reports.OmissionProofError, "census changed"):
            reports.verify_omission_subset(before, after)
