"""Setup and database migration share one lifecycle admission boundary."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import MagicMock, patch

from utils.arr_postgres_migration import (
    ArrPostgresMigrationError,
    ArrPostgresMigrationManager,
)


class SetupPostgresAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.manager = ArrPostgresMigrationManager(self.temp.name)

    def test_every_service_job_rejects_reserved_setup_before_preflight_or_job_write(
        self,
    ):
        for family, instance in (
            ("sonarr", "TV"),
            ("radarr", "Movies"),
            ("infinidysk", None),
        ):
            with self.subTest(family=family):
                config = MagicMock()
                config.find_key_for_process.return_value = (family, instance)
                with (
                    patch(
                        "utils.infinidysk_migration.INFINIDYSK_MIGRATION_MANAGER"
                    ) as namespace,
                    patch(
                        "utils.arr_postgres_migration.infinidysk_external_mutation_active",
                        return_value=True,
                    ),
                    patch.object(self.manager, "_create_job_admitted") as admitted,
                ):
                    namespace.has_blocking_job.return_value = False
                    with self.assertRaisesRegex(
                        ArrPostgresMigrationError, "Another DUMB operation"
                    ):
                        self.manager.create_job(
                            config,
                            MagicMock(),
                            MagicMock(),
                            MagicMock(),
                            "Fixture service",
                            "rehearsal",
                            False,
                            "MIGRATE Fixture service",
                            True,
                            True,
                            True,
                        )
                    admitted.assert_not_called()
                self.assertFalse(self.manager.jobs_dir.exists())

    def test_all_rollbacks_reject_reserved_setup_before_native_or_job_mutation(self):
        for family in ("sonarr", "radarr", "infinidysk"):
            with (
                self.subTest(family=family),
                patch.object(
                    self.manager, "get_job", return_value={"service_key": family}
                ),
                patch(
                    "utils.arr_postgres_migration.infinidysk_external_mutation_active",
                    return_value=True,
                ),
                patch.object(self.manager, "_reserve_rollback") as reserve,
            ):
                with self.assertRaisesRegex(
                    ArrPostgresMigrationError, "Another DUMB operation"
                ):
                    self.manager.rollback_job(
                        "a" * 32,
                        "ROLLBACK Fixture",
                        MagicMock(),
                        MagicMock(),
                        MagicMock(),
                    )
                reserve.assert_not_called()

    def test_arr_rollback_also_rejects_namespace_migration_before_reservation(self):
        with (
            patch.object(
                self.manager, "get_job", return_value={"service_key": "sonarr"}
            ),
            patch(
                "utils.arr_postgres_migration.infinidysk_external_mutation_active",
                return_value=False,
            ),
            patch(
                "utils.arr_postgres_migration.infinidysk_namespace_migration_active",
                return_value=True,
            ),
            patch.object(self.manager, "_reserve_rollback") as reserve,
        ):
            with self.assertRaisesRegex(
                ArrPostgresMigrationError, "namespace migration"
            ):
                self.manager.rollback_job(
                    "a" * 32, "ROLLBACK Fixture", MagicMock(), MagicMock(), MagicMock()
                )
            reserve.assert_not_called()

    def test_setup_guard_sees_all_services_active_and_recovery_states(self):
        payload = {
            "job_id": "a" * 32,
            "service_key": "sonarr",
            "process_name": "Fixture Sonarr",
            "worker_pid": os.getpid(),
            "worker_id": self.manager._worker_id,
        }
        self.manager._create_job(
            uuid.UUID(hex=payload["job_id"]), {**payload, "status": "queued"}
        )
        for status, rollback, expected in (
            ("queued", False, True),
            ("running", False, True),
            ("rolling_back", False, True),
            ("rollback_failed", False, True),
            ("failed", True, True),
            ("interrupted", True, True),
            ("failed", False, False),
            ("completed", True, False),
            ("rolled_back", False, False),
        ):
            with self.subTest(status=status):
                self.manager._save(
                    {**payload, "status": status, "rollback_available": rollback}
                )
                self.assertEqual(self.manager.has_setup_conflicting_job(), expected)
        self.manager._active_processes.add("Fixture Sonarr")
        self.assertTrue(self.manager.has_setup_conflicting_job())

    def test_unreadable_migration_evidence_blocks_setup_conservatively(self):
        payload = {"job_id": "a" * 32, "service_key": "sonarr", "status": "completed"}
        self.manager._create_job(uuid.UUID(hex=payload["job_id"]), payload)
        path = self.manager.jobs_dir / (payload["job_id"] + ".json")
        for raw in ("{broken", "[]"):
            with self.subTest(raw=raw):
                path.write_text(raw)
                self.assertTrue(self.manager.has_setup_conflicting_job())

    def test_legacy_readable_modes_stay_blocked_without_repair_or_job_mutation(self):
        payload = {"job_id": "a" * 32, "status": "completed"}
        self.manager._create_job(uuid.UUID(hex=payload["job_id"]), payload)
        path = self.manager.jobs_dir / (payload["job_id"] + ".json")
        path.chmod(0o644)
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(self.manager, "get_job") as get_job:
            blocker = self.manager.setup_admission_blocker()
        self.assertEqual(blocker["code"], "migration_metadata_unreadable")
        self.assertIn("0600", blocker["message"])
        self.assertIn("does not mean a migration is running", blocker["message"])
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        get_job.assert_not_called()
        self.assertIsNone(self.manager.get_job(payload["job_id"]))

    def test_completed_private_jobs_pass_without_getter_side_effects(self):
        for index, status in enumerate(("completed", "failed_rolled_back")):
            identifier = f"{index:032x}"
            self.manager._create_job(
                uuid.UUID(hex=identifier), {"job_id": identifier, "status": status}
            )
        before = {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.manager.jobs_dir.iterdir()
        }
        with patch.object(self.manager, "get_job") as get_job:
            self.assertIsNone(self.manager.setup_admission_blocker())
            self.assertFalse(self.manager.has_setup_conflicting_job())
        get_job.assert_not_called()
        self.assertEqual(
            before,
            {
                path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.manager.jobs_dir.iterdir()
            },
        )

    def test_unexpected_json_filename_blocks_with_safe_metadata_reason(self):
        self.manager._create_job(
            uuid.UUID(hex="a" * 32), {"job_id": "a" * 32, "status": "completed"}
        )
        path = self.manager.jobs_dir / "unexpected.json"
        path.write_text('{"status":"completed"}')
        path.chmod(0o600)
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(
            self.manager.setup_admission_blocker()["code"],
            "migration_metadata_unreadable",
        )
        self.assertTrue(self.manager.has_setup_conflicting_job())
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_nonobject_and_deep_json_block_with_safe_metadata_reason(self):
        identifier = "a" * 32
        self.manager._create_job(
            uuid.UUID(hex=identifier), {"job_id": identifier, "status": "completed"}
        )
        path = self.manager.jobs_dir / (identifier + ".json")
        for raw in ("[]", "[" * 2000 + "]" * 2000):
            with self.subTest(length=len(raw)):
                path.write_text(raw)
                before = path.read_bytes(), path.stat().st_mtime_ns
                self.assertEqual(
                    self.manager.setup_admission_blocker()["code"],
                    "migration_metadata_unreadable",
                )
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_startup_hardening_makes_legacy_terminal_history_admissible(self):
        from utils.migration_history_permissions import harden_legacy_migration_history

        identifier = "a" * 32
        self.manager._create_job(
            uuid.UUID(hex=identifier), {"job_id": identifier, "status": "completed"}
        )
        path = self.manager.jobs_dir / (identifier + ".json")
        path.chmod(0o644)
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(
            self.manager.setup_admission_blocker()["code"],
            "migration_metadata_unreadable",
        )
        self.assertEqual(
            harden_legacy_migration_history(
                self.manager.root, os.geteuid(), os.getegid()
            ),
            (True, None),
        )
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertIsNone(self.manager.setup_admission_blocker())
        self.assertFalse(self.manager.has_setup_conflicting_job())

    def test_active_and_recovery_reasons_are_distinct_and_readonly(self):
        identifier = "a" * 32
        self.manager._create_job(
            uuid.UUID(hex=identifier), {"job_id": identifier, "status": "queued"}
        )
        path = self.manager.jobs_dir / (identifier + ".json")
        for status, rollback, expected in (
            ("running", False, "migration_active"),
            ("rollback_failed", False, "migration_recovery_pending"),
            ("interrupted", True, "migration_recovery_pending"),
        ):
            with self.subTest(status=status):
                self.manager._save(
                    {
                        "job_id": identifier,
                        "status": status,
                        "worker_id": "previous-controller",
                        "rollback_available": rollback,
                    }
                )
                before = path.read_bytes(), path.stat().st_mtime_ns
                self.assertEqual(
                    self.manager.setup_admission_blocker()["code"], expected
                )
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_unknown_status_and_unsafe_evidence_fail_closed(self):
        identifier = "a" * 32
        self.manager._create_job(
            uuid.UUID(hex=identifier), {"job_id": identifier, "status": "unrecognized"}
        )
        path = self.manager.jobs_dir / (identifier + ".json")
        self.assertEqual(
            self.manager.setup_admission_blocker()["code"],
            "migration_metadata_unreadable",
        )
        path.unlink()
        target = Path(self.temp.name) / "foreign.json"
        target.write_text('{"status":"completed"}')
        target.chmod(0o600)
        path.symlink_to(target)
        self.assertEqual(
            self.manager.setup_admission_blocker()["code"],
            "migration_metadata_unreadable",
        )
        self.assertTrue(target.exists())

    def test_real_api_plan_and_worker_retain_the_same_admission_reason(self):
        # The full suite includes intentionally minimal global API module doubles.
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "from tests.test_setup_postgres_admission import _api_admission_proof; "
                "_api_admission_proof()",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def _api_admission_proof():
    import copy
    from contextlib import ExitStack
    from types import SimpleNamespace

    from api.routers.setup import _mutation_guard, _setup_preflight
    from tests.test_arrangement_plan_state import DEFAULTS
    from utils.arrangement_state import SetupConflict, SetupCoordinator

    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        migration = ArrPostgresMigrationManager(Path(directory) / "migration")
        identifier = "a" * 32
        migration._create_job(
            uuid.UUID(hex=identifier), {"job_id": identifier, "status": "completed"}
        )
        path = migration.jobs_dir / (identifier + ".json")
        stack.enter_context(
            patch("utils.arr_postgres_migration.POSTGRES_MIGRATION_MANAGER", migration)
        )
        for name in (
            "infinidysk_namespace_recovery_pending",
            "infinidysk_postgres_recovery_pending",
            "infinidysk_v2_recovery_pending",
        ):
            stack.enter_context(
                patch(
                    "utils.infinidysk_migration_admission." + name, return_value=False
                )
            )
        reserve = stack.enter_context(
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation"
            )
        )
        release = stack.enter_context(
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            )
        )
        runtime = SimpleNamespace(preflight=MagicMock(side_effect=lambda *args: []))
        coordinator = SetupCoordinator(
            Path(directory) / "setup",
            configuration=lambda: copy.deepcopy(DEFAULTS),
            defaults=lambda: DEFAULTS,
            start_services=MagicMock(),
            inspect_action=MagicMock(),
            preflight=lambda plan, payload: _setup_preflight(runtime, plan, payload),
            mutation_guard=_mutation_guard,
            logger=MagicMock(),
            autostart=False,
        )
        stack.callback(coordinator.shutdown)
        payload = {"core_services": [], "optional_services": ["audiobookshelf"]}
        path.chmod(0o644)
        before = path.read_bytes(), path.stat().st_mtime_ns
        blocked = coordinator.plan(payload)
        check = next(
            item for item in blocked["checks"] if item["key"] == "setup_admission"
        )
        assert check["ok"] is False and check["critical"] is True
        assert check["reason_code"] == "migration_metadata_unreadable"
        try:
            coordinator.start(blocked["plan_id"], "blocked-plan-request")
        except SetupConflict:
            pass
        else:
            raise AssertionError("Unsafe migration evidence admitted setup")
        assert not coordinator.workers
        coordinator.start_services.assert_not_called()
        reserve.assert_not_called()
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert path.stat().st_mode & 0o777 == 0o644

        # A safe plan can become blocked before its background worker acquires admission.
        path.chmod(0o600)
        ready = coordinator.plan(payload)
        assert (
            next(item for item in ready["checks"] if item["key"] == "setup_admission")[
                "ok"
            ]
            is True
        )
        run = coordinator.start(ready["plan_id"], "admission-race-request")
        path.chmod(0o644)
        coordinator.run_pending(run["run_id"])
        saved = coordinator.get_run(run["run_id"])
        assert saved["status"] == "waiting_input"
        assert saved["errors"] == [
            {
                "code": "setup_blocked",
                "reason_code": check["reason_code"],
                "message": check["detail"],
            }
        ]
        assert saved["actions"] == run["actions"]
        coordinator.start_services.assert_not_called()
        reserve.assert_not_called()
        release.assert_not_called()
