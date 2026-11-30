"""Native environment authority and bounded file-backed database selection."""

import os
from pathlib import Path
import pwd
import stat

_MAX_SECRET = 64 * 1024
_DATABASE = "INFINIDYSK_DATABASE_URL"


def validate_native_environment(environment):
    """Refuse ambiguous native settings before beta.12 would stop the child.

    DUMB supplies individual auth and mount fields. Retaining a whole-section
    override beside those leaves no longer has a defined precedence upstream.
    Never rewrite the user's section or read a secret to resolve that conflict.
    """
    paths = []
    for name in environment:
        if not isinstance(name, str) or not name.startswith("INFINIDYSK__"):
            continue
        field = name.removeprefix("INFINIDYSK__").lower()
        if field.endswith("_file"):
            field = field.removesuffix("_file")
        paths.append(tuple(field.split("__")))
    paths.sort()
    if any(right[: len(left)] == left for left, right in zip(paths, paths[1:])):
        raise ValueError(
            "The native InfiniDysk environment sets a setting more than once. "
            "Use individual INFINIDYSK__ fields instead of overlapping section "
            "objects, and set each field directly or with _FILE, not both. "
            "DUMB supplies the controller API key and mount fields."
        )
    return environment


def _groups(uid, gid):
    groups = {gid}
    try:
        groups.update(os.getgrouplist(pwd.getpwuid(uid).pw_name, gid))
    except KeyError:
        pass
    if os.geteuid() == 0:
        groups.update(group for group in os.getgroups() if group != 0)
    return groups


def _allows(info, uid, groups, owner_bit, group_bit, other_bit):
    if uid == 0:
        return True
    bit = (
        owner_bit
        if info.st_uid == uid
        else group_bit if info.st_gid in groups else other_bit
    )
    return bool(info.st_mode & bit)


def _stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_uid,
        info.st_gid,
        info.st_mode,
    )


def _read_database_secret(path, uid, gid):
    """Read only a stable regular file the native process can read itself.

    Resolve secret-volume aliases once, then traverse descriptors without
    following replacement links. Permission bits are a conservative check;
    ACL-only access cannot be established here and requires a direct setting.
    """
    message = (
        "INFINIDYSK_DATABASE_URL_FILE must name a bounded, readable UTF-8 "
        "regular file accessible to the configured PUID/PGID. DUMB must be "
        "able to verify its directory and file permissions; otherwise use "
        "INFINIDYSK_DATABASE_URL."
    )
    descriptors = []
    try:
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ValueError(message)
        resolved = Path(path).resolve(strict=True)
        groups = _groups(uid, gid)
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent = os.open("/", directory_flags)
        descriptors.append(parent)
        for part in resolved.parts[1:-1]:
            parent = os.open(part, directory_flags, dir_fd=parent)
            descriptors.append(parent)
            if not _allows(os.fstat(parent), uid, groups, 0o100, 0o010, 0o001):
                raise ValueError(message)
        descriptor = os.open(
            resolved.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=parent,
        )
        descriptors.append(descriptor)
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size > _MAX_SECRET
            or not _allows(before, uid, groups, 0o400, 0o040, 0o004)
        ):
            raise ValueError(message)
        with os.fdopen(os.dup(descriptor), "rb") as source:
            raw = source.read(_MAX_SECRET + 1)
        if len(raw) > _MAX_SECRET or _stamp(before) != _stamp(os.fstat(descriptor)):
            raise ValueError(message)
        named = os.stat(resolved.name, dir_fd=parent, follow_symlinks=False)
        if _stamp(before) != _stamp(named):
            raise ValueError(message)
        text = raw.decode("utf-8")
        if text.endswith("\n"):
            text = text[:-1]
            if text.endswith("\r"):
                text = text[:-1]
        return text
    except (OSError, ValueError, UnicodeError):
        raise ValueError(message) from None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def native_database_environment_url(service):
    """Match native direct/_FILE precedence without persisting a resolved secret."""
    environment = service.get("env") or {}
    direct, file = environment.get(_DATABASE), environment.get(f"{_DATABASE}_FILE")
    if direct is not None and file is not None:
        raise ValueError(
            "Set INFINIDYSK_DATABASE_URL or INFINIDYSK_DATABASE_URL_FILE, not both."
        )
    if file is not None:
        from utils.config_loader import CONFIG_MANAGER

        uid = int(CONFIG_MANAGER.get("puid") or 1000)
        gid = int(CONFIG_MANAGER.get("pgid") or 1000)
        direct = _read_database_secret(file, uid, gid)
    if direct is not None and (
        not isinstance(direct, str)
        or not direct.startswith(("sqlite:", "postgres://", "postgresql://"))
    ):
        raise ValueError(
            "The native database environment must select a sqlite: or postgres: URL."
        )
    return direct
