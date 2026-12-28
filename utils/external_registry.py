"""Controller-private metadata for explicitly enrolled external Arr instances.

This module does not discover services, read setup inputs, store keys, or authorize
network access. Validate the service before enrollment and revalidate destinations
at connection time with the pinned API transport. Records are not API responses.
"""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from utils.external_families import ARR_ACTIVITY, FAMILIES
from utils.external_metadata import check_replacement
from utils.url_security import validate_url_scheme

_FILENAME = "external-instances.json"
_APPLICATIONS = "external-applications.json"
_LIMIT = 32
_MAX_BYTES = 256 * 1024
_TOKEN = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


class RegistryError(Exception):
    """Safe to report without the private input or underlying storage error."""


class InvalidRegistration(RegistryError):
    pass


class RegistryConflict(RegistryError):
    pass


class RegistryUnavailable(RegistryError):
    pass


class RegistryCommitUncertain(RegistryError):
    """Reconcile metadata and staged credentials before attempting another write."""


@dataclass(frozen=True, slots=True)
class ExternalInstance:
    id: str
    revision: str
    service_key: str
    label: str = field(repr=False)
    url: str = field(repr=False)
    allow_private: bool
    verify_tls: bool


def _destination(url: str) -> str:
    """Canonicalize syntax only. Do not resolve aliases or fold proxy path case."""
    if (
        not isinstance(url, str)
        or len(url) > 2048
        or not url.isascii()
        or re.search(r"[\x00-\x20\x7f\\?#]", url)
    ):
        raise ValueError
    parts = urlsplit(validate_url_scheme(url))
    host = parts.hostname
    if not host or parts.port == 0 or parts.netloc.endswith(":"):
        raise ValueError
    if ":" in host:
        if "%" in host or not re.fullmatch(r"\[[^]]+\](?::[0-9]+)?", parts.netloc):
            raise ValueError
        host = f"[{ipaddress.IPv6Address(host).compressed}]"
    else:
        host = host.removesuffix(".")
        if (
            "[" in parts.netloc
            or len(host) > 253
            or not all(
                re.fullmatch(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", label)
                for label in host.split(".")
            )
        ):
            raise ValueError
        if re.fullmatch(r"[0-9.]+", host):
            host = str(ipaddress.IPv4Address(host))
    default = 443 if parts.scheme == "https" else 80
    port = f":{parts.port}" if parts.port not in (None, default) else ""
    # Refuse ambiguous proxy routes rather than silently targeting another path.
    if (
        "//" in parts.path
        or not re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", parts.path)
        or re.search(
            r"%(?![a-fA-F0-9]{2})|%(?:[01][a-f0-9]|25|2f|5c|7f)", parts.path, re.I
        )
    ):
        raise ValueError
    path = parts.path.rstrip("/")

    def unescape(match):
        char = chr(int(match[1], 16))
        return char if re.fullmatch(r"[A-Za-z0-9._~-]", char) else match[0].upper()

    path = re.sub(r"%([a-fA-F0-9]{2})", unescape, path)
    if any(segment in (".", "..") for segment in path.split("/")):
        raise ValueError
    return f"{parts.scheme}://{host}{port}{path}"


def _registration_destination(
    service_key, label, url, allow_private, verify_tls
) -> str:
    if (
        service_key not in FAMILIES
        or not isinstance(label, str)
        or not 1 <= len(label) <= 120
        or label.strip() != label
        or not label.isprintable()
        or type(allow_private) is not bool
        or type(verify_tls) is not bool
    ):
        raise InvalidRegistration("Invalid external service metadata.")
    try:
        return _destination(url)
    except (TypeError, ValueError):
        # URL parsing errors may contain credentials. Do not chain the error.
        pass
    raise InvalidRegistration("Invalid external service destination.")


def validate_registration(
    service_key, label, url, allow_private=False, verify_tls=True
) -> str:
    """Return a canonical comparison key without contacting the destination."""
    return _registration_destination(service_key, label, url, allow_private, verify_tls)


def _identity(row: ExternalInstance) -> str:
    if (
        not isinstance(row.id, str)
        or not isinstance(row.revision, str)
        or not _TOKEN.fullmatch(row.id)
        or not _TOKEN.fullmatch(row.revision)
        or row.id == row.revision
    ):
        raise InvalidRegistration("Invalid external service identity.")
    return _registration_destination(
        row.service_key, row.label, row.url, row.allow_private, row.verify_tls
    )


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read_group(directory, filename, rows, destinations):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(filename, flags, dir_fd=directory)
    except FileNotFoundError:
        return
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > _MAX_BYTES
        ):
            raise ValueError
        raw = stream.read(_MAX_BYTES + 1)
        if len(raw) != info.st_size:
            raise ValueError
    state = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if (
        not isinstance(state, dict)
        or set(state) != {"version", "services"}
        or type(state["version"]) is not int
        or state["version"] != 1
        or not isinstance(state["services"], list)
        or len(state["services"]) > _LIMIT
    ):
        raise ValueError
    for item in state["services"]:
        row = ExternalInstance(**item)
        destination = _identity(row)
        if _filename(row) != filename or len(rows) >= _LIMIT:
            raise ValueError
        if row.id in rows or destination in destinations:
            raise ValueError
        rows[row.id] = row
        destinations.add(destination)


