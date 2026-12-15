"""Bounded presentation preferences; never workflow or recovery authority."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
import uuid

ROOT_NAME = "notice-preferences"
STATE_NAME = "state.json"
LOCK_NAME = ".lock"
SCHEMA_VERSION = 1
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_PRINCIPALS = 64
MAX_RECORDS = 256
MAX_TOTAL_RECORDS = 4096
MAX_UPDATES = 32
MAX_SNOOZE_SECONDS = 90 * 86400
KIND_LIMITS = {
    "project_update": 128,
    "infinidysk_invitation": 1,
    "infinidysk_major_completion": 32,
    "infinidysk_postgres_completion": 32,
    "setup_checklist": 32,
    "setup_walkthrough": 16,
}
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_HASH = re.compile(r"[a-f0-9]{64}")
_TEMPORARY = re.compile(r"\.state-[a-f0-9]{32}\.tmp")
_EMPTY_CONTEXT_NONCE = secrets.token_hex(32)
_MAX_INTEGER = 2**63 - 1


class NoticePreferencesError(ValueError):
    def __init__(self, message, *, status_code=400, code="invalid_preferences"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _unavailable():
    return NoticePreferencesError(
        "Notice preferences are unavailable. Preserve their private state and review controller ownership or storage.",
        status_code=503,
        code="preferences_unavailable",
    )


def _conflict():
    return NoticePreferencesError(
        "The notice preference context changed. Refresh before choosing again.",
        status_code=409,
        code="preferences_context_changed",
    )


def _digest(value):
    # An opaque presentation namespace, not a password or authentication verifier.
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class NoticePrincipal:
    scope: str
    key: str

    @classmethod
    def account(cls, provider, subject):
        if (
            provider not in {"local", "oidc"}
            or not isinstance(subject, str)
            or not 0 < len(subject) <= 4096
        ):
            raise NoticePreferencesError("The authenticated principal is invalid.")
        return cls("account", _digest(["account", provider, subject]))

    @classmethod
    def shared(cls):
        return cls("shared", _digest(["shared-installation"]))


def _integer(value, maximum=_MAX_INTEGER):
    return type(value) is int and 0 <= value <= maximum


def _subject(kind, value, kind_limits=None):
    limits = KIND_LIMITS if kind_limits is None else kind_limits
    if not isinstance(kind, str) or kind not in limits or not isinstance(value, str):
        raise NoticePreferencesError("Choose a supported notice kind and subject.")
    if kind == "project_update":
        valid = (
            0 < len(value) <= 512
            and value == value.strip()
            and all(32 <= ord(character) <= 126 for character in value)
        )
    elif kind == "infinidysk_invitation":
        valid = value == "infinidysk-v2"
    else:
        valid = _IDENTIFIER.fullmatch(value) is not None
    if not valid:
        raise NoticePreferencesError("The notice subject is invalid or too long.")


def _position(subject, value):
    if (
        not isinstance(value, dict)
        or set(value) != {"runId", "activeActionId", "includeOptionalChecks", "paused"}
        or value["runId"] != subject
        or not isinstance(value["runId"], str)
        or _IDENTIFIER.fullmatch(value["runId"]) is None
        or (
            value["activeActionId"] is not None
            and (
                not isinstance(value["activeActionId"], str)
                or not 0 < len(value["activeActionId"]) <= 512
                or not value["activeActionId"].isprintable()
            )
        )
        or type(value["includeOptionalChecks"]) is not bool
        or type(value["paused"]) is not bool
    ):
        raise NoticePreferencesError("The walkthrough position is invalid.")


def validate_updates(updates, kind_limits=None):
    if not isinstance(updates, list) or not 1 <= len(updates) <= MAX_UPDATES:
        raise NoticePreferencesError("Submit between 1 and 32 preference updates.")
    try:
        result = copy.deepcopy(updates)
    except (ValueError, TypeError, RecursionError):
        raise NoticePreferencesError(
            "The preference update shape is invalid."
        ) from None
    for update in result:
        if (
            not isinstance(update, dict)
            or not {"kind", "subject", "action"} <= set(update)
            or set(update) - {"kind", "subject", "action", "duration_seconds", "value"}
        ):
            raise NoticePreferencesError("The preference update shape is invalid.")
        _subject(update["kind"], update["subject"], kind_limits)
        action = update["action"]
        if not isinstance(action, str) or action not in {
            "dismiss",
            "snooze",
            "restore",
            "forget",
            "seen",
            "position",
        }:
            raise NoticePreferencesError("The presentation action is unsupported.")
        if action == "snooze":
            duration = update.get("duration_seconds")
            if not _integer(duration, MAX_SNOOZE_SECONDS) or duration < 1:
                raise NoticePreferencesError(
                    "Snooze must be between 1 second and 90 days."
                )
        elif "duration_seconds" in update:
            raise NoticePreferencesError("Only snooze accepts a duration.")
        if action == "position":
            if update["kind"] != "setup_walkthrough":
                raise NoticePreferencesError("Only walkthroughs accept a position.")
            _position(update["subject"], update.get("value"))
        elif "value" in update:
            raise NoticePreferencesError("Only walkthrough positions accept a value.")
    return result


def _mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise _unavailable()


def _stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _node(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate preference field.")
        value[key] = item
    return value


def _validate_state(value, kind_limits=None):
    limits = KIND_LIMITS if kind_limits is None else kind_limits
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "installation_id", "revision", "principals"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or not isinstance(value["installation_id"], str)
        or str(uuid.UUID(value["installation_id"])) != value["installation_id"]
        or not _integer(value["revision"])
        or not isinstance(value["principals"], dict)
        or len(value["principals"]) > MAX_PRINCIPALS
    ):
        raise ValueError("Invalid preference state.")
    total = 0
    for key, principal in value["principals"].items():
        if (
            not _HASH.fullmatch(key)
            or not isinstance(principal, dict)
            or set(principal) != {"scope", "records"}
            or principal["scope"] not in {"account", "shared"}
            or not isinstance(principal["records"], list)
            or len(principal["records"]) > MAX_RECORDS
        ):
            raise ValueError("Invalid preference principal.")
        counts, seen = {}, set()
        total += len(principal["records"])
        for record in principal["records"]:
            required = {
                "kind",
                "subject",
                "dismissed",
                "snoozed_until",
                "seen_at",
                "updated_at",
            }
            if (
                not isinstance(record, dict)
                or not required <= set(record)
                or set(record) - required - {"value", "snooze_duration_seconds"}
                or type(record["dismissed"]) is not bool
                or any(
                    not _integer(record[name])
                    for name in ("snoozed_until", "seen_at", "updated_at")
                )
                or not _integer(
                    record.get("snooze_duration_seconds", 0), MAX_SNOOZE_SECONDS
                )
            ):
                raise ValueError("Invalid preference record.")
            _subject(record["kind"], record["subject"], limits)
            identity = (record["kind"], record["subject"])
            if identity in seen:
                raise ValueError("Duplicate preference record.")
            seen.add(identity)
            counts[record["kind"]] = counts.get(record["kind"], 0) + 1
            if counts[record["kind"]] > limits[record["kind"]]:
                raise ValueError("Preference kind exceeds its budget.")
            if "value" in record:
                if record["kind"] != "setup_walkthrough":
                    raise ValueError("Unsupported preference value.")
                _position(record["subject"], record["value"])
    if total > MAX_TOTAL_RECORDS:
        raise ValueError("Preference state exceeds its record budget.")


@contextmanager
def _persistence_work():
    from utils.installation_backup import installation_persistence_work

    with installation_persistence_work("Notice presentation preferences") as admitted:
        if not admitted:
            raise NoticePreferencesError(
                "Installation backup or recovery currently owns persistence. Retry later.",
                status_code=409,
                code="preferences_busy",
            )
        yield


class NoticePreferencesStore:
    root_name = ROOT_NAME
    state_name = STATE_NAME
    kind_limits = KIND_LIMITS
    namespace = "notice-preferences-v1"

    def __init__(
        self, config_path, *, clock=time.time, persistence_work=None, context_nonce=None
    ):
        path = Path(config_path)
        if not path.is_absolute() or ".." in path.parts or path.parent == Path("/"):
            raise _unavailable()
        self.config_path = path
        self.parent = path.parent
        self.clock = clock
        self.persistence_work = persistence_work or _persistence_work
        self.context_nonce = context_nonce or _EMPTY_CONTEXT_NONCE

    def _parent_fd(self):
        current = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for part in self.parent.parts[1:]:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=current,
                )
                os.close(current)
                current = child
            return os.dup(current)
        finally:
            os.close(current)

    @contextmanager
    def _directory(self, create):
        parent, root = self._parent_fd(), None
        created = False
        try:
            if create:
                try:
                    os.mkdir(self.root_name, 0o700, dir_fd=parent)
                    created = True
                except FileExistsError:
                    pass
            try:
                root = os.open(
                    self.root_name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=parent,
                )
            except FileNotFoundError:
                if create:
                    raise
            if root is not None:
                if created:
                    if os.fstat(root).st_uid != os.geteuid():
                        raise _unavailable()
                    os.fchown(root, os.geteuid(), os.getegid())
                    os.fchmod(root, 0o700)
                    os.fsync(parent)
                info = os.fstat(root)
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
                    or stat.S_IMODE(info.st_mode) != 0o700
                    or _mount_id(root) != _mount_id(parent)
                ):
                    raise _unavailable()
            yield parent, root
        finally:
            if root is not None:
                os.close(root)
            os.close(parent)

    @staticmethod
    def _file(descriptor, root, *, lock=False):
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > (0 if lock else MAX_FILE_BYTES)
            or _mount_id(descriptor) != _mount_id(root)
        ):
            raise _unavailable()
        return info

    def _binding(self, parent, root, lock):
        with _reopened(self._parent_fd) as fresh:
            if _node(os.fstat(parent)) != _node(os.fstat(fresh)):
                raise _conflict()
        if root is not None:
            info = os.fstat(root)
            if (
                not stat.S_ISDIR(info.st_mode)
                or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise _unavailable()
            named = os.stat(self.root_name, dir_fd=parent, follow_symlinks=False)
            if _node(named) != _node(os.fstat(root)) or _mount_id(root) != _mount_id(
                parent
            ):
                raise _conflict()
        if lock is not None:
            named = os.stat(LOCK_NAME, dir_fd=root, follow_symlinks=False)
            if _stamp(named) != _stamp(self._file(lock, root, lock=True)):
                raise _conflict()

    @contextmanager
    def _lock(self, root, create):
        descriptor = None
        try:
            flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            try:
                descriptor = os.open(
                    LOCK_NAME,
                    flags | (os.O_RDWR if create else os.O_RDONLY),
                    dir_fd=root,
                )
            except FileNotFoundError:
                if create:
                    try:
                        descriptor = os.open(
                            LOCK_NAME,
                            flags | os.O_RDWR | os.O_CREAT | os.O_EXCL,
                            0o600,
                            dir_fd=root,
                        )
                        os.fchown(descriptor, os.geteuid(), os.getegid())
                        os.fchmod(descriptor, 0o600)
                    except FileExistsError:
                        descriptor = os.open(LOCK_NAME, flags | os.O_RDWR, dir_fd=root)
            if descriptor is None:
                if os.listdir(root):
                    raise _unavailable()
                yield None
                return
            self._file(descriptor, root, lock=True)
            deadline = time.monotonic() + 2
            operation = fcntl.LOCK_EX if create else fcntl.LOCK_SH
            while True:
                try:
                    fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise NoticePreferencesError(
                            "Notice preferences are busy. Retry later.",
                            status_code=409,
                            code="preferences_busy",
                        ) from None
                    time.sleep(0.01)
            names = os.listdir(root)
            if len(names) > 16:
                raise _unavailable()
            for name in names:
                if name not in {
                    LOCK_NAME,
                    self.state_name,
                } and not _TEMPORARY.fullmatch(name):
                    raise _unavailable()
                child = os.open(name, flags | os.O_RDONLY, dir_fd=root)
                try:
                    self._file(child, root, lock=name == LOCK_NAME)
                finally:
                    os.close(child)
            yield descriptor
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _read(self, root):
        try:
            descriptor = os.open(
                self.state_name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=root,
            )
        except FileNotFoundError:
            return None, None
        try:
            before = self._file(descriptor, root)
            with os.fdopen(os.dup(descriptor), "rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
            named = os.stat(self.state_name, dir_fd=root, follow_symlinks=False)
            if (
                len(raw) != before.st_size
                or _stamp(before) != _stamp(os.fstat(descriptor))
                or _stamp(before) != _stamp(named)
            ):
                raise _conflict()
            try:
                value = json.loads(
                    raw.decode("utf-8"),
                    object_pairs_hook=_unique_object,
                    parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
                )
                self._validate_state(value)
            except (NoticePreferencesError, ValueError, TypeError, RecursionError):
                raise _unavailable() from None
            return value, _stamp(before)
        finally:
            os.close(descriptor)

    def _principal_id(self, principal, state, parent):
        context = (
            state["installation_id"]
            if state
            else [
                self.context_nonce,
                str(self.config_path),
                os.fstat(parent).st_dev,
                os.fstat(parent).st_ino,
            ]
        )
        return _digest([self.namespace, context, principal.scope, principal.key])

    def _snapshot(self, principal, state, parent, now):
        if (
            state
            and state["principals"].get(principal.key, {}).get("scope", principal.scope)
            != principal.scope
        ):
            raise _unavailable()
        records = (
            []
            if not state
            else state["principals"].get(principal.key, {}).get("records", [])
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "installation_id": state["installation_id"] if state else None,
            "principal_scope": principal.scope,
            "principal_id": self._principal_id(principal, state, parent),
            "server_time": now,
            "revision": state["revision"] if state else 0,
            "records": [
                {
                    key: copy.deepcopy(value)
                    for key, value in record.items()
                    if key != "snooze_duration_seconds"
                }
                for record in sorted(
                    records, key=lambda row: (row["kind"], row["subject"])
                )
            ],
        }

    def _now(self):
        now = int(self.clock())
        if not _integer(now) or now < 1:
            raise _unavailable()
        return now

    def get(self, principal):
        try:
            with self._directory(False) as (parent, root):
                if root is None:
                    return self._snapshot(principal, None, parent, self._now())
                with self._lock(root, False) as lock:
                    state = self._read(root)[0] if lock is not None else None
                    self._binding(parent, root, lock)
                    return self._snapshot(principal, state, parent, self._now())
        except NoticePreferencesError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise _unavailable() from None

    def _expected(self, principal, state, parent, installation_id, principal_id):
        current_id = state["installation_id"] if state else None
        if (
            current_id != installation_id
            or self._principal_id(principal, state, parent) != principal_id
        ):
            raise _conflict()

    def _write(self, parent, root, lock, state, expected):
        raw = json.dumps(
            state, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(raw) > MAX_FILE_BYTES:
            raise NoticePreferencesError(
                "Notice preference storage is full. Restore obsolete presentation records before adding more.",
                status_code=409,
                code="preferences_capacity",
            )
        temporary = f".state-{secrets.token_hex(16)}.tmp"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=root,
        )
        try:
            os.fchown(descriptor, os.geteuid(), os.getegid())
            os.fchmod(descriptor, 0o600)
            with os.fdopen(os.dup(descriptor), "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            self._binding(parent, root, lock)
            try:
                current = _stamp(
                    os.stat(self.state_name, dir_fd=root, follow_symlinks=False)
                )
            except FileNotFoundError:
                current = None
            if current != expected or _stamp(
                os.stat(temporary, dir_fd=root, follow_symlinks=False)
            ) != _stamp(self._file(descriptor, root)):
                raise _conflict()
            os.replace(temporary, self.state_name, src_dir_fd=root, dst_dir_fd=root)
            if _stamp(
                os.stat(self.state_name, dir_fd=root, follow_symlinks=False)
            ) != _stamp(os.fstat(descriptor)):
                raise _conflict()
            self._binding(parent, root, lock)
            os.fsync(root)
        finally:
            try:
                named = os.stat(temporary, dir_fd=root, follow_symlinks=False)
                if (named.st_dev, named.st_ino) == (
                    os.fstat(descriptor).st_dev,
                    os.fstat(descriptor).st_ino,
                ):
                    os.unlink(temporary, dir_fd=root)
            except FileNotFoundError:
                pass
            os.close(descriptor)

    def _validate_state(self, value):
        _validate_state(value, self.kind_limits)

    def _validate_updates(self, updates):
        return validate_updates(updates, self.kind_limits)

    def _prepare_records(self, records, updates):
        return records

    def patch(
        self, principal, updates, *, expected_installation_id, expected_principal_id
    ):
        updates = self._validate_updates(updates)
        if expected_installation_id is not None:
            try:
                valid = (
                    isinstance(expected_installation_id, str)
                    and str(uuid.UUID(expected_installation_id))
                    == expected_installation_id
                )
            except (ValueError, TypeError, AttributeError):
                valid = False
            if not valid:
                raise NoticePreferencesError("The installation binding is invalid.")
        if not isinstance(expected_principal_id, str) or not _HASH.fullmatch(
            expected_principal_id
        ):
            raise NoticePreferencesError("The principal binding is invalid.")
        try:
            # Reject stale controller/account bindings before creating any files.
            snapshot = self.get(principal)
            if (
                snapshot["installation_id"] != expected_installation_id
                or snapshot["principal_id"] != expected_principal_id
            ):
                raise _conflict()
            with self.persistence_work(), self._directory(True) as (parent, root):
                with self._lock(root, True) as lock:
                    state, expected = self._read(root)
                    self._binding(parent, root, lock)
                    self._expected(
                        principal,
                        state,
                        parent,
                        expected_installation_id,
                        expected_principal_id,
                    )
                    new = state is None
                    state = (
                        copy.deepcopy(state)
                        if state
                        else {
                            "schema_version": SCHEMA_VERSION,
                            "installation_id": str(uuid.uuid4()),
                            "revision": 0,
                            "principals": {},
                        }
                    )
                    before = copy.deepcopy(state)
                    entries = state["principals"].setdefault(
                        principal.key, {"scope": principal.scope, "records": []}
                    )
                    if entries["scope"] != principal.scope:
                        raise _unavailable()
                    now = self._now()
                    records = {
                        (row["kind"], row["subject"]): row for row in entries["records"]
                    }
                    records = self._prepare_records(records, updates)
                    for update in updates:
                        identity = (update["kind"], update["subject"])
                        if update["action"] in {"restore", "forget"}:
                            records.pop(identity, None)
                            continue
                        record = records.setdefault(
                            identity,
                            {
                                "kind": identity[0],
                                "subject": identity[1],
                                "dismissed": False,
                                "snoozed_until": 0,
                                "seen_at": 0,
                                "updated_at": now,
                            },
                        )
                        previous = copy.deepcopy(record)
                        action = update["action"]
                        if action == "dismiss":
                            record["dismissed"] = True
                        elif action == "seen" and not record["seen_at"]:
                            record["seen_at"] = now
                        elif action == "position":
                            record["value"] = copy.deepcopy(update["value"])
                        elif action == "snooze" and not (
                            record["snoozed_until"] > now
                            and record.get("snooze_duration_seconds")
                            == update["duration_seconds"]
                        ):
                            record["snoozed_until"] = now + update["duration_seconds"]
                            record["snooze_duration_seconds"] = update[
                                "duration_seconds"
                            ]
                        if record != previous:
                            record["updated_at"] = now
                    entries["records"] = list(records.values())
                    if not entries["records"]:
                        state["principals"].pop(principal.key, None)
                    try:
                        self._validate_state(state)
                    except (NoticePreferencesError, ValueError, TypeError):
                        raise NoticePreferencesError(
                            "Notice preference storage is full. Restore obsolete presentation records before adding more.",
                            status_code=409,
                            code="preferences_capacity",
                        ) from None
                    if new or state != before:
                        if state["revision"] == _MAX_INTEGER:
                            raise _unavailable()
                        state["revision"] += 1
                        self._write(parent, root, lock, state, expected)
                    return self._snapshot(principal, state, parent, now)
        except NoticePreferencesError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise _unavailable() from None


@contextmanager
def _reopened(opener):
    descriptor = opener()
    try:
        yield descriptor
    finally:
        os.close(descriptor)
