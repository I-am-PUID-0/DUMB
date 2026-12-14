"""Startup-only repair of known InfiniDysk controller metadata, never backups."""

import json
import os
from pathlib import Path
import re
import stat

MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_RECORDS = 2048
MAX_TOTAL_BYTES = 64 * 1024 * 1024
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def _mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise ValueError("Mount identity is unavailable.")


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


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate migration metadata field.")
        result[key] = value
    return result


def _native_record(raw, kind, name):
    def invalid_constant(_):
        raise ValueError("Invalid migration metadata constant.")

    value = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=invalid_constant,
    )
    if not isinstance(value, dict):
        raise ValueError("Migration metadata must be a native object.")
    if kind == "jobs":
        plan = value.get("plan")
        valid = (
            type(value.get("protocol")) is int
            and value["protocol"] == 1
            and value.get("job_type") == "infinidysk_v1_to_v2"
            and value.get("job_id") == name[:-5]
            and value.get("mode") in {"rehearsal", "prepare", "cutover"}
            and isinstance(value.get("status"), str)
            and re.fullmatch(r"[a-z_]{1,64}", value["status"]) is not None
            and isinstance(plan, dict)
            and plan.get("job_type") == "infinidysk_v1_to_v2"
            and type(plan.get("protocol")) is int
            and plan["protocol"] == 1
            and isinstance(value.get("plan_fingerprint"), str)
            and re.fullmatch(r"[a-f0-9]{64}", value["plan_fingerprint"]) is not None
        )
    elif kind == "previews":
        plan = value.get("plan")
        valid = (
            isinstance(plan, dict)
            and type(plan.get("protocol")) is int
            and plan["protocol"] == 1
            and plan.get("job_type") == "infinidysk_v1_to_v2"
            and type(value.get("expires_at")) is int
            and type(value.get("used_for_start")) is bool
        )
    elif kind == "cleanup-previews":
        preview = value.get("preview")
        valid = (
            isinstance(preview, dict)
            and type(preview.get("protocol")) is int
            and preview["protocol"] == 1
            and preview.get("preview_token") == name[:-5]
            and isinstance(value.get("binding"), dict)
            and isinstance(value.get("backup_binding"), str)
        )
    else:
        valid = (
            isinstance(value.get("task_id"), str)
            and re.fullmatch(r"[a-f0-9]{32}", value["task_id"]) is not None
            and value.get("status")
            in {"queued", "running", "completed", "failed", "cancelled"}
            and isinstance(value.get("options"), dict)
            and isinstance(value.get("options_fingerprint"), str)
            and re.fullmatch(r"[a-f0-9]{64}", value["options_fingerprint"]) is not None
        )
    if not valid:
        raise ValueError("Migration metadata does not match its native writer.")


