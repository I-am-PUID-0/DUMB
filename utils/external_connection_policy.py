"""Operator-provisioned external connection policy, separate from setup and backups."""

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from utils.backup_storage import mount_records, require_local_path
from utils.external_credentials import ExternalAccess

ROOT = Path("/var/lib/dumb-external-connections")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def read_private(directory, name, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            info.st_uid != os.geteuid()
            or info.st_mode != stat.S_IFREG | 0o600
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            raise PermissionError
        raw = stream.read(limit + 1)
        if (
            len(raw) != info.st_size
            or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns
        ):
            raise ValueError
    return raw, info


def validate_grants(data):
    if (
        not isinstance(data, dict)
        or set(data) - {"activity", "mappings"} != {"version", "inspect", "manage"}
        or type(data["version"]) is not int
        or data["version"] != 1
    ):
        raise ValueError
    for name in ("inspect", "manage", "activity", "mappings"):
        entries = data.get(name, [])
        if not isinstance(entries, list) or any(
            not isinstance(entry, str)
            or not entry.startswith(("local:", "oidc:"))
            or not entry.partition(":")[2].strip()
            or not entry.isprintable()
            or "*" in entry
            for entry in entries
        ):
            raise ValueError


def _policy(directory, principal):
    # Do not trust a visible grant after an interrupted policy replacement.
    os.fsync(directory)
    raw, info = read_private(directory, "access.json", 16384)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    validate_grants(data)
    manage = principal in data["manage"]
    return (
        ExternalAccess(
            auth_enabled=True,
            session_valid=True,
            inspect=manage or principal in data["inspect"],
            manage=manage,
            activity=manage and principal in data.get("activity", []),
            mappings=manage and principal in data.get("mappings", []),
        ),
        (info.st_dev, info.st_ino, info.st_ctime_ns),
    )


def check_storage():
    """An optional Docker bind must cover the whole tree, never a child."""
    root_mount = require_local_path(ROOT)
    if (
        root_mount["filesystem"] in {"tmpfs", "ramfs", "overlay"}
        or (Path("/.dockerenv").exists() and Path(root_mount["path"]) != ROOT)
        or any(ROOT in Path(row["path"]).parents for row in mount_records())
    ):
        raise PermissionError("External connections require dedicated durable storage.")


@contextmanager
def policy_directory():
    """Never initialize missing storage or follow a substituted directory."""
    fd = os.open("/", _DIRECTORY)
    try:
        for part in ROOT.parts[1:]:
            info = os.fstat(fd)
            if info.st_uid not in (0, os.geteuid()) or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise PermissionError
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        _check_directory(fd)
        check_storage()
        yield fd
    finally:
        os.close(fd)


def _check_directory(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode != stat.S_IFDIR | 0o700:
        raise PermissionError
    return info.st_dev, info.st_ino


def authorize(directory, principal, *, write):
    """Only call for a freshly authenticated and provider-qualified principal."""
    access, policy_id = _policy(directory, principal)
    if write:
        access.require_manage()
    else:
        access.require_inspect()
    identities = [_check_directory(directory)]
    for name in ("registry", "credentials"):
        child = os.open(name, _DIRECTORY, dir_fd=directory)
        try:
            identity = _check_directory(child)
            if identity in identities or identity[0] != identities[0][0]:
                raise PermissionError
            identities.append(identity)
        finally:
            os.close(child)
    return access, (policy_id, *identities)


def authorize_snapshot_inspection(directory, principal):
    """Authorize status reads without opening the enrollment or credential stores."""
    access, policy_id = _policy(directory, principal)
    access.require_inspect()
    return access, policy_id
