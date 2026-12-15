"""Background preparation stays durable, nonblocking, private and opt-in."""

from contextlib import contextmanager
import copy
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import cleanuparr_transition_jobs as jobs
from utils.integration_ownership import read_ownership, write_ownership


class PreparationConflict(ValueError):
    pass


class PreparationJobsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = str(Path(self.temporary.name) / "transitions")
        self.manager = SimpleNamespace(config={"source_running": True})
        self.handler = SimpleNamespace(stop_process=Mock())
        self.updater = object()
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.release.set()
        self.plan = {
            "protocol_version": 1,
            "status": "preview",
            "source_instance": "Library",
            "target_instance": "Library",
            "source_fingerprint": "a" * 64,
            "target_fingerprint": "b" * 64,
            "target_creation": {"would_create": True, "fingerprint": "b" * 64},
            "source_preserved": True,
        }
        self.module = SimpleNamespace(
            TransitionConflict=PreparationConflict,
            _DIRECTORY=self.directory,
            _path=self.path,
            _public=self.public,
            preview_transition=Mock(side_effect=self.preview),
            target_proposal=Mock(return_value=("Library", {}, {}, None)),
            prepare_transition=Mock(side_effect=self.prepare),
        )
        self.module_patch = patch.object(jobs, "_transition", return_value=self.module)
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)
        self.addCleanup(self.finish_workers)

    def finish_workers(self):
        self.release.set()
        with jobs._LOCK:
            workers = list(jobs._WORKERS.values())
        for worker in workers:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive(), "The test preparation worker leaked")

    def path(self, identifier, *, directory=None, create=False):
        root = Path(directory or self.directory)
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return root / (identifier + ".json")

    def preview(self, config, source, target, **options):
        plan = copy.deepcopy(self.plan)
        plan.update(source_instance=source, target_instance=target or source)
        return plan

    @staticmethod
    def public(record):
        fields = {
            "protocol_version",
            "status",
            "prepared_id",
            "source_instance",
            "target_instance",
            "source_fingerprint",
            "target_fingerprint",
            "target_creation",
            "source_preserved",
            "updated_at",
        }
        return {
            key: copy.deepcopy(value) for key, value in record.items() if key in fields
        }

    def prepare(self, manager, handler, source, target, fingerprint, **options):
        path = self.path(options["prepared_id"], directory=options["directory"])
        record = read_ownership(path)
        self.assertEqual(record["prepared_id"], options["prepared_id"])
        self.assertTrue(record["background_job"])
        self.assertEqual(record["status"], "preparing")
        self.started.set()
        if not self.release.wait(timeout=3):
            raise RuntimeError("The test worker was not released")
        record.update(status="prepared", phase="prepared")
        write_ownership(path, record)
        self.finished.set()
        return self.public(record)

    def begin(self, **overrides):
        options = {
            "source_instance": "Library",
            "target_instance": "Library",
            "source_fingerprint": "a" * 64,
            "target_fingerprint": "b" * 64,
            "target_mode": "create",
            "directory": self.directory,
        }
        options.update(overrides)
        return jobs.begin_preparation(
            self.manager, self.handler, self.updater, **options
        )

    def wait_for_worker(self, identifier):
        with jobs._LOCK:
            worker = jobs._WORKERS.get(identifier)
        if worker is not None:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
        return read_ownership(self.path(identifier))

    def test_returns_queued_id_while_installer_is_blocked_and_receipt_is_private(self):
        self.release.clear()
        response = self.begin()
        self.assertEqual(response["status"], "preparing")
        self.assertEqual(response["phase"], "queued")
        self.assertTrue(self.started.wait(timeout=1))
        self.assertFalse(self.finished.is_set())
        path = self.path(response["prepared_id"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertTrue(read_ownership(path)["background_job"])
        self.handler.stop_process.assert_not_called()
        self.assertTrue(self.manager.config["source_running"])

    def test_duplicate_joins_without_previewing_target_changed_by_installation(self):
        self.release.clear()
        first = self.begin()
        self.assertTrue(self.started.wait(timeout=1))
        self.manager.config["target_created"] = True
        self.module.preview_transition.side_effect = RuntimeError("must not repreview")
        second = self.begin()
        self.assertEqual(second["prepared_id"], first["prepared_id"])
        self.assertEqual(self.module.preview_transition.call_count, 1)
        self.assertEqual(self.module.prepare_transition.call_count, 1)

    def test_active_target_fingerprint_or_mode_change_does_not_join(self):
        self.release.clear()
        self.begin()
        self.assertTrue(self.started.wait(timeout=1))
        for choices in ({"target_fingerprint": "c" * 64}, {"target_mode": "existing"}):
            with self.subTest(choices=choices):
                with self.assertRaisesRegex(PreparationConflict, "already running"):
                    self.begin(**choices)
        self.assertEqual(self.module.prepare_transition.call_count, 1)

    def test_retry_accepts_original_fingerprint_only_after_owned_target_revalidation(
        self,
    ):
        self.plan["target_fingerprint"] = "c" * 64
        self.module.target_proposal.return_value = (
            "Library",
            {"owned": True},
            {},
            {"proposal_identity": "b" * 64, "target_mode": "create"},
        )
        self.release.clear()
        response = self.begin()
        self.assertEqual(response["status"], "preparing")
        self.module.target_proposal.assert_called_once_with(
            self.manager.config,
            "Library",
            "Library",
            self.directory,
            manager=self.manager,
            target_mode="create",
        )

    def test_original_retry_fingerprint_cannot_authorize_a_changed_target_mode(self):
        self.plan["target_fingerprint"] = "c" * 64
        self.module.target_proposal.return_value = (
            "Library",
            {"owned": True},
            {},
            {"proposal_identity": "b" * 64, "target_mode": "existing"},
        )
        with self.assertRaisesRegex(PreparationConflict, "target proposal changed"):
            self.begin()
        self.assertFalse(Path(self.directory).exists())
        self.module.prepare_transition.assert_not_called()

    def test_changed_owned_target_is_rejected_before_receipt_or_worker_creation(self):
        self.plan["target_fingerprint"] = "c" * 64
        self.module.target_proposal.side_effect = PreparationConflict(
            "owned target changed"
        )
        with self.assertRaisesRegex(PreparationConflict, "owned target changed"):
            self.begin()
        self.assertFalse(Path(self.directory).exists())
        self.module.prepare_transition.assert_not_called()

    def test_active_changed_source_is_rejected_without_second_job(self):
        self.release.clear()
        self.begin()
        self.assertTrue(self.started.wait(timeout=1))
        with self.assertRaisesRegex(PreparationConflict, "already running"):
            self.begin(source_fingerprint="c" * 64)
        self.assertEqual(self.module.prepare_transition.call_count, 1)

    def test_active_source_cannot_prepare_another_target_before_allocation(self):
        self.release.clear()
        self.begin()
        self.assertTrue(self.started.wait(timeout=1))
        with patch.object(jobs.uuid, "uuid4", side_effect=AssertionError("allocated")):
            with self.assertRaisesRegex(
                PreparationConflict, "owns this source or target"
            ):
                self.begin(target_instance="Other Target")
        self.assertEqual(self.module.preview_transition.call_count, 1)
        self.assertEqual(len(list(Path(self.directory).glob("*.json"))), 1)

    def test_active_target_cannot_be_reused_by_another_source_before_allocation(self):
        self.release.clear()
        self.begin()
        self.assertTrue(self.started.wait(timeout=1))
        with patch.object(jobs.uuid, "uuid4", side_effect=AssertionError("allocated")):
            with self.assertRaisesRegex(
                PreparationConflict, "owns this source or target"
            ):
                self.begin(source_instance="Other Source")
        self.assertEqual(self.module.preview_transition.call_count, 1)
        self.assertEqual(len(list(Path(self.directory).glob("*.json"))), 1)

    def test_same_source_and_target_in_different_directories_do_not_conflict(self):
        self.release.clear()
        first = self.begin()
        second = self.begin(directory=str(Path(self.temporary.name) / "other"))
        self.assertNotEqual(first["prepared_id"], second["prepared_id"])
        with jobs._LOCK:
            self.assertEqual(len(jobs._JOBS), 2)

    def test_capacity_is_global_and_checked_before_receipt_or_thread_allocation(self):
        self.release.clear()
        first = self.begin()
        for index in range(1, jobs.MAX_ACTIVE):
            self.begin(
                source_instance=f"Source {index}",
                target_instance=f"Target {index}",
                directory=str(Path(self.temporary.name) / f"directory-{index}"),
            )
        with jobs._LOCK:
            self.assertEqual(len(jobs._JOBS), jobs.MAX_ACTIVE)
        blocked = Path(self.temporary.name) / "blocked"
        with patch.object(jobs.uuid, "uuid4", side_effect=AssertionError("allocated")):
            with self.assertRaisesRegex(PreparationConflict, "capacity is full"):
                self.begin(
                    source_instance="Another Source",
                    target_instance="Another Target",
                    directory=str(blocked),
                )
        self.assertFalse(blocked.exists())
        self.assertEqual(self.module.preview_transition.call_count, jobs.MAX_ACTIVE)
        self.assertEqual(self.begin()["prepared_id"], first["prepared_id"])

    def test_stale_source_or_target_and_missing_target_acceptance_start_nothing(self):
        variants = [
            {"source_fingerprint": "c" * 64},
            {"target_fingerprint": "c" * 64},
            {"target_fingerprint": None},
        ]
        for options in variants:
            with self.subTest(options=options):
                with self.assertRaises(PreparationConflict):
                    self.begin(**options)
                self.assertFalse(Path(self.directory).exists())
        self.module.prepare_transition.assert_not_called()

    def test_worker_enters_guard_for_the_entire_native_preparation(self):
        entered, exited = threading.Event(), threading.Event()

        @contextmanager
        def guard():
            entered.set()
            try:
                yield
            finally:
                exited.set()

        self.release.clear()
        response = self.begin(guard_factory=guard)
        self.assertTrue(self.started.wait(timeout=1))
        self.assertTrue(entered.is_set())
        self.assertFalse(exited.is_set())
        self.release.set()
        record = self.wait_for_worker(response["prepared_id"])
        self.assertTrue(exited.is_set())
        self.assertEqual(record["status"], "prepared")
        self.assertIs(
            self.module.prepare_transition.call_args.kwargs["updater"], self.updater
        )
        self.handler.stop_process.assert_not_called()

    def test_failure_is_retained_and_sanitized_even_after_native_failure_write(self):
        def fail(*args, **options):
            path = self.path(options["prepared_id"])
            record = read_ownership(path)
            record.update(status="prepare_failed", native_secret="fixture-secret")
            write_ownership(path, record)
            raise RuntimeError("credential fixture-secret in installer output")

        self.module.prepare_transition.side_effect = fail
        response = self.begin()
        record = self.wait_for_worker(response["prepared_id"])
        self.assertEqual(record["status"], "prepare_failed")
        self.assertEqual(record["phase"], "prepare_failed")
        self.assertTrue(record["retryable"])
        self.assertFalse(record["can_retry"])
        self.assertNotIn("fixture-secret", record["error"])
        self.assertNotIn("native_secret", jobs._public(record))
        self.assertTrue(record["source_preserved"])
        self.handler.stop_process.assert_not_called()

    def test_restart_status_is_interrupted_without_writes_or_automatic_resume(self):
        record = {
            **self.plan,
            "prepared_id": "1" * 32,
            "status": "preparing",
            "phase": "queued",
            "background_job": True,
            "updated_at": 10,
        }
        path = self.path(record["prepared_id"], create=True)
        write_ownership(path, record)
        before = path.read_bytes(), path.stat().st_mtime_ns
        snapshot = jobs.status_snapshot(record)
        self.assertEqual(snapshot["status"], "interrupted")
        self.assertTrue(snapshot["retryable"])
        self.assertFalse(snapshot["can_retry"])
        self.assertEqual(record["status"], "preparing")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.module.prepare_transition.assert_not_called()

    def test_live_pending_status_is_not_interrupted_and_terminal_status_is_preserved(
        self,
    ):
        self.release.clear()
        response = self.begin()
        self.assertTrue(self.started.wait(timeout=1))
        pending = read_ownership(self.path(response["prepared_id"]))
        self.assertEqual(jobs.status_snapshot(pending)["status"], "preparing")
        self.release.set()
        completed = self.wait_for_worker(response["prepared_id"])
        self.assertEqual(jobs.status_snapshot(completed)["status"], "prepared")

    def test_explicit_retry_after_interruption_links_previous_receipt(self):
        previous = {
            **self.plan,
            "prepared_id": "1" * 32,
            "status": "preparing",
            "background_job": True,
            "updated_at": 10,
        }
        write_ownership(self.path(previous["prepared_id"], create=True), previous)
        self.release.clear()
        response = self.begin()
        self.assertEqual(response["retry_of"], previous["prepared_id"])
        self.assertNotEqual(response["prepared_id"], previous["prepared_id"])
        self.assertEqual(read_ownership(self.path(previous["prepared_id"])), previous)

    def test_explicit_retry_after_failure_retains_failed_evidence(self):
        self.module.prepare_transition.side_effect = RuntimeError("fixture failure")
        first = self.begin()
        failed = self.wait_for_worker(first["prepared_id"])
        self.assertEqual(failed["status"], "prepare_failed")
        self.module.prepare_transition.side_effect = self.prepare
        self.release.clear()
        second = self.begin()
        self.assertEqual(second["retry_of"], first["prepared_id"])
        self.assertEqual(read_ownership(self.path(first["prepared_id"])), failed)

    def test_thread_start_failure_is_durable_and_not_left_as_active_job(self):
        with patch.object(
            jobs.threading.Thread, "start", side_effect=RuntimeError("secret")
        ):
            response = self.begin()
        self.assertEqual(response["status"], "prepare_failed")
        self.assertNotIn("secret", response["error"])
        self.assertNotIn(response["prepared_id"], jobs._WORKERS)
        self.module.prepare_transition.assert_not_called()

    def test_receipt_write_failure_never_starts_a_worker(self):
        with patch.object(
            jobs, "write_ownership", side_effect=OSError("write refused")
        ):
            with self.assertRaises(OSError):
                self.begin()
        self.module.prepare_transition.assert_not_called()

    def test_guard_rejection_does_not_run_native_preparation(self):
        def guard():
            raise RuntimeError("private maintenance reason")

        phases = []

        def persist(path, record):
            phases.append(record.get("phase"))
            write_ownership(path, record)

        with patch.object(jobs, "write_ownership", side_effect=persist):
            response = self.begin(guard_factory=guard)
            record = self.wait_for_worker(response["prepared_id"])
        self.assertEqual(record["status"], "prepare_failed")
        self.assertNotIn("private maintenance", record["error"])
        self.assertEqual(phases, ["queued", "prepare_failed"])
        self.module.prepare_transition.assert_not_called()


if __name__ == "__main__":
    unittest.main()
