import fcntl
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from utils.external_credentials import (
    AccessDenied,
    CredentialStore,
    ExternalAccess,
    RevisionConflict,
    SurvivorConflict,
)
from utils.external_disconnect import (
    Disconnect,
    DisconnectConflict,
    DisconnectNotFound,
    DisconnectStale,
    DisconnectSurvivorConflict,
    DisconnectUncertain,
    DisconnectUnavailable,
)
from utils.external_registry import ExternalRegistry


class DisconnectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.metadata = base / "metadata"
        self.keys = base / "keys"
        self.metadata.mkdir(mode=0o700)
        self.keys.mkdir(mode=0o700)
        self.registry = ExternalRegistry(self.metadata)
        self.credentials = CredentialStore(self.keys)
        self.access = ExternalAccess(True, True, manage=True)
        self.key = "synthetic-" + uuid4().hex
        self.row = self.enroll("movies")
        self.args = self.access, self.row.id, self.row.revision
        self.record = self.keys / self.row.id / "credential.json"
        self.guard = Mock(side_effect=lambda *_: nullcontext(True))
        self.service = self.restart()

    def enroll(self, path):
        return self.registry.register(
            "radarr",
            "Library",
            "https://media.example.org/" + path,
            on_register=lambda row: self.credentials.create(
                self.access, row.id, row.revision, self.key
            ),
        )

    def restart(self):
        return Disconnect(
            ExternalRegistry(self.metadata),
            CredentialStore(self.keys),
            guard=self.guard,
        )

    def test_denials_and_missing_preconditions_precede_lookup(self):
        with patch("utils.external_registry.os.open") as opened:
            for access in (
                ExternalAccess(),
                ExternalAccess(False, True, manage=True),
                ExternalAccess(True, False, manage=True),
                ExternalAccess(True, True, inspect=True),
            ):
                with self.assertRaises(AccessDenied):
                    self.service.confirm(access, *self.args[1:], confirmed=True)
                with self.assertRaises(AccessDenied):
                    self.credentials.ensure_revoked(access, *self.args[1:])
            for confirm in (None, 1, "true", False):
                with self.assertRaises(DisconnectConflict):
                    self.service.confirm(*self.args, confirmed=confirm)
            for field in (None, "", "../wrong"):
                with self.assertRaises(DisconnectConflict):
                    self.service.confirm(
                        self.access, self.row.id, field, confirmed=True
                    )
                with self.assertRaises(DisconnectConflict):
                    self.service.confirm(
                        self.access, field, self.row.revision, confirmed=True
                    )
            opened.assert_not_called()
        self.guard.assert_not_called()

    def test_disconnect_only_forgets_selected_local_connection(self):
        other = self.enroll("another")
        original = (self.keys / other.id / "credential.json").read_bytes()
        archive = self.metadata.parent / "archive"
        archive.write_bytes(self.record.read_bytes())
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError),
            patch("socket.create_connection", side_effect=AssertionError),
        ):
            self.assertIsNone(self.service.confirm(*self.args, confirmed=True))
        self.guard.assert_called_once_with(*self.args[1:])
        self.assertNotIn(self.key, self.record.read_text())
        self.assertIn(self.key, archive.read_text())
        self.assertEqual(ExternalRegistry(self.metadata).list(), (other,))
        self.assertEqual(
            (self.keys / other.id / "credential.json").read_bytes(), original
        )
        with self.assertRaises(RevisionConflict):
            CredentialStore(self.keys).use(*self.args, self.fail)
        with self.assertRaises(RevisionConflict):
            self.credentials.create(*self.args, self.key)
        replacement = self.enroll("movies")
        with self.assertRaises(DisconnectNotFound):
            self.restart().confirm(*self.args, confirmed=True)
        self.assertTrue(
            self.credentials.is_current(
                self.access, replacement.id, replacement.revision
            )
        )
        self.assertEqual(self.registry.list(), (other, replacement))
        self.guard.assert_called_once()

    def test_disconnect_cannot_make_another_rows_embedded_key_exportable(self):
        from utils.external_transfer import (
            TransferError,
            export_definitions,
            restore_definitions,
        )

        other = self.registry.register(
            "sonarr",
            "Series",
            "https://tv.example.org/" + self.key.upper().replace("-", "%2D"),
        )
        self.credentials.create(self.access, other.id, other.revision, "unrelated-key")
        phrase = "synthetic fixture phrase"

        def export():
            return export_definitions(
                self.access, self.registry, phrase, credentials=self.credentials
            )

        with self.assertRaises(TransferError):
            export()
        with self.assertRaises(DisconnectConflict) as denied:
            self.restart().confirm(*self.args, confirmed=True)
        self.assertNotIn(self.key, str(denied.exception))
        self.assertTrue(self.credentials.is_current(*self.args))
        with self.assertRaises(TransferError):
            export()

        # Remove the offending definition first, then retire the original
        # credential. A clean third connection must still be exportable.
        clean = self.enroll("clean")
        self.restart().confirm(self.access, other.id, other.revision, confirmed=True)
        self.restart().confirm(*self.args, confirmed=True)
        restored = restore_definitions(self.access, export(), phrase)
        self.assertEqual([item["url"] for item in restored], [clean.url])

    def test_dependency_fence_denies_uncertainty_and_sanitizes_failures(self):
        for value in (None, False, 1, "yes"):
            self.guard.side_effect = lambda *_, result=value: nullcontext(result)
            with self.assertRaises(DisconnectConflict):
                self.service.confirm(*self.args, confirmed=True)
        self.guard.side_effect = RuntimeError(self.key)
        with self.assertRaises(DisconnectUnavailable) as error:
            self.service.confirm(*self.args, confirmed=True)
        self.assertIsNone(error.exception.__context__)
        self.assertNotIn(self.key, repr(error.exception))
        self.guard.side_effect = lambda *_: suppress(Exception)
        with self.assertRaises(DisconnectUnavailable):
            self.service.confirm(*self.args, confirmed=True)
        self.assertEqual(self.registry.list(), (self.row,))
        self.assertTrue(self.credentials.is_current(*self.args))

    def test_revision_checked_before_and_after_entering_fence(self):
        with self.assertRaises(DisconnectStale):
            self.service.confirm(self.access, self.row.id, uuid4().hex, confirmed=True)
        self.guard.assert_not_called()

        @contextmanager
        def rotate(service_id, revision):
            def stage(row):
                self.credentials.rotate(
                    self.access, service_id, revision, row.revision, self.key
                )

            self.registry.rename(service_id, revision, "Changed", on_change=stage)
            yield True

        self.guard.side_effect = rotate
        with self.assertRaises(DisconnectStale):
            self.service.confirm(*self.args, confirmed=True)
        (replacement,) = self.registry.list()
        self.assertTrue(
            self.credentials.is_current(
                self.access, replacement.id, replacement.revision
            )
        )

    def test_mismatched_tombstone_or_unreadable_custody_cannot_authorize_removal(self):
        newer = uuid4().hex
        self.credentials.rotate(*self.args, newer, self.key)
        self.credentials.revoke(self.access, self.row.id, newer)
        with self.assertRaises(DisconnectStale):
            self.service.confirm(*self.args, confirmed=True)
        self.record.write_bytes(b"{}")
        with self.assertRaises(DisconnectUnavailable):
            self.service.confirm(*self.args, confirmed=True)
        self.record.unlink()
        with self.assertRaises(DisconnectUnavailable):
            self.service.confirm(*self.args, confirmed=True)
        self.assertEqual(self.registry.list(), (self.row,))

    def test_active_credential_lease_prevents_false_success(self):
        entered = Event()
        release = Event()

        def use(_):
            entered.set()
            self.assertTrue(release.wait(5))

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.credentials.use, *self.args, use)
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(DisconnectUnavailable):
                    self.service.confirm(*self.args, confirmed=True)
                self.assertEqual(self.registry.list(), (self.row,))
            finally:
                release.set()
            worker.result(timeout=5)
        self.restart().confirm(*self.args, confirmed=True)
        with self.assertRaises(RevisionConflict):
            self.credentials.use(*self.args, self.fail)

    def test_key_retired_before_publication_and_guard_held_through_commit(self):
        actions = []
        entered = Event()
        release = Event()

        @contextmanager
        def guard(*_):
            actions.append("pause")
            yield True
            actions.append("resume")

        self.guard.side_effect = guard
        replace = os.replace

        def publish(source, target, **kwargs):
            if target == "external-instances.json":
                actions.append("publish")
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
            replace(source, target, **kwargs)

        with (
            patch("os.replace", side_effect=publish),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            worker = pool.submit(self.service.confirm, *self.args, confirmed=True)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(actions, ["pause", "publish"])
                with self.assertRaises(RevisionConflict):
                    self.credentials.use(*self.args, self.fail)
            finally:
                release.set()
            self.assertIsNone(worker.result(timeout=5))
        self.assertEqual(actions, ["pause", "publish", "resume"])

    def test_failure_before_credential_replace_preserves_both_records(self):
        with (
            patch("os.replace", side_effect=OSError(self.key)),
            self.assertRaises(DisconnectUnavailable) as failure,
        ):
            self.service.confirm(*self.args, confirmed=True)
        self.assertNotIsInstance(failure.exception, DisconnectUncertain)
        self.assertIsNone(failure.exception.__context__)
        self.assertTrue(CredentialStore(self.keys).is_current(*self.args))
        self.assertEqual(ExternalRegistry(self.metadata).list(), (self.row,))

    def assert_unverified_survivors(self, *, legacy):
        before = self.record.read_bytes()
        with self.assertRaises(SurvivorConflict) as custody:
            self.credentials.ensure_revoked(*self.args, survivors={"f" * 64})
        self.assertIs(type(custody.exception), SurvivorConflict)
        self.assertIs(custody.exception.legacy, legacy)
        with self.assertRaises(DisconnectSurvivorConflict) as denied:
            self.restart().confirm(*self.args, confirmed=True)
        self.assertIs(type(denied.exception), DisconnectSurvivorConflict)
        self.assertIs(denied.exception.legacy, legacy)
        self.assertIsNone(denied.exception.__context__)
        self.assertEqual(self.record.read_bytes(), before)

    def test_stale_revision_precedes_missing_survivor_evidence(self):
        newer = uuid4().hex
        self.credentials.rotate(*self.args, newer, self.key)
        self.credentials.revoke(self.access, self.row.id, newer)
        self.enroll("other")
        with self.assertRaises(DisconnectStale) as failure:
            self.restart().confirm(*self.args, confirmed=True)
        self.assertIs(type(failure.exception), DisconnectStale)

    def test_legacy_tombstone_is_not_evidence_for_unchecked_survivors(self):
        self.credentials.ensure_revoked(*self.args)
        other = self.enroll("other")
        self.assert_unverified_survivors(legacy=True)
        self.assertEqual(len(self.registry.list()), 2)
        self.restart().confirm(self.access, other.id, other.revision, confirmed=True)
        self.restart().confirm(*self.args, confirmed=True)
        self.assertEqual(self.registry.list(), ())

    def test_multiple_legacy_tombstones_can_each_finish_after_restart(self):
        from utils.external_transfer import TransferError, export_definitions

        rows = (self.row, self.enroll("second"), self.enroll("third"))
        for row in rows:
            # Older retirement could stop after key removal, before metadata.
            self.credentials.revoke(self.access, row.id, row.revision)
        with patch("utils.external_credentials._write", side_effect=AssertionError):
            for row in rows:
                with self.assertRaises(TransferError):
                    export_definitions(
                        self.access,
                        self.registry,
                        "example transfer phrase",
                        credentials=self.credentials,
                    )
                self.restart().confirm(
                    self.access, row.id, row.revision, confirmed=True
                )
        self.assertEqual(self.registry.list(), ())

    def test_retry_counts_every_unproven_peer_as_a_survivor(self):
        self.credentials.revoke(*self.args)
        pending = self.enroll("pending")
        self.credentials.revoke(self.access, pending.id, pending.revision)
        other = self.enroll("active")
        # One exact tombstone does not exempt a different, active peer.
        self.assert_unverified_survivors(legacy=True)
        newer = uuid4().hex
        self.credentials.rotate(self.access, other.id, other.revision, newer, self.key)
        self.credentials.revoke(self.access, other.id, newer)
        self.assert_unverified_survivors(legacy=True)
        path = self.keys / other.id / "credential.json"
        path.write_bytes(b"{}")
        self.assert_unverified_survivors(legacy=True)
        path.unlink()
        self.assert_unverified_survivors(legacy=True)
        self.assertEqual(self.registry.list(), (self.row, pending, other))

    def test_peer_tombstone_requires_safe_storage_and_directory_sync(self):
        self.credentials.revoke(*self.args)
        other = self.enroll("pending")
        self.credentials.revoke(self.access, other.id, other.revision)
        directory = self.keys / other.id
        path = directory / "credential.json"
        path.chmod(0o644)
        self.assert_unverified_survivors(legacy=True)
        path.chmod(0o600)
        locked = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_unverified_survivors(legacy=True)
        finally:
            os.close(locked)
        sync = os.fsync

        def fail_peer_sync(fd):
            if os.path.samestat(os.fstat(fd), directory.stat()):
                raise OSError("private-marker")
            sync(fd)

        with patch("os.fsync", side_effect=fail_peer_sync):
            self.assert_unverified_survivors(legacy=True)
        self.restart().confirm(*self.args, confirmed=True)
        self.assertEqual(self.registry.list(), (other,))

    def test_fresh_retirement_and_covered_retry_do_not_require_peer_custody(self):
        peer = self.enroll("unavailable")
        (self.keys / peer.id / "credential.json").unlink()
        replace = os.replace

        def interrupt(source, target, **kwargs):
            if target == "external-instances.json":
                raise OSError
            replace(source, target, **kwargs)

        with (
            patch("os.replace", side_effect=interrupt),
            self.assertRaises(DisconnectUncertain),
        ):
            self.restart().confirm(*self.args, confirmed=True)
        self.assertFalse(self.credentials.is_current(*self.args))
        with patch.object(CredentialStore, "_retired_peer", side_effect=AssertionError):
            self.restart().confirm(*self.args, confirmed=True)
        self.assertEqual(self.registry.list(), (peer,))

    def test_interrupted_retirement_cannot_cover_new_or_changed_definitions(self):
        from utils.external_transfer import export_definitions, TransferError

        self.key, retired = "unrelated-fixture", self.key
        peer = self.enroll("other")
        replace = os.replace

        def interrupt(source, target, **kwargs):
            if target == "external-instances.json":
                raise OSError
            replace(source, target, **kwargs)

        with (
            patch("os.replace", side_effect=interrupt),
            self.assertRaises(DisconnectUncertain),
        ):
            self.service.confirm(*self.args, confirmed=True)
        self.assertNotIn(retired, self.record.read_text())
        self.assertNotIn(peer.url, self.record.read_text())

        def blocked():
            self.assert_unverified_survivors(legacy=False)
            with self.assertRaises(TransferError):
                export_definitions(
                    self.access,
                    self.registry,
                    "example transfer phrase",
                    credentials=self.credentials,
                )

        def relabel(row, label):
            return self.registry.rename(
                row.id,
                row.revision,
                label,
                on_change=lambda updated: self.credentials.stage_edit(
                    self.access, row.id, row.revision, updated.revision
                ),
            )

        # A new connection can carry the retired credential even when its
        # own key is unrelated. A changed label on an old row is also new.
        added = self.enroll(retired)
        blocked()
        self.restart().confirm(self.access, added.id, added.revision, confirmed=True)
        changed = relabel(peer, retired)
        blocked()
        relabel(changed, peer.label)
        self.restart().confirm(*self.args, confirmed=True)
        self.assertEqual([row.id for row in self.registry.list()], [peer.id])

    def test_crash_after_revocation_restarts_from_exact_tombstone(self):
        replace = os.replace

        def interrupt(source, target, **kwargs):
            if target == "external-instances.json":
                raise OSError(self.key)
            replace(source, target, **kwargs)

        with (
            patch("os.replace", side_effect=interrupt),
            self.assertRaises(DisconnectUncertain) as failure,
        ):
            self.service.confirm(*self.args, confirmed=True)
        self.assertIsNone(failure.exception.__context__)
        self.assertEqual(ExternalRegistry(self.metadata).list(), (self.row,))
        self.assertFalse(CredentialStore(self.keys).is_current(*self.args))
        with patch("utils.external_credentials._write", side_effect=AssertionError):
            self.restart().confirm(*self.args, confirmed=True)
        self.assertEqual(self.registry.list(), ())

    def test_sync_failures_require_reconciliation_not_credential_rollback(self):
        sync = os.fsync
        replace = os.replace
        renamed = None

        def record(source, target, **kwargs):
            nonlocal renamed
            replace(source, target, **kwargs)
            renamed = target

        def fail_sync(descriptor):
            if renamed:
                raise OSError(self.key)
            sync(descriptor)

        for expected in ("credential.json", "external-instances.json"):
            renamed = None
            with (
                patch("os.replace", side_effect=record),
                patch("os.fsync", side_effect=fail_sync),
                self.assertRaises(DisconnectUncertain),
            ):
                self.restart().confirm(*self.args, confirmed=True)
            self.assertEqual(renamed, expected)
            self.assertFalse(CredentialStore(self.keys).is_current(*self.args))
        self.assertEqual(ExternalRegistry(self.metadata).list(), ())
        with self.assertRaises(DisconnectNotFound):
            self.restart().confirm(*self.args, confirmed=True)

    def test_failed_guard_exit_cannot_report_clean_success(self):
        @contextmanager
        def guard(*_):
            yield True
            raise RuntimeError(self.key)

        self.guard.side_effect = guard
        with self.assertRaises(DisconnectUncertain) as error:
            self.service.confirm(*self.args, confirmed=True)
        self.assertIsNone(error.exception.__context__)
        self.assertFalse(self.credentials.is_current(*self.args))
        self.assertEqual(self.registry.list(), ())

    def test_retry_waits_for_durable_metadata_before_reporting_absence(self):
        sync = os.fsync
        replace = os.replace
        published = False
        directory = self.metadata.stat()
        failures = []

        def record(source, target, **kwargs):
            nonlocal published
            replace(source, target, **kwargs)
            if target == "external-instances.json":
                published = True

        def fail_readback(fd):
            if published and os.path.samestat(os.fstat(fd), directory):
                failures.append(True)
                raise OSError(self.key)
            sync(fd)

        with (
            patch("os.replace", side_effect=record),
            patch("os.fsync", side_effect=fail_readback),
        ):
            with self.assertRaises(DisconnectUncertain):
                self.service.confirm(*self.args, confirmed=True)
            with self.assertRaises(DisconnectUnavailable):
                self.restart().confirm(*self.args, confirmed=True)
            self.assertEqual(len(failures), 2)
            self.assertFalse(self.credentials.is_current(*self.args))
        with self.assertRaises(DisconnectNotFound):
            self.restart().confirm(*self.args, confirmed=True)
        self.guard.assert_called_once()