def _filename(row):
    return _FILENAME if row.service_key in ARR_ACTIVITY else _APPLICATIONS


def _read(directory):
    rows = {}
    destinations = set()
    for filename in (_FILENAME, _APPLICATIONS):
        _read_group(directory, filename, rows, destinations)
    return rows


_REVIEW_FIELDS = ("definition", "label", "url")


def _holds(directory, identifier):
    """Private review markers survive a crash or a key-only rotation."""
    held = {}
    for field_name in _REVIEW_FIELDS:
        name = f".export-review-{identifier}-{field_name}"
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (
            info.st_uid != os.geteuid()
            or info.st_mode != stat.S_IFREG | 0o600
            or info.st_nlink != 1
            or info.st_size > 1024
        ):
            raise RegistryUnavailable("Unsafe export review marker.")
        held[field_name] = name
    return held


def _evidence(directory, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        return stream.read(1025)


def _hold(directory, item, field_name, spans):
    identifier = item.id
    if field_name not in _REVIEW_FIELDS or not _TOKEN.fullmatch(identifier):
        raise RegistryConflict("Invalid export review.")
    # The match coordinates have meaning only on this private revision.
    # Never save a second copy of a password, key or credential fingerprint.
    evidence = b""
    if field_name != "definition":
        evidence = json.dumps([identifier, item.revision, field_name, spans]).encode()
    existing = _holds(directory, identifier).get(field_name)
    if existing:
        if _evidence(directory, existing) != evidence:
            raise RegistryConflict("Complete the pending export review first.")
    else:
        fd = os.open(
            f".export-review-{identifier}-{field_name}",
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            os.fchmod(fd, 0o600)
            if os.write(fd, evidence) != len(evidence):
                raise RegistryUnavailable("Incomplete export review marker.")
            os.fsync(fd)
        finally:
            os.close(fd)
    # A failed sync on a previous attempt must not allow key replacement.
    os.fsync(directory)


def _check_holds(directory, held, current, replacement):
    for field, name in held.items():
        if field == "definition":
            continue
        if replacement is None:
            raise InvalidRegistration("Review the full connection definition.")
        try:
            identifier, revision, source, spans = json.loads(_evidence(directory, name))
            if (identifier, revision, source) != (current.id, current.revision, field):
                raise ValueError
            check_replacement(
                getattr(current, field), spans, (replacement.label, replacement.url)
            )
        except (TypeError, ValueError, RecursionError):
            raise InvalidRegistration("Check the held connection metadata.") from None


def _review_candidate(directory, rows, candidate, *, full_review=False):
    # Do not let a held value migrate to another row in the interval
    # between correcting one definition and reviewing its peers.
    own = {}
    for item in rows.values():
        held = _holds(directory, item.id)
        if item.id == candidate.id:
            own = held
            if not full_review:
                _check_holds(directory, held, item, None)
                continue
        _check_holds(directory, held, item, candidate)
    return own


def _release(directory, held):
    if not held:
        return
    try:
        for name in held.values():
            os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    except OSError:
        raise RegistryCommitUncertain(
            "Check export review after publication."
        ) from None


def _successor(row):
    # Include the random successor revision and all reviewed fields. No
    # credential, prior exposed text or plaintext address goes in the proof.
    data = json.dumps(asdict(row), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).digest()


def _finish_review(directory, row):
    name = f".export-successor-{row.id}"
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (
        info.st_uid != os.geteuid()
        or info.st_mode != stat.S_IFREG | 0o600
        or info.st_nlink != 1
        or info.st_size != 32
    ):
        raise RegistryUnavailable("Unsafe review completion record.")
    # Only the exact successor proves publication. Before replacement a
    # failed edit leaves the old holds intact. After replacement a failed
    # cleanup can leave just a subset, so sync removals before the proof.
    if _evidence(directory, name) == _successor(row):
        _release(directory, _holds(directory, row.id))
    _release(directory, {"successor": name})


def _publish(directory, rows, candidate, prepare=None):
    # Each transaction changes exactly one family group. Never rewrite the
    # legacy inventory with a row an older controller cannot understand.
    filename = _filename(candidate)
    data = {
        "version": 1,
        "services": [
            asdict(row) for row in rows.values() if _filename(row) == filename
        ],
    }
    encoded = json.dumps(data).encode("utf-8")
    _replace_private(directory, filename, encoded, candidate, prepare)


def _replace_private(directory, filename, encoded, candidate=None, prepare=None):
    if len(encoded) > _MAX_BYTES:
        raise RegistryConflict("External registry size limit exceeded.")
    temporary = f".{filename}.{uuid.uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(descriptor, 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(descriptor)
        rollback = prepare(candidate) if prepare is not None else None
        failure = None
        try:
            os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        except OSError:
            failure = RegistryUnavailable("External registry storage unavailable.")
            if rollback is not None:
                try:
                    rollback()
                except Exception:
                    failure = RegistryCommitUncertain("Reconcile staged credentials.")
        if failure is not None:
            # Do not chain private filesystem or credential callback exceptions.
            raise failure
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=directory)
        except OSError:
            # An orphaned private staging file must not mask a custody failure.
            pass
        raise
    # The new revision is visible. Never discard its credentials on fsync failure.
    try:
        os.fsync(directory)
        return
    except OSError:
        pass
    raise RegistryCommitUncertain("Check registry durability before retrying.")


class ExternalRegistry:
    """A dedicated, existing 0700 directory on a local, flock-capable filesystem."""

    def __init__(self, directory: Path | str):
        self.directory = Path(directory)

    @contextmanager
    def _locked(self, *, write=False):
        path = self.directory
        if not path.is_absolute() or ".." in path.parts:
            raise RegistryUnavailable("Invalid registry directory.")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = None
        try:
            descriptor = os.open(path.anchor, flags)
            for part in path.parts[1:]:
                info = os.fstat(descriptor)
                if info.st_uid not in (0, os.geteuid()) or (
                    info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
                ):
                    raise PermissionError
                parent = descriptor
                descriptor = os.open(part, flags, dir_fd=parent)
                os.close(parent)
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError
            # Lock the directory, not the file that is replaced on every write.
            fcntl.flock(descriptor, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            # A previous replace may be visible despite an interrupted directory
            # sync. Confirm that state under the same lock before trusting either
            # a present revision or its absence, including after a restart.
            os.fsync(descriptor)
            try:
                rows = _read(descriptor)
            except (InvalidRegistration, TypeError, ValueError, RecursionError):
                # JSON parsing errors may retain the original document.
                rows = None
            if rows is None:
                raise RegistryUnavailable("Inconsistent external registry.")
            if write:
                for row in rows.values():
                    _finish_review(descriptor, row)
            yield descriptor, rows
            return
        except OSError:
            pass
        finally:
            if descriptor is not None:
                os.close(descriptor)
        raise RegistryUnavailable("External registry storage unavailable.")

    def list(self) -> tuple[ExternalInstance, ...]:
        with self._locked() as (_, rows):
            return tuple(rows.values())

    def exportable(self):
        with self._locked() as (directory, rows):
            if any(_holds(directory, identifier) for identifier in rows):
                raise RegistryConflict(
                    "Review saved connection definitions before export."
                )
            return tuple(rows.values())

    def register(
        self,
        service_key,
        label,
        url,
        allow_private=False,
        verify_tls=True,
        *,
        on_register=None,
    ) -> ExternalInstance:
        """Stage credentials under lock before publication.

        The optional callback receives the new record. It must clean up on its
        own failure or return an undo function for a failed metadata replace.
        Callbacks must not re-enter the registry or perform remote work.
        """
        row = ExternalInstance(
            uuid.uuid4().hex,
            uuid.uuid4().hex,
            service_key,
            label,
            url,
            allow_private,
            verify_tls,
        )
        destination = _identity(row)
        with self._locked(write=True) as (directory, rows):
            if (
                len(rows) >= _LIMIT
                or row.id in rows
                or any(_destination(old.url) == destination for old in rows.values())
            ):
                raise RegistryConflict("Cannot add this external service.")
            _review_candidate(directory, rows, row)
            rows[row.id] = row
            _publish(directory, rows, row, on_register)
            return row

    @staticmethod
    def _current(rows, identifier, revision):
        row = rows.get(identifier) if isinstance(identifier, str) else None
        if row is None or row.revision != revision:
            raise RegistryConflict("Missing or changed external service.")
        return row

    def revise(
        self,
        original: ExternalInstance,
        *,
        label,
        url,
        allow_private,
        verify_tls,
        prepare,
        full_review=False,
    ):
        """Replace reviewed metadata, atomically comparing against the observed row."""
        with self._locked(write=True) as (directory, rows):
            current = self._current(rows, original.id, original.revision)
            if current != original:
                raise RegistryConflict("External registration changed.")
            updated = replace(
                current,
                revision=uuid.uuid4().hex,
                label=label,
                url=url,
                allow_private=allow_private,
                verify_tls=verify_tls,
            )
            destination = _identity(updated)
            if updated.revision == current.revision or any(
                other.id != current.id and _destination(other.url) == destination
                for other in rows.values()
            ):
                raise RegistryConflict("Conflicting external registration.")
            held = _review_candidate(directory, rows, updated, full_review=full_review)
            rows[current.id] = updated

            def stage(row):
                def hold(identifier, field, spans=None):
                    _hold(directory, rows[identifier], field, spans)

                return prepare(row, tuple(rows.values()), hold)

            # A cleanup review counts only after durable publication. A
            # failed edit can leave a conservative hold, never an export gap.
            if full_review and held:
                _replace_private(
                    directory, f".export-successor-{updated.id}", _successor(updated)
                )
            _publish(directory, rows, updated, stage)
            if full_review and held:
                try:
                    _finish_review(directory, updated)
                except (OSError, RegistryUnavailable):
                    raise RegistryCommitUncertain(
                        "Verify published review cleanup."
                    ) from None
            return updated

    def rename(
        self, identifier, revision, label, *, on_change=None
    ) -> ExternalInstance:
        """Compare and swap a label. Stage the new revision as in register()."""
        with self._locked(write=True) as (directory, rows):
            old = self._current(rows, identifier, revision)
            row = replace(old, label=label, revision=uuid.uuid4().hex)
            _identity(row)
            if row.revision == old.revision:
                raise RegistryConflict("Unable to issue a new revision.")
            _review_candidate(directory, rows, row)
            rows[row.id] = row
            _publish(directory, rows, row, on_change)
            return row

    def remove(self, identifier, revision, *, before_remove=None) -> ExternalInstance:
        """Check the revision and retire local state under the same write lock.

        The optional callback receives the removed row and surviving rows
        after staging, before publication. It must not re-enter the registry.
        Irreversible retirement returns no rollback.
        """
        with self._locked(write=True) as (directory, rows):
            row = self._current(rows, identifier, revision)
            del rows[row.id]

            def retire(candidate):
                if before_remove is not None:
                    return before_remove(candidate, tuple(rows.values()))

            held = _holds(directory, row.id)
            _publish(directory, rows, row, retire)
            _release(directory, held)
            return row