def repair_infinidysk_v2_state(
    config_root, owner_uid, owner_gid, managed_uid, managed_gid
):
    """Restore eligible metadata owners before the first strict migration read.

    Only the controller and currently configured service identities are eligible.
    Complete bounded preflight precedes edits through held, no-follow descriptors.
    Wrappers, backup payloads, cleanup workspaces and queue scratch contents are
    never recursively adopted. Record bytes, permissions and recovery status do
    not change. Runtime/status readers retain their strict controller-UID guard.
    """
    descriptors = []
    rows = []
    wrappers = []
    ancestors = []
    total_bytes = 0

    def open_child(parent, name, flags):
        descriptor = os.open(name, flags, dir_fd=parent)
        descriptors.append(descriptor)
        return descriptor

    def inspect(descriptor, *, private=False, record=False, wrapper=False):
        info = os.fstat(descriptor)
        mode = stat.S_IMODE(info.st_mode)
        if (
            info.st_uid not in {owner_uid, managed_uid}
            or info.st_gid not in {owner_gid, managed_gid}
            or _mount_id(descriptor) != mount_id
            or mode & (0o002 if wrapper else 0o022)
            or (
                mode & 0o7000
                and not (stat.S_ISDIR(info.st_mode) and mode & 0o7000 == 0o2000)
            )
        ):
            raise ValueError("Migration metadata ownership, mount or mode is unsafe.")
        if record:
            if (
                not stat.S_ISREG(info.st_mode)
                or mode != 0o600
                or info.st_nlink != 1
                or not 0 < info.st_size <= MAX_RECORD_BYTES
            ):
                raise ValueError(
                    "Migration metadata record is not private and regular."
                )
        elif not stat.S_ISDIR(info.st_mode) or (private and mode & 0o077):
            raise ValueError("Migration metadata directory is unsafe.")
        return info

    def check_binding(parent, name, descriptor, expected):
        if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(
            expected
        ) or _stamp(os.fstat(descriptor)) != _stamp(expected):
            raise ValueError("Migration metadata namespace binding changed.")
        flags = DIRECTORY_FLAGS if stat.S_ISDIR(expected.st_mode) else FILE_FLAGS
        rebound = os.open(name, flags, dir_fd=parent)
        try:
            if _stamp(os.fstat(rebound)) != _stamp(expected) or _mount_id(
                rebound
            ) != _mount_id(descriptor):
                raise ValueError("Migration metadata namespace mount changed.")
        finally:
            os.close(rebound)

    def add_record(parent, name, kind):
        nonlocal total_bytes
        if len(rows) >= MAX_RECORDS:
            raise ValueError("Migration metadata inventory exceeds its bound.")
        descriptor = open_child(parent, name, FILE_FLAGS)
        info = inspect(descriptor, record=True)
        total_bytes += info.st_size
        if total_bytes > MAX_TOTAL_BYTES:
            raise ValueError("Migration metadata bytes exceed their bound.")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            raw = handle.read(MAX_RECORD_BYTES + 1)
        if len(raw) != info.st_size or _stamp(os.fstat(descriptor)) != _stamp(info):
            raise ValueError("Migration metadata changed while being read.")
        _native_record(raw, kind, name)
        rows.append((parent, name, descriptor, info, True))

    try:
        if any(
            type(value) is not int or value < 0
            for value in (owner_uid, owner_gid, managed_uid, managed_gid)
        ):
            raise ValueError(
                "Migration metadata requires configured numeric identities."
            )
        path = Path(config_root)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Migration configuration path must be absolute.")
        # Anchor every path component; O_NOFOLLOW on just the final leaf would
        # still traverse a substituted ancestor link.
        config_fd = os.open("/", DIRECTORY_FLAGS)
        descriptors.append(config_fd)
        for component in path.parts[1:]:
            parent_fd = config_fd
            config_fd = open_child(parent_fd, component, DIRECTORY_FLAGS)
            ancestors.append((parent_fd, component, config_fd, os.fstat(config_fd)))
        mount_id = _mount_id(config_fd)
        configuration_fd = config_fd
        for name in ("migrations", "infinidysk-v2"):
            try:
                descriptor = open_child(config_fd, name, DIRECTORY_FLAGS)
            except FileNotFoundError:
                return True, None
            info = os.fstat(descriptor)
            wrappers.append((config_fd, name, descriptor, info))
            config_fd = descriptor
        # Existing installations without v2 history must remain a no-op even if
        # their application config uses ordinary shared directory permissions.
        inspect(configuration_fd, wrapper=True)
        inspect(wrappers[0][2], wrapper=True)
        inspect(config_fd)
        root_fd = config_fd
        # The generic migrations wrapper belongs to the installation, not this
        # repair. Only the v2 root and known controller leaves change owner.
        parent, name, descriptor, info = wrappers[-1]
        rows.append((parent, name, descriptor, info, False))
        patterns = {
            "jobs": r"[a-f0-9]{32}\.json",
            "previews": r"[a-f0-9]{64}\.json",
            "cleanup-previews": r"[A-Za-z0-9_-]{43}\.json",
        }
        for kind in (*patterns, "queue-checks"):
            try:
                descriptor = open_child(root_fd, kind, DIRECTORY_FLAGS)
            except FileNotFoundError:
                continue
            info = inspect(descriptor, private=True)
            rows.append((root_fd, kind, descriptor, info, False))
            if kind == "queue-checks":
                continue  # Interrupted SQLite copies are payload, not metadata.
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    if not re.fullmatch(patterns[kind], entry.name):
                        raise ValueError("Unexpected migration metadata name.")
                    add_record(descriptor, entry.name, kind)
            if _stamp(os.fstat(descriptor)) != _stamp(info):
                raise ValueError("Migration metadata inventory changed.")
        try:
            os.stat("preview-task.json", dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            add_record(root_fd, "preview-task.json", "preview-task")
        # Recheck every binding before any mutation, including untouched wrappers.
        for parent, name, descriptor, info in (*ancestors, *wrappers):
            check_binding(parent, name, descriptor, info)
        repaired = []
        for parent, name, descriptor, info, record in rows:
            if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(
                info
            ) or _stamp(inspect(descriptor, record=record)) != _stamp(info):
                raise ValueError("Migration metadata changed before ownership repair.")
        for parent, name, descriptor, info, record in rows:
            if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(
                info
            ) or _stamp(inspect(descriptor, record=record)) != _stamp(info):
                raise ValueError("Migration metadata changed during ownership repair.")
            if (info.st_uid, info.st_gid) != (owner_uid, owner_gid):
                os.fchown(descriptor, owner_uid, owner_gid)
                os.fsync(descriptor)
            current = inspect(descriptor, record=record)
            bound = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (
                (current.st_uid, current.st_gid) != (owner_uid, owner_gid)
                or current.st_mode != info.st_mode
                or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or _stamp(current) != _stamp(bound)
            ):
                raise ValueError("Migration metadata ownership repair did not hold.")
            repaired.append((parent, name, descriptor, current))
        # A service-owned outer wrapper may be renamed while descriptors remain
        # open. Never report success for metadata repaired in a detached tree.
        for parent, name, descriptor, info in (*ancestors, wrappers[0], *repaired):
            check_binding(parent, name, descriptor, info)
        return True, None
    except (OSError, ValueError, TypeError, RecursionError):
        return False, (
            "InfiniDysk migration metadata ownership requires review. Preserve all "
            "records and backups. Only validated private controller records owned "
            "by the controller or configured service identity can be repaired; "
            "do not delete state or recursively change migration backup ownership."
        )
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
