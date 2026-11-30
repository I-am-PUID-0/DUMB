"""Publish a verified native runtime without rolling an upgraded database back.

Release policy and lifecycle admission belong to the updater. The caller owns
the staged artifact context and callbacks must raise when their operation fails.
Once launch is authorized, even an unsuccessful start can have migrated SQLite
or PostgreSQL. That boundary is durable and never triggers binary-only rollback.
"""

from contextlib import contextmanager
from contextvars import ContextVar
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

from utils.infinidysk_v2_runtime import MARKER, MAX_BINARY, runtime_dir
from utils.infinidysk_v2_releases import compare_releases, release_tag
from utils.infinidysk_v2_space_control import identity, rename_exclusive
from utils.private_files import read_private_text
from utils.infinidysk_release_controls import selected_release

_FORMAT = "native-runtime-update-v1"
_ARTIFACT = "official-v2-release-v1"
_UPDATE_OWNER = ContextVar("infinidysk_native_update_owner", default=None)
_TERMINAL = {"completed", "restored"}
_STATES = _TERMINAL | {"active", "recovery_required"}
_METADATA = {
    "format",
    "release",
    "commit",
    "architecture",
    "archive_sha256",
    "binary_sha256",
}
_RECOVERY = (
    "The native runtime update requires recovery. Keep the current data and both "
    "runtime directories. Do not start the previous binary against a database "
    "the replacement may have upgraded. Review the retained update journal."
)


class NativeUpdateError(ValueError):
    """A prelaunch update failed; the previous runtime was verified restored."""

    def __init__(self, message, *, receipt=None, stage="preflight"):
        super().__init__(message)
        self.receipt = copy.deepcopy(receipt or {})
        self.stage = stage
        self.launched = self.receipt.get("launched") is True
        self.recovery_required = False


class NativeUpdatePreflightError(NativeUpdateError):
    """Journal admission failed before any process or runtime callback ran."""


class NativeUpdateRecoveryRequired(NativeUpdateError):
    """Runtime/database compatibility is uncertain; preserve all update evidence."""

    def __init__(self, message=_RECOVERY, **kwargs):
        super().__init__(message, **kwargs)
        self.recovery_required = True


