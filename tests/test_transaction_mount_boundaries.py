"""Recovery and best-effort cleanup must not traverse same-device bind mounts."""

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils import transactional_install as transactions


class TransactionMountBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(
            patch.object(
                transactions, "install_cache_root", return_value=self.root / "cache"
            )
        )
        self.target = self.root / "program"
        self.target.mkdir()
        (self.target / "version").write_text("old")

    def mounted(self, path):
        original = open

        def read(source, *args, **kwargs):
            if str(source) == "/proc/self/mountinfo":
                return io.StringIO(f"41 1 0:1 / {path} rw - ext4 /dev/example rw\n")
            return original(source, *args, **kwargs)

        return patch("builtins.open", side_effect=read)

    def test_prepare_refuses_before_copying_or_creating_a_candidate(self):
        transaction = transactions.DirectoryReleaseTransaction(
            str(self.target), "Example"
        )
        with (
            self.mounted(self.target / "data"),
            patch.object(transactions.shutil, "copytree") as copied,
            self.assertRaises(transactions.TransactionBoundaryError),
        ):
            transaction.prepare()
        copied.assert_not_called()
        self.assertFalse(transaction.candidate.exists())
        self.assertEqual("old", (self.target / "version").read_text())

    def activated(self):
        transaction = transactions.DirectoryReleaseTransaction(
            str(self.target), "Example"
        )
        candidate = Path(transaction.prepare())
        (candidate / "version").write_text("new")
        transaction.activate()
        data = transaction.previous / "mounted-data"
        data.mkdir()
        (data / "retained").write_text("private application state")
        return transaction, data

    def test_commit_preserves_previous_tree_and_journal_with_new_mount(self):
        transaction, data = self.activated()
        with (
            self.mounted(data),
            self.assertRaises(transactions.TransactionBoundaryError),
        ):
            transaction.commit()
        self.assertTrue(transaction.journal.exists())
        self.assertEqual("private application state", (data / "retained").read_text())
        self.assertEqual("new", (self.target / "version").read_text())

    def test_stale_recovery_refuses_before_renaming_or_removing_any_tree(self):
        transaction, data = self.activated()
        with (
            self.mounted(data),
            self.assertRaises(transactions.TransactionBoundaryError),
        ):
            transactions.DirectoryReleaseTransaction.recover_incomplete(
                str(self.target)
            )
        self.assertTrue(transaction.journal.exists())
        self.assertEqual("old", (transaction.previous / "version").read_text())
        self.assertEqual("new", (self.target / "version").read_text())
        self.assertTrue((data / "retained").exists())

    def test_best_effort_removal_never_ignores_mount_admission(self):
        with (
            self.mounted(self.target / "data"),
            self.assertRaises(transactions.TransactionBoundaryError),
        ):
            transactions._guarded_rmtree(self.target, ignore_errors=True)
        self.assertTrue(self.target.exists())

    def test_cache_journal_cannot_redirect_cleanup_to_other_user_directories(self):
        transaction, data = self.activated()
        outside = self.root / "unrelated-user-data"
        outside.mkdir()
        (outside / "preserve").write_text("retained")
        value = json.loads(transaction.journal.read_text())
        value["previous"] = str(outside)
        transaction.journal.write_text(json.dumps(value))
        with self.assertRaises(transactions.TransactionBoundaryError):
            transactions.DirectoryReleaseTransaction.recover_incomplete(
                str(self.target)
            )
        self.assertEqual("retained", (outside / "preserve").read_text())
        self.assertTrue(transaction.journal.exists())
        self.assertEqual("new", (self.target / "version").read_text())
