"""Internal custody for explicitly enrolled external connections; no setup import.

The caller provisions a dedicated, controller-owned 0700 directory on a local
filesystem outside setup, application, media and automatic backup roots. Records
are private plaintext, not encrypted archives. Do not register this directory
with backup selectors. Recover missing credentials by explicit re-enrollment
or a verified edit with a fresh key. Never restore old key files or replay setup history.

The registry supplies independent random UUID hex IDs and revisions. Publish
metadata only after a successful mutation. A crash between stores, a missing
record or a revision mismatch must disable use; never fall back to an older
key. Observations are valid only for their exact, still-current revision.

CredentialCommitUncertain means the rename may already be visible. Do not
assume success or rollback. Reopen and check the expected and proposed revisions
with is_current before reconciling registry metadata. If durability cannot be
confirmed or neither matches, suspend access pending explicit recovery.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class AccessDenied(PermissionError):
    """The caller lacks an authenticated session or an explicit grant."""


class CredentialError(RuntimeError):
    """Unsafe, incomplete, busy or unavailable custody state."""


class CredentialCommitUncertain(CredentialError):
    """Reopen and reconcile the active revision before any metadata update."""


class RevisionConflict(CredentialError):
    """The supplied identity or revision is no longer eligible."""


class SurvivorConflict(CredentialError):
    """The retired key cannot be rechecked against the remaining definitions."""

    def __init__(self, *, legacy: bool):
        super().__init__(
            "Retirement evidence does not cover the remaining connections."
        )
        self.legacy = legacy


@dataclass(frozen=True, slots=True)
class ExternalAccess:
    """Trusted server-side policy result, never constructed from a request body."""

    auth_enabled: bool = False
    session_valid: bool = False
    inspect: bool = False
    manage: bool = False
    activity: bool = False
    mappings: bool = False

    def _require(self, granted: bool) -> None:
        if self.auth_enabled is not True or self.session_valid is not True:
            raise AccessDenied("An authenticated DUMB session is required.")
        if granted is not True:
            raise AccessDenied("External service permission required.")

    def require_inspect(self) -> None:
        self._require(self.inspect)

    def require_manage(self) -> None:
        self._require(self.manage)


_ID = re.compile(r"[0-9a-f]{32}")
_KEY = re.compile(r"[!-~]{1,8192}")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_RECORD = "credential.json"
_MAX_BYTES = 256 * 1024


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise CredentialError("Invalid external identity or revision.")


def _validate_key(key: str) -> None:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise CredentialError("Invalid external credential.")


def _private(fd: int, mode: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode != mode:
        raise CredentialError("Unsafe credential storage.")


def _check_parent(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid not in (0, os.geteuid()) or (
        info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
    ):
        raise CredentialError("Unsafe credential storage parent.")


def _barrier(fd: int) -> None:
    try:
        os.fsync(fd)
        return
    except OSError:
        pass
    raise CredentialCommitUncertain("Cannot confirm durable credential state.")


@contextmanager
def _locked(
    directory: Path, service_id: str, *, create=False, write=False, recover=False
) -> Iterator[int]:
    """Pin a private directory per instance; do not lock replaceable key files."""
    _identifier(service_id)
    if not directory.is_absolute() or not directory.name or ".." in directory.parts:
        raise CredentialError("Invalid credential storage path.")
    try:
        fd = os.open("/", _DIRECTORY)
        try:
            for part in directory.parts[1:]:
                _check_parent(fd)
                child = os.open(part, _DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
            _private(fd, stat.S_IFDIR | 0o700)
            if create or recover:
                try:
                    os.mkdir(service_id, 0o700, dir_fd=fd)
                except FileExistsError:
                    if not recover:
                        raise RevisionConflict(
                            "External identity already reserved."
                        ) from None
                os.fsync(fd)
            child = os.open(service_id, _DIRECTORY, dir_fd=fd)
        finally:
            os.close(fd)
        try:
            _private(child, stat.S_IFDIR | 0o700)
            mode = fcntl.LOCK_EX if write else fcntl.LOCK_SH
            fcntl.flock(child, mode | fcntl.LOCK_NB)
            yield child
        finally:
            os.close(child)
    except OSError:
        raise CredentialError("External credential storage unavailable.") from None


def _encode(
    service_id: str, revisions: list[str], key: str | None, reviewed=()
) -> bytes:
    # Only a terminal tombstone needs survivor evidence. Keep ordinary
    # credentials and empty retirements compatible with the original format.
    record = [1, service_id, revisions, key]
    if reviewed:
        if (
            key is not None
            or len(reviewed) > 31
            or any(
                not isinstance(item, str) or not re.fullmatch(r"[a-f0-9]{64}", item)
                for item in reviewed
            )
        ):
            raise CredentialError("Invalid retirement evidence.")
        record = [2, service_id, revisions, None, sorted(set(reviewed))]
    return json.dumps(record, separators=(",", ":")).encode()


def _read(fd: int, service_id: str) -> tuple[list[str], str | None, list[str] | None]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(_RECORD, flags, dir_fd=fd), "rb") as handle:
        _private(handle.fileno(), stat.S_IFREG | 0o600)
        info = os.fstat(handle.fileno())
        if info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            raise CredentialError("Unsafe credential record.")
        raw = handle.read(_MAX_BYTES + 1)
    try:
        version, owner, revisions, key, *evidence = json.loads(raw)
        reviewed = evidence[0] if evidence else []
        if (
            not isinstance(reviewed, list)
            or version not in (1, 2)
            or owner != service_id
            or not isinstance(revisions, list)
            or not revisions
            or len(raw) != info.st_size
            or _encode(service_id, revisions, key, reviewed) != raw
        ):
            raise ValueError
        for revision in revisions:
            _identifier(revision)
        if len(set(revisions)) != len(revisions):
            raise ValueError
        if key is not None:
            _validate_key(key)
        return revisions, key, reviewed if version == 2 else None
    except (ValueError, TypeError, RecursionError):
        pass
    raise CredentialError("Invalid credential record.")


def _write(
    fd: int, service_id: str, revisions: list[str], key: str | None, *, reviewed=()
) -> None:
    raw = _encode(service_id, revisions, key, reviewed)
    if len(raw) > _MAX_BYTES:
        raise CredentialError("Credential revision capacity reached. Re-enroll.")
    # One writer per instance. A crash may leave an uncommitted temporary file;
    # never read it as an active key, and retire it before the next mutation.
    temporary = ".pending"
    try:
        os.unlink(temporary, dir_fd=fd)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(temporary, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(descriptor, "wb") as target:
            _private(descriptor, stat.S_IFREG | 0o600)
            target.write(raw)
            target.flush()
            os.fsync(descriptor)
        os.replace(temporary, _RECORD, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=fd)
        except OSError:
            pass
        raise
    # No pending file remains after replacement. Preserve any uncertain outcome.
    _barrier(fd)


def _latest(
    fd: int, service_id: str, revision: str
) -> tuple[list[str], str | None, list[str] | None]:
    _identifier(revision)
    # A previous rename may still be visible despite a failed directory sync.
    # Confirm durability under the same lock before trusting any revision.
    _barrier(fd)
    revisions, key, reviewed = _read(fd, service_id)
    if revisions[-1] != revision:
        raise RevisionConflict("External credential revision is inactive.")
    return revisions, key, reviewed


def _active(fd: int, service_id: str, revision: str) -> tuple[list[str], str]:
    revisions, key, _ = _latest(fd, service_id, revision)
    if key is None:
        raise RevisionConflict("External credential revision is inactive.")
    return revisions, key


class CredentialStore:
    """A management-only store, not a public status or configuration source."""

    def __init__(self, directory: Path):
        self._directory = directory

    def create(
        self, access: ExternalAccess, service_id: str, revision: str, key: str
    ) -> None:
        access.require_manage()
        _identifier(revision)
        _validate_key(key)
        with _locked(self._directory, service_id, create=True, write=True) as fd:
            _write(fd, service_id, [revision], key)

    def stage_edit(
        self,
        access,
        service_id,
        revision,
        new_revision,
        replacement=None,
        *,
        check_previous=None,
    ):
        """Called only under the registry's exact revision lock.

        Keep a private undo closure until metadata publication. Interrupted
        publication leaves a mismatch, never permission to use the wrong key.
        Fresh credentials can repair a missing record or an unpublished newer
        revision, but cannot resurrect an intentionally retired registration.
        """
        access.require_manage()
        _identifier(revision)
        _identifier(new_revision)
        fresh = replacement is not None
        if fresh:
            _validate_key(replacement)
        with _locked(self._directory, service_id, write=True, recover=fresh) as fd:
            _barrier(fd)
            try:
                revisions, previous, _ = _read(fd, service_id)
            except FileNotFoundError:
                if not fresh:
                    raise
                revisions, previous = [revision], None
            else:
                if (
                    previous is None
                    or revision not in revisions
                    or (not fresh and revisions[-1] != revision)
                ):
                    raise RevisionConflict("Inactive external revision.")
            if new_revision in revisions:
                raise RevisionConflict("Duplicate credential revision.")
            if fresh and check_previous is not None:
                # Only a trusted local validator may inspect the key. Refuse
                # before dropping the only record of the previous credential.
                check_previous(
                    previous, previous is not None and revisions[-1] == revision
                )
            _write(
                fd,
                service_id,
                [*revisions, new_revision],
                replacement if fresh else previous,
            )

        def undo():
            with _locked(self._directory, service_id, write=True) as fd:
                _active(fd, service_id, new_revision)
                if previous is None:
                    os.unlink(_RECORD, dir_fd=fd)
                    _barrier(fd)
                else:
                    _write(fd, service_id, revisions, previous)

        return undo

    def rotate(
        self,
        access: ExternalAccess,
        service_id: str,
        expected_revision: str,
        new_revision: str,
        key: str,
    ) -> None:
        access.require_manage()
        _identifier(new_revision)
        _validate_key(key)
        with _locked(self._directory, service_id, write=True) as fd:
            revisions, _ = _active(fd, service_id, expected_revision)
            if new_revision in revisions:
                raise RevisionConflict("External revision already used.")
            _write(fd, service_id, [*revisions, new_revision], key)

    def revoke(
        self, access: ExternalAccess, service_id: str, expected_revision: str
    ) -> None:
        """Forget the key, retaining a tombstone to prevent ID reuse."""
        access.require_manage()
        with _locked(self._directory, service_id, write=True) as fd:
            revisions, _ = _active(fd, service_id, expected_revision)
            _write(fd, service_id, revisions, None)

    def _retired_peer(self, service_id: str, revision: str) -> bool:
        """Only a durable, terminal tombstone for this exact row is conclusive."""
        try:
            with _locked(self._directory, service_id) as fd:
                _, key, _ = _latest(fd, service_id, revision)
                return key is None
        except CredentialError:
            # Busy, unreadable, missing, uncertain and stale all count as live.
            return False

    def ensure_revoked(
        self,
        access: ExternalAccess,
        service_id: str,
        expected_revision: str,
        *,
        check_previous=None,
        survivors=(),
    ) -> None:
        """Complete a disconnect even after a crash following key retirement.

        Only a durable tombstone for this exact revision counts as retired.
        Missing, unreadable and mismatched records remain errors. Under the
        registry write lock, survivors may map fingerprints to (ID, revision).
        Only the fingerprints are persisted.
        """
        access.require_manage()
        with _locked(self._directory, service_id, write=True) as fd:
            _, key, reviewed = _latest(fd, service_id, expected_revision)
            if key is None:
                # Only retry needs peer evidence. Two interrupted retirements
                # must not block each other when neither key can be used again.
                for fingerprint in set(survivors).difference(reviewed or ()):
                    if not isinstance(survivors, Mapping) or not self._retired_peer(
                        *survivors[fingerprint]
                    ):
                        raise SurvivorConflict(legacy=reviewed is None)
                return
            if check_previous is not None:
                check_previous(key)
            elif survivors:
                raise CredentialError("Missing retirement check.")
            # Tombstones cannot be reactivated; only the final revision
            # is needed to retry. Leave room for the bounded evidence.
            _write(fd, service_id, [expected_revision], None, reviewed=survivors)

    def is_current(
        self, access: ExternalAccess, service_id: str, revision: str
    ) -> bool:
        """Check before publishing a result; never give inspectors key access."""
        access.require_manage()
        try:
            with _locked(self._directory, service_id) as fd:
                _active(fd, service_id, revision)
                return True
        except RevisionConflict:
            return False

    def use(
        self,
        access: ExternalAccess,
        service_id: str,
        revision: str,
        consumer: Callable[[str], None],
    ) -> None:
        """Run a trusted, bounded synchronous operation under a shared lock.

        The consumer must not retain or log its argument. Neither its result nor
        its exception is returned. Concurrent rotations/revocations fail busy
        rather than reporting success while the old key is still in use.
        """
        access.require_manage()
        with _locked(self._directory, service_id) as fd:
            _, key = _active(fd, service_id, revision)
            try:
                consumer(key)
                return
            except Exception:
                pass
            raise CredentialError("External credential operation failed.")
