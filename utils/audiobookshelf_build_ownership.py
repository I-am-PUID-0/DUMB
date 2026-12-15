"""Adopt SQLite archive ownership only inside a fresh private ABS build."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat

from utils.runtime_artifacts import validate_program_boundary


class AudiobookshelfBuildOwnershipError(ValueError):
    """A fresh build could not be safely admitted; never repair a live tree."""


@dataclass
class _Node:
    descriptor: int
    parent: int
    name: str
    expected: os.stat_result


def _identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
    )


def _directory_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _check_binding(node):
    if _identity(os.fstat(node.descriptor)) != _identity(node.expected) or _identity(
        os.stat(node.name, dir_fd=node.parent, follow_symlinks=False)
    ) != _identity(node.expected):
        raise AudiobookshelfBuildOwnershipError(
            "Audiobookshelf build changed during ownership validation."
        )


def _trusted_directory(info, *, private=False, ancestor=False):
    if not stat.S_ISDIR(info.st_mode):
        return False
    uid = os.geteuid()
    if private:
        return info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700
    sticky_system = ancestor and info.st_uid == 0 and info.st_mode & stat.S_ISVTX
    return (
        info.st_uid in ({0, uid} if ancestor else {uid})
        and (not info.st_mode & 0o022 or sticky_system)
        and (ancestor or not info.st_mode & 0o7000)
    )


def _open_candidate(root, descriptors):
    root = Path(root)
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise AudiobookshelfBuildOwnershipError(
            "Audiobookshelf build requires an absolute private candidate."
        )
    parent = os.open("/", _directory_flags())
    descriptors.append(parent)
    rows = []
    for index, part in enumerate(root.parts[1:]):
        if not _trusted_directory(os.fstat(parent), ancestor=True):
            raise AudiobookshelfBuildOwnershipError(
                "Audiobookshelf build ancestors are not controller protected."
            )
        descriptor = os.open(part, _directory_flags(), dir_fd=parent)
        descriptors.append(descriptor)
        node = _Node(descriptor, parent, part, os.fstat(descriptor))
        _check_binding(node)
        rows.append(node)
        parent = descriptor
        if index == len(root.parts) - 2 and not _trusted_directory(
            node.expected, private=True
        ):
            raise AudiobookshelfBuildOwnershipError(
                "Audiobookshelf candidate must remain controller-owned mode 0700."
            )
    return root, rows


def _close_all(descriptors):
    for descriptor in reversed(descriptors):
        os.close(descriptor)


def snapshot_candidate(root) -> tuple[int, int]:
    """Pin a freshly prepared 0700 root before npm runs; this is not live repair."""
    descriptors = []
    try:
        _root, rows = _open_candidate(root, descriptors)
        info = rows[-1].expected
        return info.st_dev, info.st_ino
    except AudiobookshelfBuildOwnershipError:
        raise
    except OSError:
        raise AudiobookshelfBuildOwnershipError(
            "Cannot safely inspect the Audiobookshelf build candidate."
        ) from None
    finally:
        _close_all(descriptors)


def normalize_sqlite_prebuild(
    root, *, expected_root, max_entries: int = 4096, max_depth: int = 16
) -> None:
    """Adopt npm's SQLite build output only, using pinned no-follow descriptors.

    Call only after fresh-candidate npm processes have exited, never for an
    activated runtime, restored cache, user data or a remembered installation.
    Root tar extraction may preserve foreign UID/GID; nonroot may not adopt it.
    """
    if (
        not isinstance(expected_root, tuple)
        or len(expected_root) != 2
        or any(type(value) is not int or value < 0 for value in expected_root)
        or type(max_entries) is not int
        or not 1 <= max_entries <= 4096
        or type(max_depth) is not int
        or not 1 <= max_depth <= 16
    ):
        raise AudiobookshelfBuildOwnershipError(
            "Invalid Audiobookshelf build ownership boundary."
        )
    descriptors = []
    try:
        root, protected = _open_candidate(root, descriptors)
        candidate = protected[-1]
        if (candidate.expected.st_dev, candidate.expected.st_ino) != expected_root:
            raise AudiobookshelfBuildOwnershipError(
                "Audiobookshelf candidate identity changed after preparation."
            )
        validate_program_boundary(root, service_key="audiobookshelf")
        parent = candidate.descriptor
        for name in ("node_modules", "sqlite3"):
            descriptor = os.open(name, _directory_flags(), dir_fd=parent)
            descriptors.append(descriptor)
            node = _Node(descriptor, parent, name, os.fstat(descriptor))
            _check_binding(node)
            if not _trusted_directory(node.expected):
                raise AudiobookshelfBuildOwnershipError(
                    "Audiobookshelf SQLite package ancestors are not controller protected."
                )
            protected.append(node)
            parent = descriptor
        try:
            build_info = os.stat("build", dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            # Historical native bindings may live in lib/binding instead. They
            # still face the unconditional shared runtime ownership validator.
            return
        rows = []

        def preflight(parent_fd, name, info, depth):
            if len(rows) >= max_entries or depth > max_depth:
                raise AudiobookshelfBuildOwnershipError(
                    "Audiobookshelf SQLite build exceeds its ownership budget."
                )
            directory = stat.S_ISDIR(info.st_mode)
            if (
                not (directory or stat.S_ISREG(info.st_mode))
                or info.st_mode & 0o7000
                or (not directory and info.st_nlink != 1)
                or info.st_dev != candidate.expected.st_dev
            ):
                raise AudiobookshelfBuildOwnershipError(
                    "Audiobookshelf SQLite build contains unsafe type or link metadata."
                )
            if os.geteuid() != 0 and (
                info.st_uid != os.geteuid() or info.st_gid != os.getegid()
            ):
                raise AudiobookshelfBuildOwnershipError(
                    "Only the root controller may adopt SQLite archive ownership."
                )
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            if directory:
                flags |= os.O_DIRECTORY
            descriptor = os.open(name, flags, dir_fd=parent_fd)
            descriptors.append(descriptor)
            node = _Node(descriptor, parent_fd, name, info)
            _check_binding(node)
            rows.append(node)
            if directory:
                with os.scandir(descriptor) as entries:
                    names = []
                    for entry in entries:
                        if len(names) >= max_entries - len(rows):
                            raise AudiobookshelfBuildOwnershipError(
                                "Audiobookshelf SQLite build exceeds its ownership budget."
                            )
                        names.append(entry.name)
                    names.sort()
                for child in names:
                    child_info = os.stat(
                        child, dir_fd=descriptor, follow_symlinks=False
                    )
                    preflight(descriptor, child, child_info, depth + 1)

        preflight(parent, "build", build_info, 0)
        # Reject the complete target before touching a single owner or mode.
        # A same-device bind mount must not evade this by matching st_dev.
        validate_program_boundary(root, service_key="audiobookshelf")
        for node in [*protected, *rows]:
            _check_binding(node)
        for node in reversed(rows):
            _check_binding(node)
            info = node.expected
            if info.st_uid != os.geteuid() or info.st_gid != os.getegid():
                os.fchown(node.descriptor, os.geteuid(), os.getegid())
            mode = (
                0o755 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111 else 0o644
            )
            os.fchmod(node.descriptor, mode)
            updated = os.fstat(node.descriptor)
            if (
                (updated.st_dev, updated.st_ino, updated.st_nlink)
                != (info.st_dev, info.st_ino, info.st_nlink)
                or updated.st_uid != os.geteuid()
                or updated.st_gid != os.getegid()
                or stat.S_IMODE(updated.st_mode) != mode
            ):
                raise AudiobookshelfBuildOwnershipError(
                    "Audiobookshelf SQLite ownership adoption did not verify."
                )
            node.expected = updated
        for node in [*protected, *rows]:
            _check_binding(node)
    except AudiobookshelfBuildOwnershipError:
        raise
    except (OSError, ValueError):
        raise AudiobookshelfBuildOwnershipError(
            "Cannot safely adopt the fresh Audiobookshelf SQLite build output."
        ) from None
    finally:
        _close_all(descriptors)
