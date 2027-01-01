"""Protect the controller's fixed settings independently of service appdata."""

import os
from pathlib import Path
import stat

from utils.managed_config_files import (
    _apply,
    _directory,
    _mount_id,
    _open,
    _snapshot,
    _unchanged,
    _verify_parent,
)

CONFIG_ROOT = Path("/config")
PRIVATE_FILES = frozenset(
    {"users.json", "dumb_config.json", "dumb_config.json.bak", ".env"}
)


PRIVATE_CONTROLLER_CONFIG_ENTRIES = frozenset(
    {
        ".dumb-setup",
        "installation-backups",
        "backup-storage",
        "silo-updates",
        "notice-preferences",
        "startup-notice-preferences",
        "cleanuparr-notice-preferences",
        "cleanuparr-native-signin-preferences",
    }
)
STRICT_CONTROLLER_CONFIG_ENTRIES = frozenset({"runtime-installations"})
CONTROLLER_OWNED_CONFIG_ENTRIES = (
    frozenset({"arr-postgres-migration", "migrations", ".dumb-security"})
    | PRIVATE_CONTROLLER_CONFIG_ENTRIES
    | STRICT_CONTROLLER_CONFIG_ENTRIES
)


def _check_location(path):
    if path.anchor != "/" or ".." in path.parts or not path.name or path == CONFIG_ROOT:
        raise PermissionError("Authentication requires a direct absolute path.")
    if path.is_relative_to(CONFIG_ROOT) and path != CONFIG_ROOT / "users.json":
        top = path.relative_to(CONFIG_ROOT).parts[0]
        if top in PRIVATE_FILES or top in CONTROLLER_OWNED_CONFIG_ENTRIES:
            raise PermissionError("Authentication requires a dedicated location.")


def auth_path():
    path = Path(os.getenv("DUMB_AUTH_CONFIG_PATH") or CONFIG_ROOT / "users.json")
    _check_location(path)
    return path


def reserved_entries(root):
    """An override inside the config tree reserves a dedicated subtree."""
    relative = auth_path()
    if relative.is_relative_to(root) and relative != root:
        return PRIVATE_FILES | {relative.relative_to(root).parts[0]}
    return PRIVATE_FILES


def protected_path(location):
    path = Path(os.path.abspath(location))
    if path == CONFIG_ROOT or path in CONFIG_ROOT.parents:
        return True
    if path.is_relative_to(CONFIG_ROOT):
        return path.relative_to(CONFIG_ROOT).parts[0] in reserved_entries(CONFIG_ROOT)
    auth = auth_path()
    return path == auth or path in auth.parents


def _protect_leaf(parent, path, uid, gid):
    info = _snapshot(parent, path.name)
    if info is None:
        return
    owner = os.geteuid(), os.getegid()
    if info.st_uid != owner[0] and (info.st_uid, info.st_gid) != (uid, gid):
        raise PermissionError("Controller settings have an unexpected owner.")
    mode = stat.S_IMODE(info.st_mode) & 0o600
    if not mode & stat.S_IRUSR:
        raise PermissionError("Controller settings must be owner-readable.")
    if info.st_uid == owner[0] and mode == stat.S_IMODE(info.st_mode):
        return
    fd = _open(parent, path.name, info, os.O_RDONLY)
    try:
        _verify_parent(path, parent)
        if _mount_id(fd) != _mount_id(parent):
            raise PermissionError(
                "Set controller ownership on the mounted settings file."
            )
        _unchanged(parent, path.name, info)
        _apply(fd, owner if info.st_uid != owner[0] else None, mode)
        _unchanged(parent, path.name, os.fstat(fd))
    finally:
        os.close(fd)


def prepare_controller_storage(uid, gid, *, staged=None):
    """Boot-only repair of the managed root and exact legacy leaves, never a tree."""
    if (
        any(type(i) is not int or not 0 < i < 2**32 - 1 for i in (uid, gid))
        or uid == os.geteuid()
    ):
        raise PermissionError("Use a distinct non-root managed application identity.")
    auth = auth_path()  # Reject conflicting or ambiguous overrides before changes.
    # Older versions assigned direct children to the managed service. Only
    # repair a selected leaf at this level, never an override directory or
    # external path. In staging use its name relative to the verified copy.
    leaves = (
        PRIVATE_FILES | {auth.name} if auth.parent == CONFIG_ROOT else PRIVATE_FILES
    )
    root = CONFIG_ROOT if staged is None else staged
    with _directory(root, create=staged is None, data_root=False) as parent:
        info = os.fstat(parent)
        if info.st_uid not in {os.geteuid(), uid}:
            raise PermissionError(
                "Review ownership of the managed configuration directory."
            )
        # Services may search this mount to reach their own appdata. They must
        # not control its directory entries. Preserve stricter other bits.
        desired = os.geteuid(), gid
        mode = stat.S_IMODE(info.st_mode) & 0o755 | 0o710
        if (info.st_uid, info.st_gid) != desired or stat.S_IMODE(info.st_mode) != mode:
            _apply(parent, desired, mode)
        _verify_parent(root / "users.json", parent)
        for name in sorted(leaves):
            _protect_leaf(parent, root / name, uid, gid)
        _verify_parent(root / "users.json", parent)


def secure_restore(roots, stage, config):
    """Apply the same policy to verified staged bytes before journaling.

    Never modify the original archive, current targets or rollback copies.
    Controller files are direct children or independent file roots under
    the existing atomic restore contract.
    """
    auth = auth_path()
    for row in roots:
        dest = Path(row["path"])
        copy = stage / row["id"]
        if dest == CONFIG_ROOT and row["kind"] == "directory":
            prepare_controller_storage(
                config.get("puid"), config.get("pgid"), staged=copy
            )
        if dest == auth:
            check_auth_storage(copy)
        elif row["kind"] == "directory" and dest in auth.parents:
            # Verify the staged leaf even for paths outside managed root repair.
            check_auth_storage(copy / auth.relative_to(dest))


def check_auth_storage(location, *, initialize=False):
    """Reject unsafe overrides instead of taking ownership of operator paths."""
    path = Path(location)
    uid = os.geteuid()
    _check_location(path)
    # Validate each pinned parent before creating anything beneath it.
    # A sticky system ancestor may contain a private runtime directory.
    flags = os.O_PATH | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", flags)
    try:
        for index, name in enumerate(path.parts[1:]):
            info = os.fstat(directory)
            immediate = index == len(path.parts) - 2
            if info.st_uid not in {0, uid} or (immediate and info.st_uid != uid):
                raise PermissionError(
                    "Authentication directory ownership is not private."
                )
            if info.st_mode & 0o022 and (immediate or not info.st_mode & stat.S_ISVTX):
                raise PermissionError("Authentication directory permits replacement.")
            if immediate:
                leaf = _snapshot(directory, path.name)
                if leaf is None:
                    if not initialize:
                        raise PermissionError("Authentication settings disappeared.")
                    return False
                if leaf.st_uid != uid or not leaf.st_mode & stat.S_IRUSR:
                    raise PermissionError(
                        "Authentication requires a controller-owned readable file."
                    )
                if not initialize and leaf.st_mode & 0o077:
                    raise PermissionError("Authentication permissions changed.")
                return True
            try:
                child = os.open(name, flags, dir_fd=directory)
            except FileNotFoundError:
                if not initialize:
                    raise
                try:
                    os.mkdir(name, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
    finally:
        os.close(directory)
    raise PermissionError("Authentication path unavailable.")
