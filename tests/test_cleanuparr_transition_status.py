"""Receipt-only I/O stays coherent without relaxing private-file validation."""

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from utils import cleanuparr_transition as transition
from utils import cleanuparr_transition_io as receipt_io
from utils import cleanuparr_transition_jobs as jobs
from utils.integration_ownership import read_ownership, write_ownership


class Worker:
    def is_alive(self):
        return True


class StatusPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(patch.stopall)
        self.directory = str(Path(self.temporary.name) / "transitions")
        self.identifier = "a" * 32
        self.path = transition._path(
            self.identifier, directory=self.directory, create=True
        )
        self.record = {
            "protocol_version": 1,
            "prepared_id": self.identifier,
            "status": "preparing",
            "phase": "queued",
            "background_job": True,
            "source_instance": "Source",
            "target_instance": "Target",
            "source_preserved": True,
        }
        self.terminal = {**self.record, "status": "prepared", "phase": "prepared"}
        receipt_io.write_receipt(self.path, self.record)
        self.worker = Worker()
        patch.object(jobs, "_WORKERS", {self.identifier: self.worker}).start()

    def run_threads(self, *functions):
        errors = []

        def run(function):
            try:
                function()
            except BaseException as error:
                errors.append(error)

        workers = [
            threading.Thread(target=run, args=(function,), daemon=True)
            for function in functions
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=5)
        self.assertFalse(
            any(worker.is_alive() for worker in workers),
            "Receipt I/O coordination did not finish.",
        )
        self.assertEqual(errors, [])

    def reader_writer_window(self, window):
        entered, attempted, finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        original_open, original_fstat = os.open, os.fstat
        before = self.path.stat()
        observed = False
        statuses = []

        def barrier():
            entered.set()
            self.assertTrue(attempted.wait(timeout=3))
            self.assertFalse(finished.is_set())

        def open_file(path, *args, **kwargs):
            descriptor = original_open(path, *args, **kwargs)
            if window == "before_fstat" and os.fspath(path) == str(self.path):
                barrier()
            return descriptor

        def fstat(descriptor):
            nonlocal observed
            result = original_fstat(descriptor)
            if (
                window == "during_read"
                and not observed
                and (result.st_dev, result.st_ino) == (before.st_dev, before.st_ino)
            ):
                observed = True
                barrier()
            return result

        def read():
            statuses.append(
                transition.transition_status(self.identifier, directory=self.directory)
            )

        def write():
            self.assertTrue(entered.wait(timeout=3))
            attempted.set()
            # Match enqueue's real jobs -> I/O acquisition order.
            with jobs._LOCK:
                receipt_io.write_receipt(self.path, self.terminal)
            finished.set()

        snapshot = jobs.status_snapshot

        def coordinated_snapshot(*args, **kwargs):
            self.assertFalse(receipt_io._RECEIPT_IO_LOCK._is_owned())
            return snapshot(*args, **kwargs)

        with (
            patch("utils.private_files.os.open", side_effect=open_file),
            patch("utils.private_files.os.fstat", side_effect=fstat),
            patch.object(jobs, "status_snapshot", side_effect=coordinated_snapshot),
        ):
            self.run_threads(read, write)
        self.assertTrue(finished.is_set())
        self.assertIn(statuses[0]["status"], {"preparing", "prepared"})
        self.assertEqual(receipt_io.read_receipt(self.path)["status"], "prepared")

    def test_writer_cannot_unlink_open_descriptor_before_first_fstat(self):
        self.reader_writer_window("before_fstat")

    def test_writer_cannot_replace_receipt_during_guarded_read(self):
        self.reader_writer_window("during_read")

    def test_reader_waits_for_post_replace_chmod_and_final_worker_exit(self):
        replaced, attempted, finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        original = os.replace
        statuses = []

        def replace(source, target):
            result = original(source, target)
            if os.fspath(target) == str(self.path):
                replaced.set()
                self.assertTrue(attempted.wait(timeout=3))
                self.assertFalse(finished.is_set())
            return result

        def write():
            receipt_io.write_receipt(self.path, self.terminal)
            with jobs._LOCK:
                jobs._WORKERS.pop(self.identifier, None)

        def read():
            self.assertTrue(replaced.wait(timeout=3))
            attempted.set()
            statuses.append(
                transition.transition_status(self.identifier, directory=self.directory)
            )
            finished.set()

        with patch("utils.private_files.os.replace", side_effect=replace):
            self.run_threads(write, read)
        self.assertEqual(statuses[0]["status"], "prepared")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_old_pending_snapshot_reloads_terminal_before_false_interruption(self):
        receipt_io.write_receipt(self.path, self.terminal)
        with patch.object(jobs, "_WORKERS", {}):
            snapshot = jobs.status_snapshot(self.record, directory=self.directory)
        self.assertEqual(snapshot["status"], "prepared")

    def test_unfinished_receipt_after_restart_is_still_interrupted_without_writes(self):
        before = self.path.read_bytes()
        with patch.object(jobs, "_WORKERS", {}):
            snapshot = jobs.status_snapshot(self.record, directory=self.directory)
        self.assertEqual(snapshot["status"], "interrupted")
        self.assertEqual(before, self.path.read_bytes())

    def test_private_reader_still_rejects_noncooperating_atomic_replacement(self):
        before = self.path.stat()
        original, changed = os.fstat, False

        def fstat(descriptor):
            nonlocal changed
            result = original(descriptor)
            if not changed and (result.st_dev, result.st_ino) == (
                before.st_dev,
                before.st_ino,
            ):
                changed = True
                write_ownership(self.path, self.terminal)
            return result

        with patch("utils.private_files.os.fstat", side_effect=fstat):
            with self.assertRaisesRegex(PermissionError, "changed while it was read"):
                read_ownership(self.path)

    def test_unsafe_modes_symlinks_and_changed_identities_still_fail_closed(self):
        self.path.chmod(0o644)
        with self.assertRaises(PermissionError):
            transition.transition_status(self.identifier, directory=self.directory)
        self.path.unlink()
        target = self.path.with_suffix(".retained")
        write_ownership(target, self.record)
        self.path.symlink_to(target)
        with self.assertRaises(ValueError):
            transition.transition_status(self.identifier, directory=self.directory)
        self.path.unlink()
        receipt_io.write_receipt(
            self.path, {**self.terminal, "target_instance": "Different"}
        )
        with patch.object(jobs, "_WORKERS", {}):
            with self.assertRaises(transition.TransitionConflict):
                jobs.status_snapshot(self.record, directory=self.directory)


if __name__ == "__main__":
    unittest.main()