def _direct(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise NativeUpdateError("Native update paths must be dedicated absolute paths.")
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise NativeUpdateError("Native update paths cannot follow symbolic links.")
    return path


def _directory(path):
    value = identity(_direct(path))
    if value is None or value["mode"] != stat.S_IFDIR:
        raise NativeUpdateError("A native update directory is unavailable.")
    return value


def _same(path, expected):
    if identity(_direct(path)) != expected:
        raise NativeUpdateError("A native update directory changed; it was retained.")


def _metadata(value):
    if (
        not isinstance(value, dict)
        or set(value) != _METADATA
        or value.get("format") != _ARTIFACT
        or value.get("architecture") not in {"x64", "arm64"}
        or not isinstance(value.get("release"), str)
        or release_tag(value["release"]) != value["release"]
        or any(
            not isinstance(value.get(key), str) or not re.fullmatch(pattern, value[key])
            for key, pattern in (
                ("commit", r"[0-9a-f]{40}"),
                ("archive_sha256", r"[0-9a-f]{64}"),
                ("binary_sha256", r"[0-9a-f]{64}"),
            )
        )
    ):
        raise NativeUpdateError("The verified native release metadata is invalid.")
    return copy.deepcopy(value)


def _service_fingerprint(service, *, version=2):
    excluded = {"v2_release_version"}
    if version == 2:
        excluded.update({"release_version", "release_version_enabled"})
    scope = {key: value for key, value in service.items() if key not in excluded}
    return hashlib.sha256(
        json.dumps(
            scope, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def _service_matches(service, record):
    return (
        _service_fingerprint(
            service, version=record.get("service_fingerprint_version", 1)
        )
        == record["service_fingerprint"]
    )


def _selector(value):
    return "latest" if not value or value == "latest" else release_tag(value)


def _read(path, maximum):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > maximum
        ):
            raise NativeUpdateError("A staged native runtime file is unsafe.")
        data = handle.read(maximum + 1)
        after = os.fstat(handle.fileno())
        named = path.lstat()
        stamp = lambda value: (
            value.st_dev,
            value.st_ino,
            value.st_mode,
            value.st_nlink,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )
        if (
            len(data) > maximum
            or stamp(before) != stamp(after)
            or stamp(before) != stamp(named)
        ):
            raise NativeUpdateError(
                "A staged native runtime file changed during verification."
            )
        return data


def _artifact(path, metadata, expected):
    _same(path, expected)
    if {item.name for item in path.iterdir()} != {
        "infinidysk",
        "LICENSE",
        "version.txt",
        "commit.txt",
        MARKER,
    }:
        raise NativeUpdateError("The staged native runtime contains unexpected files.")
    _read(path / "LICENSE", 2 * 1024 * 1024)
    if (
        json.loads(_read(path / MARKER, 8192)) != metadata
        or _read(path / "version.txt", 256).decode().strip().removeprefix("v")
        != metadata["release"].removeprefix("v")
        or _read(path / "commit.txt", 256).decode().strip() != metadata["commit"]
        or hashlib.sha256(_read(path / "infinidysk", MAX_BINARY)).hexdigest()
        != metadata["binary_sha256"]
        or not (path.joinpath("infinidysk").stat().st_mode & 0o111)
    ):
        raise NativeUpdateError(
            "The staged native runtime no longer matches its verified release."
        )
    _same(path, expected)


def _bindings(path):
    return {
        name: hashlib.sha256(_read(path / name, maximum)).hexdigest()
        for name, maximum in (
            ("infinidysk", MAX_BINARY),
            (MARKER, 8192),
            ("version.txt", 256),
            ("commit.txt", 256),
            ("LICENSE", 2 * 1024 * 1024),
        )
    }


def _journal_path(service, journal_root):
    root = _direct(journal_root)
    runtime = _direct(runtime_dir(service))
    if root == runtime or runtime in root.parents:
        raise NativeUpdateError(
            "Native update journals must be outside the replaced runtime."
        )
    key = hashlib.sha256(os.fsencode(runtime)).hexdigest()[:24]
    return root / f"native-runtime-{key}.json"


def _load(path, runtime):
    record = json.loads(read_private_text(path, max_bytes=32768))
    if (
        not isinstance(record, dict)
        or record.get("format") != _FORMAT
        or record.get("runtime") != str(runtime)
        or record.get("state") not in _STATES
        or type(record.get("launched")) is not bool
        or type(record.get("was_running")) is not bool
        or (record.get("state") == "restored" and record["launched"])
        or (record.get("state") == "completed" and not record["launched"])
        or not isinstance(record.get("id"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["id"])
        or record.get("previous_runtime")
        != str(runtime.parent / f".{runtime.name}.dumb-previous-{record['id']}")
        or not isinstance(record.get("stage"), str)
        or not re.fullmatch(r"[a-z_]{1,64}", record["stage"])
        or not isinstance(record.get("service_fingerprint"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["service_fingerprint"])
        or type(record.get("service_fingerprint_version", 1)) is not int
        or record.get("service_fingerprint_version", 1) not in {1, 2}
    ):
        raise NativeUpdateRecoveryRequired()
    for key in ("previous_identity", "candidate_identity"):
        value = record.get(key)
        if (
            not isinstance(value, dict)
            or set(value) != {"device", "inode", "mode"}
            or any(type(number) is not int or number < 0 for number in value.values())
            or value["mode"] != stat.S_IFDIR
        ):
            raise NativeUpdateRecoveryRequired()
    bindings = record.get("previous_bindings")
    if (
        not isinstance(bindings, dict)
        or set(bindings)
        != {"infinidysk", MARKER, "version.txt", "commit.txt", "LICENSE"}
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
            for value in bindings.values()
        )
    ):
        raise NativeUpdateRecoveryRequired()
    _metadata(record.get("release_metadata"))
    for key in ("original_selector", "target_selector"):
        if (
            not isinstance(record.get(key), str)
            or _selector(record[key]) != record[key]
        ):
            raise NativeUpdateRecoveryRequired()
    if record["target_selector"] not in {
        "latest",
        record["release_metadata"]["release"],
    }:
        raise NativeUpdateRecoveryRequired()
    return record


def native_update_state(service, journal_root):
    """Bounded status only; no observation may clear an interrupted update."""
    try:
        path = _journal_path(service, journal_root)
        record = _load(path, runtime_dir(service))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError):
        return {
            "state": "recovery_required",
            "recovery_required": True,
            "message": _RECOVERY,
        }
    blocked = record["state"] not in _TERMINAL
    return {
        "id": record["id"],
        "state": record["state"],
        "stage": record["stage"],
        "release": record["release_metadata"]["release"],
        "launched": record["launched"],
        "was_running": record["was_running"],
        "target_selector": record["target_selector"],
        "recovery_required": blocked,
        "previous_runtime_retained": record["state"] != "restored",
        "message": (
            _RECOVERY if blocked else "Native runtime update evidence is retained."
        ),
    }


def _installed_metadata(service, journal_root, data_root, record):
    from utils.infinidysk_v2_installed_release import read_installed_release

    metadata = read_installed_release(service, journal_root, data_root=data_root)
    if metadata and record:
        if (
            record["state"] == "completed" and metadata != record["release_metadata"]
        ) or (
            record["state"] == "restored"
            and metadata["binary_sha256"] != record["previous_bindings"]["infinidysk"]
        ):
            raise NativeUpdateRecoveryRequired()
    return metadata


def _accepted_artifact(service, runtime, metadata):
    from utils.infinidysk_v2_installed_release import _verify_artifact

    _verify_artifact(service, runtime, metadata)


def validate_native_update_launch(service, journal_root, *, data_root="/data"):
    """Keep ordinary starts inside the last accepted runtime/database boundary.

    The private owner context belongs only to explicit update lifecycle callbacks.
    A controller restart, scheduler or unrelated thread cannot inherit it. No
    journal preserves the existing initial-install and pinned-import behavior.
    """
    record = None
    try:
        runtime = _direct(runtime_dir(service))
        try:
            record = _load(_journal_path(service, journal_root), runtime)
        except FileNotFoundError:
            record = None
        if record is None:
            accepted = _installed_metadata(service, journal_root, data_root, None)
            if accepted is not None:
                _accepted_artifact(service, runtime, accepted)
            return True
        state = record["state"]
        owner = _UPDATE_OWNER.get()
        if state == "restored":
            accepted = _installed_metadata(service, journal_root, data_root, record)
            if accepted is None:
                _same(runtime, record["previous_identity"])
            else:
                _accepted_artifact(service, runtime, accepted)
            bindings = _bindings(runtime)
            if bindings != record["previous_bindings"]:
                if accepted is None or any(
                    bindings[name] != expected
                    for name, expected in record["previous_bindings"].items()
                    if name != MARKER
                ):
                    raise NativeUpdateRecoveryRequired()
                # A rebuilt qualified beta6 artifact has a full official marker
                # instead of the original migration's formatless marker. Only
                # accepted metadata may explain that one changed file.
                _artifact(runtime, accepted, _directory(runtime))
        elif state == "completed":
            # The persistent journal may outlive a container's /opt inode.
            # Identical accepted bytes/metadata remain safe after a runtime
            # restore; a different release cannot inherit this authority.
            accepted = _installed_metadata(service, journal_root, data_root, record)
            _accepted_artifact(service, runtime, accepted or record["release_metadata"])
        elif (
            owner is not None
            and owner["active"] is True
            and owner["runtime"] == str(runtime)
            and owner["id"] == record["id"]
            and _service_matches(service, record)
        ):
            _artifact(runtime, record["release_metadata"], record["candidate_identity"])
        else:
            raise NativeUpdateRecoveryRequired()
        return True
    except (OSError, ValueError, TypeError):
        raise NativeUpdateRecoveryRequired(
            receipt=record,
            stage=record["stage"] if record else "launch_guard",
        ) from None


def native_runtime_restore_metadata(service, journal_root, *, data_root="/data"):
    """Read the exact accepted release for a missing container runtime.

    This grants no release change, database move or recovery bypass. Completed
    receipts can outlive /opt. New installed records bind the explicit native
    data path; legacy completed receipts retain their exact accepted release
    independently of later service settings. Unfinished updates always win.
    """
    record = None
    try:
        runtime = _direct(runtime_dir(service))
        try:
            record = _load(_journal_path(service, journal_root), runtime)
        except FileNotFoundError:
            record = None
        if record and record["state"] not in _TERMINAL:
            raise NativeUpdateRecoveryRequired()
        accepted = _installed_metadata(service, journal_root, data_root, record)
        if accepted is not None:
            return accepted
        if record is None:
            return None
        if record["state"] != "completed":
            raise NativeUpdateRecoveryRequired()
        return copy.deepcopy(record["release_metadata"])
    except (OSError, ValueError, TypeError):
        raise NativeUpdateRecoveryRequired(
            receipt=record, stage=record["stage"] if record else "runtime_restore"
        ) from None


# Compatibility name used by the updater's coordinated artifact adapter.
accepted_native_runtime_metadata = native_runtime_restore_metadata


def _journal_stamp(value):
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_uid,
        value.st_gid,
    )


def _journal_file_stamp(value):
    return _journal_stamp(value) + (
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _private_journal_root(root):
    _direct(root)
    value = root.lstat()
    parent_owner = root.parent.stat().st_uid
    if (
        not stat.S_ISDIR(value.st_mode)
        or value.st_uid not in {os.geteuid(), parent_owner}
        or stat.S_IMODE(value.st_mode) & 0o077
    ):
        raise NativeUpdateRecoveryRequired(
            "The native update journal directory is not private to its controller or owning service."
        )
    return value, parent_owner


class _JournalGuard:
    """Bind private journal writes to the directory and lock actually admitted."""

    def __init__(self, root, root_fd, owner, parent_owner, descriptor, lock_name):
        self.root = root
        self.root_fd = root_fd
        self.owner = (owner.st_uid, owner.st_gid)
        self.parent_owner = parent_owner
        self.root_stamp = _journal_stamp(owner)
        self.descriptor = descriptor
        self.lock_name = lock_name
        self.lock_stamp = _journal_stamp(os.fstat(descriptor))

    def verify(self):
        try:
            owner, parent_owner = _private_journal_root(self.root)
            locked = os.fstat(self.descriptor)
            named = os.stat(self.lock_name, dir_fd=self.root_fd, follow_symlinks=False)
            if (
                parent_owner != self.parent_owner
                or _journal_stamp(owner) != self.root_stamp
                or _journal_stamp(os.fstat(self.root_fd)) != self.root_stamp
                or _journal_stamp(locked) != self.lock_stamp
                or _journal_stamp(named) != self.lock_stamp
                or locked.st_nlink != 1
                or named.st_nlink != 1
            ):
                raise NativeUpdateRecoveryRequired()
        except (OSError, ValueError, TypeError):
            raise NativeUpdateRecoveryRequired(
                "The private native update journal directory or lock changed."
            ) from None

    def write(self, name, content, *, exclusive=False):
        self.verify()
        owner = self.owner
        previous = None
        if not exclusive:
            try:
                existing = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if (
                    not stat.S_ISREG(existing.st_mode)
                    or existing.st_nlink != 1
                    or existing.st_uid not in {os.geteuid(), owner[0]}
                    or stat.S_IMODE(existing.st_mode) & 0o077
                ):
                    raise NativeUpdateRecoveryRequired()
                owner = (existing.st_uid, existing.st_gid)
                previous = _journal_file_stamp(existing)
        temporary = name if exclusive else f".{name}.{secrets.token_hex(16)}.tmp"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=self.root_fd,
        )
        try:
            os.fchmod(descriptor, 0o600)
            if os.geteuid() == 0:
                os.fchown(descriptor, *owner)
            with os.fdopen(descriptor, "w") as handle:
                descriptor = -1
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            self.verify()
            if not exclusive:
                try:
                    current = _journal_file_stamp(
                        os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
                    )
                except FileNotFoundError:
                    current = None
                if current != previous:
                    raise NativeUpdateRecoveryRequired(
                        "The native update journal changed before its next stage was saved."
                    )
                os.replace(
                    temporary, name, src_dir_fd=self.root_fd, dst_dir_fd=self.root_fd
                )
            self.verify()
            os.fsync(self.root_fd)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if not exclusive:
                try:
                    os.unlink(temporary, dir_fd=self.root_fd)
                except FileNotFoundError:
                    pass


@contextmanager
def _journal_lock(path):
    root_fd = descriptor = None
    try:
        try:
            root = _direct(path.parent)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            owner, parent_owner = _private_journal_root(root)
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if _journal_stamp(os.fstat(root_fd)) != _journal_stamp(owner):
                raise NativeUpdateRecoveryRequired()
            name = path.with_suffix(".lock").name
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            try:
                descriptor = os.open(
                    name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=root_fd
                )
            except FileExistsError:
                descriptor = os.open(name, flags, dir_fd=root_fd)
            else:
                if os.geteuid() == 0:
                    os.fchown(descriptor, owner.st_uid, owner.st_gid)
            locked = os.fstat(descriptor)
            if (
                not stat.S_ISREG(locked.st_mode)
                or locked.st_nlink != 1
                or locked.st_uid not in {os.geteuid(), owner.st_uid}
                or stat.S_IMODE(locked.st_mode) & 0o077
            ):
                raise NativeUpdateRecoveryRequired()
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise NativeUpdatePreflightError(
                    "Another native runtime update owns its journal."
                ) from None
            guard = _JournalGuard(root, root_fd, owner, parent_owner, descriptor, name)
            guard.verify()
        except (OSError, ValueError, TypeError) as error:
            raise NativeUpdatePreflightError(
                str(error)
                if isinstance(error, NativeUpdateError)
                else "Native update journal admission could not be verified."
            ) from None
        try:
            yield guard
        finally:
            guard.verify()
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if root_fd is not None:
            os.close(root_fd)


def _call(callback, *args):
    result = callback(*args)
    if result is False or (
        isinstance(result, tuple) and result and result[0] in (False, None)
    ):
        raise NativeUpdateError("A native update lifecycle operation did not succeed.")
    return result


def _owned_callback(record, callback, *args):
    # Child async contexts can outlive their creator. Share a revocable scope,
    # rather than a permanent tuple that a copied ContextVar could retain.
    owner = {"runtime": record["runtime"], "id": record["id"], "active": True}
    token = _UPDATE_OWNER.set(owner)
    try:
        return _call(callback, *args)
    finally:
        owner["active"] = False
        _UPDATE_OWNER.reset(token)


def _archive_journal(path, record, journal_identity):
    """Keep prior terminal receipts when a later update takes the current slot."""
    history = path.parent / f"{path.stem}-{record['id']}.history"
    encoded = json.dumps(record, sort_keys=True)
    journal_identity.verify()
    if history.exists() or history.is_symlink():
        if read_private_text(history, max_bytes=32768) != encoded:
            raise NativeUpdateRecoveryRequired()
        journal_identity.verify()
        return
    journal_identity.write(history.name, encoded, exclusive=True)


def _save_record(path, record, journal_identity, stage, *, state="active"):
    journal_identity.verify()
    record.update(stage=stage, state=state, updated_at=int(time.time()))
    journal_identity.write(path.name, json.dumps(record, sort_keys=True))


def _restore(
    runtime,
    candidate,
    previous,
    old_identity,
    new_identity,
    parent_identity,
    staging_identity,
):
    if identity(runtime) == old_identity:
        if identity(previous) is not None:
            raise NativeUpdateRecoveryRequired()
        return
    if identity(previous) != old_identity:
        raise NativeUpdateRecoveryRequired()
    if identity(runtime) == new_identity:
        rename_exclusive(
            runtime, candidate, new_identity, parent_identity, staging_identity
        )
    elif identity(runtime) is not None:
        raise NativeUpdateRecoveryRequired()
    rename_exclusive(previous, runtime, old_identity, parent_identity, parent_identity)
    _same(runtime, old_identity)


def perform_native_update(
    service,
    staged_directory,
    release_metadata,
    *,
    journal_root,
    stop_current,
    prepare_launch,
    start_candidate,
    wait_ready,
    save_selection,
    verify_admission=None,
    retire_rollback=None,
    was_running=True,
    target_selector=None,
    data_root="/data",
):
    """Publish one staged runtime; callbacks own process/provider policy.

    A prelaunch failure restores only exact owned runtime paths and never starts
    a process. The caller may restart its verified previous runtime then. After
    launch authorization, all failures require recovery and retain both runtimes;
    starting an older binary on potentially upgraded data is never attempted.
    """
    runtime = _direct(runtime_dir(service))
    path = _journal_path(service, journal_root)
    verify_admission = verify_admission or (lambda: None)
    with _journal_lock(path) as journal_identity:
        try:
            previous_record = _load(path, runtime)
        except FileNotFoundError:
            previous_record = None
        except (OSError, ValueError, TypeError):
            raise NativeUpdateRecoveryRequired() from None
        if previous_record and previous_record["state"] not in _TERMINAL:
            raise NativeUpdateRecoveryRequired(
                receipt=previous_record, stage=previous_record["stage"]
            )
        try:
            accepted = _installed_metadata(
                service, journal_root, data_root, previous_record
            )
            if (
                accepted is None
                and previous_record
                and previous_record["state"] == "completed"
            ):
                accepted = previous_record["release_metadata"]
            if accepted is not None:
                _accepted_artifact(service, runtime, accepted)
        except (OSError, ValueError, TypeError):
            raise NativeUpdateRecoveryRequired() from None
        record = {}
        try:
            if type(was_running) is not bool:
                raise NativeUpdateError(
                    "Native update running state must be verified before publication."
                )
            _call(verify_admission)
            metadata = _metadata(release_metadata)
            if (
                accepted is not None
                and compare_releases(metadata["release"], accepted["release"]) <= 0
            ):
                raise NativeUpdateError(
                    "A native update requires a newer verified release; the accepted program was preserved."
                )
            original_selector = _selector(selected_release(service))
            selected = _selector(target_selector or metadata["release"])
            if selected not in {"latest", metadata["release"]}:
                raise NativeUpdateError(
                    "The native update selector differs from its verified release."
                )
            candidate = _direct(staged_directory)
            if (
                candidate == runtime
                or runtime in candidate.parents
                or candidate in runtime.parents
            ):
                raise NativeUpdateError(
                    "The staged native runtime overlaps the current runtime."
                )
            old_identity, new_identity = _directory(runtime), _directory(candidate)
            parent_identity, staging_identity = _directory(runtime.parent), _directory(
                candidate.parent
            )
            if old_identity["device"] != new_identity["device"] or os.path.ismount(
                runtime
            ):
                raise NativeUpdateError(
                    "Native runtime publication requires one local filesystem and a dedicated directory."
                )
            _artifact(candidate, metadata, new_identity)
            old_bindings = _bindings(runtime)
            if previous_record:
                _archive_journal(path, previous_record, journal_identity)
            identifier = secrets.token_hex(16)
            previous = runtime.parent / f".{runtime.name}.dumb-previous-{identifier}"
            record = {
                "format": _FORMAT,
                "id": identifier,
                "state": "active",
                "stage": "prepared",
                "runtime": str(runtime),
                "previous_runtime": str(previous),
                "previous_identity": old_identity,
                "previous_bindings": old_bindings,
                "candidate_identity": new_identity,
                "release_metadata": metadata,
                "service_fingerprint": _service_fingerprint(service),
                "service_fingerprint_version": 2,
                "original_selector": original_selector,
                "target_selector": selected,
                "launched": False,
                "was_running": was_running,
                "created_at": int(time.time()),
            }

            def save(stage, *, state="active"):
                _save_record(path, record, journal_identity, stage, state=state)

            save("prepared")
        except NativeUpdateError:
            raise
        except (OSError, ValueError, TypeError):
            raise NativeUpdateError(
                "The verified native runtime update could not be prepared."
            ) from None
        try:
            save("stop_current")
            _call(stop_current)
            _call(verify_admission)
            _same(runtime, old_identity)
            if _bindings(runtime) != old_bindings:
                raise NativeUpdateError(
                    "The previous native runtime changed before publication."
                )
            _artifact(candidate, metadata, new_identity)
            save("retain_previous")
            rename_exclusive(
                runtime, previous, old_identity, parent_identity, parent_identity
            )
            save("publish_candidate")
            rename_exclusive(
                candidate, runtime, new_identity, staging_identity, parent_identity
            )
            save("prepare_launch")
            _owned_callback(record, prepare_launch)
            _artifact(runtime, metadata, new_identity)
            _call(verify_admission)
            if retire_rollback is not None:
                _call(retire_rollback, copy.deepcopy(record))
            # Write-ahead boundary: a callback that raises may still have started
            # a process that applies native database migrations immediately.
            record["launched"] = True
            save("launch_authorized")
            _owned_callback(record, start_candidate)
            save("wait_ready")
            _owned_callback(record, wait_ready)
            _artifact(runtime, metadata, new_identity)
            save("save_selection")
            _call(save_selection, copy.deepcopy(metadata))
            save("save_installed_release")
            from utils.infinidysk_v2_installed_release import record_installed_release

            record_installed_release(
                service,
                metadata,
                journal_root,
                data_root=data_root,
                origin="runtime_update",
            )
            save("completed", state="completed")
            return copy.deepcopy(record)
        except BaseException as error:
            stage = record["stage"]
            recovery = record["launched"]
            if not recovery:
                try:
                    _restore(
                        runtime,
                        candidate,
                        previous,
                        old_identity,
                        new_identity,
                        parent_identity,
                        staging_identity,
                    )
                    if _bindings(runtime) != old_bindings:
                        raise NativeUpdateRecoveryRequired()
                    save(stage, state="restored")
                except BaseException:
                    recovery = True
            if recovery:
                try:
                    save(stage, state="recovery_required")
                except (OSError, ValueError):
                    # The earlier write-ahead journal remains a blocker even if
                    # storage fails while recording the final recovery state.
                    pass
            if not isinstance(error, Exception):
                raise
            if recovery:
                raise NativeUpdateRecoveryRequired(
                    receipt=record, stage=stage
                ) from error
            raise NativeUpdateError(
                "The native update stopped before launch. The previous runtime was restored; no older binary was started automatically.",
                receipt=record,
                stage=stage,
            ) from error


def resume_native_update(
    service,
    *,
    journal_root,
    prepare_launch,
    start_candidate,
    wait_ready,
    save_selection,
    verify_admission=None,
    data_root="/data",
):
    """Explicitly retry only the retained replacement, never an older binary.

    Only an already published, launch-authorized replacement is eligible. Its
    exact directory, marker and full binary hashes must still match. Interrupted
    prelaunch renames and changed evidence remain held for private review.
    """
    runtime = _direct(runtime_dir(service))
    path = _journal_path(service, journal_root)
    verify_admission = verify_admission or (lambda: None)
    with _journal_lock(path) as journal_identity:
        try:
            record = _load(path, runtime)
        except (OSError, ValueError, TypeError):
            raise NativeUpdateRecoveryRequired() from None
        if (
            record["state"] not in {"active", "recovery_required"}
            or not record["launched"]
        ):
            raise NativeUpdateRecoveryRequired(receipt=record, stage=record["stage"])
        metadata = record["release_metadata"]
        previous = _direct(record["previous_runtime"])
        try:
            if not _service_matches(service, record):
                raise NativeUpdateRecoveryRequired()
            if _selector(selected_release(service)) not in {
                record["original_selector"],
                record["target_selector"],
            }:
                raise NativeUpdateRecoveryRequired()
            _call(verify_admission)
            _same(previous, record["previous_identity"])
            if _bindings(previous) != record["previous_bindings"]:
                raise NativeUpdateRecoveryRequired()
            _artifact(runtime, metadata, record["candidate_identity"])
            _save_record(path, record, journal_identity, "resume_prepare")
            _owned_callback(record, prepare_launch)
            _artifact(runtime, metadata, record["candidate_identity"])
            _call(verify_admission)
            _save_record(path, record, journal_identity, "resume_launch_authorized")
            _owned_callback(record, start_candidate)
            _save_record(path, record, journal_identity, "resume_wait_ready")
            _owned_callback(record, wait_ready)
            _artifact(runtime, metadata, record["candidate_identity"])
            _save_record(path, record, journal_identity, "resume_save_selection")
            _call(save_selection, copy.deepcopy(metadata))
            _save_record(
                path, record, journal_identity, "resume_save_installed_release"
            )
            from utils.infinidysk_v2_installed_release import record_installed_release

            record_installed_release(
                service,
                metadata,
                journal_root,
                data_root=data_root,
                origin="runtime_update",
            )
            _save_record(path, record, journal_identity, "completed", state="completed")
            return copy.deepcopy(record)
        except BaseException as error:
            stage = record["stage"]
            try:
                _save_record(
                    path, record, journal_identity, stage, state="recovery_required"
                )
            except (OSError, ValueError):
                pass
            if not isinstance(error, Exception):
                raise
            raise NativeUpdateRecoveryRequired(receipt=record, stage=stage) from error
