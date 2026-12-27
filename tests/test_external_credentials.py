import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from utils.external_credentials import (
    AccessDenied,
    CredentialError,
    CredentialStore,
    ExternalAccess,
    RevisionConflict,
)


class ExternalCredentialsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / "private"
        self.directory.mkdir(mode=0o700)
        self.store = CredentialStore(self.directory)
        self.manage = ExternalAccess(True, True, manage=True)
        self.inspect = ExternalAccess(True, True, inspect=True)
        self.sid = uuid4().hex
        self.rev = uuid4().hex
        self.next_rev = uuid4().hex
        self.key = "synthetic-" + uuid4().hex
        self.record = self.directory / self.sid / "credential.json"

    def enroll(self):
        self.store.create(self.manage, self.sid, self.rev, self.key)

    def test_authority_is_explicit_and_precedes_any_lookup(self):
        self.inspect.require_inspect()
        self.manage.require_manage()
        with self.assertRaises(AccessDenied):
            self.manage.require_inspect()
        denied = [
            ExternalAccess(),
            ExternalAccess(False, True, inspect=True, manage=True),
            ExternalAccess(True, False, inspect=True, manage=True),
            ExternalAccess(True, True),
            ExternalAccess(True, True, inspect="yes", manage=1),
        ]
        with patch("utils.external_credentials.os.open") as opened:
            for access in denied:
                with self.assertRaises(AccessDenied):
                    access.require_inspect()
            for access in [*denied, self.inspect]:
                args = access, self.sid, self.rev
                with self.assertRaises(AccessDenied):
                    self.store.create(*args, self.key)
                with self.assertRaises(AccessDenied):
                    self.store.rotate(*args, self.next_rev, self.key)
                with self.assertRaises(AccessDenied):
                    self.store.revoke(*args)
                with self.assertRaises(AccessDenied):
                    self.store.use(*args, self.fail)
                with self.assertRaises(AccessDenied):
                    self.store.is_current(*args)
            opened.assert_not_called()

    def test_revision_history_and_revocation_survive_restart(self):
        self.enroll()
        observed = []
        original = self.manage, self.sid, self.rev
        updated = self.manage, self.sid, self.next_rev
        replacement = "replacement-" + uuid4().hex
        self.assertIsNone(self.store.use(*original, observed.append))
        self.store.rotate(*original, self.next_rev, replacement)
        self.assertNotIn(self.key, self.record.read_text())
        store = CredentialStore(self.directory)
        self.assertFalse(store.is_current(*original))
        self.assertTrue(store.is_current(*updated))
        with self.assertRaises(RevisionConflict):
            store.use(*original, observed.append)
        with self.assertRaises(RevisionConflict):
            store.rotate(*original, uuid4().hex, self.key)
        with self.assertRaises(RevisionConflict):
            store.rotate(*updated, self.rev, self.key)
        with self.assertRaises(RevisionConflict):
            store.revoke(*original)
        store.use(*updated, observed.append)
        store.revoke(*updated)
        self.assertNotIn(replacement, self.record.read_text())
        self.assertFalse(self.store.is_current(*updated))
        with self.assertRaises(RevisionConflict):
            self.store.use(*updated, observed.append)
        with self.assertRaises(RevisionConflict):
            self.store.create(*original, self.key)
        self.assertEqual(observed, [self.key, replacement])

    def test_readers_fence_mutation_without_blocking_other_instances(self):
        self.enroll()
        entered = Event()
        release = Event()
        args = self.manage, self.sid, self.rev

        def consume(_):
            entered.set()
            self.assertTrue(release.wait(5))

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.store.use, *args, consume)
            try:
                self.assertTrue(entered.wait(5))
                other = CredentialStore(self.directory)
                with self.assertRaises(CredentialError):
                    other.rotate(*args, self.next_rev, self.key)
                with self.assertRaises(CredentialError):
                    other.revoke(*args)
                other.create(self.manage, uuid4().hex, uuid4().hex, self.key)
            finally:
                release.set()
            future.result(timeout=5)
        self.store.revoke(*args)

    def test_simultaneous_rotations_have_one_winner(self):
        self.enroll()
        ready = Barrier(2)
        args = self.manage, self.sid, self.rev

        def compete(revision):
            ready.wait(timeout=5)
            try:
                CredentialStore(self.directory).rotate(*args, revision, self.key)
            except CredentialError:
                return None
            return revision

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = list(
                filter(None, pool.map(compete, [self.next_rev, uuid4().hex]))
            )
        self.assertEqual(len(winners), 1)
        self.assertTrue(self.store.is_current(self.manage, self.sid, winners[0]))

    def test_missing_corrupt_copied_or_unsafe_state_never_reaches_consumer(self):
        self.enroll()
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.record.parent.stat().st_mode), 0o700)
        original = self.record.read_bytes()
        used = []

        def rejected():
            with self.assertRaises(CredentialError):
                self.store.use(self.manage, self.sid, self.rev, used.append)

        for path in (self.directory, self.record.parent, self.record):
            mode = path.stat().st_mode
            path.chmod(mode | 0o040)
            rejected()
            path.chmod(mode)
        alias = self.root / "alias"
        alias.hardlink_to(self.record)
        rejected()
        self.record.unlink()
        rejected()
        self.record.symlink_to(alias)
        rejected()
        self.record.unlink()
        os.mkfifo(self.record, 0o600)
        rejected()
        self.record.unlink()
        self.record.touch(mode=0o600)
        for raw in (
            b"",
            b"null",
            original[:-1],
            original.replace(self.sid.encode(), uuid4().hex.encode()),
            b"0" * 300000,
        ):
            self.record.write_bytes(raw)
            rejected()
        self.assertEqual(used, [])

    def test_paths_ids_and_key_validation(self):
        link = self.root / "alias"
        link.symlink_to(self.root)
        args = self.manage, self.sid, self.rev, self.key
        for directory in (Path("relative"), link / "private", self.root / "missing"):
            with self.assertRaises(CredentialError):
                CredentialStore(directory).create(*args)
        for invalid in ("", "../escape", self.sid.upper() + "F", "a" * 33):
            with self.assertRaises(CredentialError):
                self.store.create(self.manage, invalid, self.rev, self.key)
            with self.assertRaises(CredentialError):
                self.store.create(self.manage, self.sid, invalid, self.key)
        for invalid in ("", "bad\nheader", "x" * 8193):
            with self.assertRaises(CredentialError):
                self.store.create(self.manage, self.sid, self.rev, invalid)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_storage_failures_do_not_fabricate_success_or_leak_keys(self):
        args = self.manage, self.sid, self.rev
        with patch(
            "utils.external_credentials.os.replace", side_effect=OSError(self.key)
        ):
            with self.assertRaises(CredentialError) as error:
                self.enroll()
        self.assertNotIn(self.key, str(error.exception))
        self.assertEqual(list(self.record.parent.iterdir()), [])
        with self.assertRaises(CredentialError):
            self.store.use(*args, self.fail)
        with self.assertRaises(RevisionConflict):
            self.enroll()

    def test_failed_rotation_preserves_previous_valid_record(self):
        self.enroll()
        original = self.record.read_bytes()
        with patch("utils.external_credentials.os.fsync", side_effect=OSError()):
            with self.assertRaises(CredentialError):
                self.store.rotate(
                    self.manage, self.sid, self.rev, self.next_rev, self.key
                )
        self.assertEqual(self.record.read_bytes(), original)
        self.assertEqual(list(self.record.parent.iterdir()), [self.record])

    def test_consumer_results_and_diagnostics_do_not_escape(self):
        self.enroll()
        args = self.manage, self.sid, self.rev

        def fail(value):
            raise ValueError(value)

        with self.assertNoLogs():
            self.assertIsNone(self.store.use(*args, lambda value: value))
            with self.assertRaises(CredentialError) as error:
                self.store.use(*args, fail)
        self.assertNotIn(self.key, repr(error.exception))
        self.assertIsNone(error.exception.__context__)
        self.assertNotIn(self.key, repr(self.store))
