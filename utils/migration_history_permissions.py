"""Tighten a bounded, positively identified legacy history at controller startup."""

import json
import os
from pathlib import Path
import re
import stat


def _mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise ValueError("Mount identity unavailable.")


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


def harden_legacy_migration_history(directory, owner_uid, owner_gid):
    """Change only controller-owned terminal job records from 0644 to 0600.

    Historical versions wrote these records with ordinary file permissions.
    Readers still require 0600. This is a startup migration, never a side effect
    of a status read, setup preview or admission check. Unknown state is retained
    for review rather than adopted. Record bytes and ownership are untouched.
    """
    parent_fd = root_fd = jobs_fd = -1
    candidates = []
    try:
        directory = Path(directory)
        parent_fd = os.open(
            directory.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        root_fd = os.open(
            directory.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        root_info = os.fstat(root_fd)
        # Refuse before ordinary ownership repair can erase foreign provenance
        # and make those bytes eligible for adoption on a subsequent startup.
        if (root_info.st_uid, root_info.st_gid) != (owner_uid, owner_gid):
            raise ValueError("Legacy migration history has a foreign owner.")
        root_mount = _mount_id(parent_fd)
        if _mount_id(root_fd) != root_mount:
            raise ValueError("Legacy migration history is separately mounted.")
        try:
            jobs_fd = os.open(
                "jobs",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            return True, None
        if stat.S_IMODE(root_info.st_mode) != 0o700:
            raise ValueError("Legacy migration history directory must be private.")
        jobs_info = os.fstat(jobs_fd)
        if (
            (jobs_info.st_uid, jobs_info.st_gid) != (owner_uid, owner_gid)
            or stat.S_IMODE(jobs_info.st_mode) != 0o700
            or _mount_id(jobs_fd) != root_mount
        ):
            raise ValueError("Legacy migration jobs directory is unsafe.")
        for name in sorted(os.listdir(jobs_fd)):
            if not re.fullmatch(r"[a-f0-9]{32}\.json", name):
                continue
            original = os.stat(name, dir_fd=jobs_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(original.st_mode)
                or (original.st_uid, original.st_gid) != (owner_uid, owner_gid)
                or original.st_nlink != 1
                or stat.S_IMODE(original.st_mode) not in {0o600, 0o644}
                or not 0 < original.st_size <= 2 * 1024 * 1024
                or len(candidates) >= 1024
            ):
                raise ValueError("Legacy migration history contains an unsafe record.")
            if stat.S_IMODE(original.st_mode) == 0o600:
                continue
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=jobs_fd,
            )
            candidates.append((name, descriptor, original))
            if (
                _stamp(os.fstat(descriptor)) != _stamp(original)
                or _mount_id(descriptor) != root_mount
            ):
                raise ValueError("Legacy migration record identity changed.")
            with os.fdopen(os.dup(descriptor), "rb") as handle:
                raw = handle.read(2 * 1024 * 1024 + 1)
            if len(raw) != original.st_size:
                raise ValueError("Legacy migration record changed while reading.")
            payload = json.loads(raw)
            if (
                not isinstance(payload, dict)
                or payload.get("job_id") != name[:-5]
                or payload.get("status")
                not in {"completed", "failed_rolled_back", "rolled_back"}
            ):
                raise ValueError("Legacy migration record needs recovery review.")
        # Complete validation before tightening any record. Keep descriptors open
        # and recheck both namespace bindings and bytes metadata before each edit.
        for name, descriptor, original in candidates:
            if (
                _stamp(os.stat(directory, follow_symlinks=False)) != _stamp(root_info)
                or _stamp(os.stat("jobs", dir_fd=root_fd, follow_symlinks=False))
                != _stamp(jobs_info)
                or _stamp(os.stat(name, dir_fd=jobs_fd, follow_symlinks=False))
                != _stamp(original)
                or _stamp(os.fstat(descriptor)) != _stamp(original)
                or _mount_id(descriptor) != root_mount
            ):
                raise ValueError("Legacy migration history changed before hardening.")
            os.fchmod(descriptor, 0o600)
            os.fsync(descriptor)
        return True, None
    except (OSError, ValueError, TypeError, RecursionError):
        return (
            False,
            "Historical migration metadata needs review. Only private, controller-owned "
            "terminal records with the exact legacy 0644 mode can be hardened at startup; "
            "record contents and recovery state are preserved.",
        )
    finally:
        for _, descriptor, _ in candidates:
            os.close(descriptor)
        if jobs_fd >= 0:
            os.close(jobs_fd)
        if root_fd >= 0:
            os.close(root_fd)
        if parent_fd >= 0:
            os.close(parent_fd)
