"""Private setup storage shared by setup workflows and integration receipts."""

import os
import stat
from pathlib import Path

# A failed tree preflight disables setup until the next controller boot.
_blocked_roots = set()


def block_setup_storage(directory):
    _blocked_roots.add(Path(directory).absolute())


def setup_directory(directory, *, create=False):
    """Check each setup component, creating even intermediate parents privately."""
    path = Path(directory)
    if ".dumb-setup" not in path.parts:
        # Custom integration directories retain their own validation contract.
        if create:
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return
    path = path.absolute()
    start = path.parts.index(".dumb-setup")
    root = Path(*path.parts[: start + 1])
    if root in _blocked_roots or ".." in path.parts:
        raise PermissionError("Private setup storage requires review before use.")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = -1
    try:
        parent = os.open(root.parent, flags)
        for part in path.parts[start:]:
            created = False
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=parent)
                    created = True
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
            info = os.fstat(parent)
            if (
                created
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) != 0o700
            ):
                os.fchmod(parent, 0o700)
                info = os.fstat(parent)
            if (
                info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or (created and stat.S_IMODE(info.st_mode) != 0o700)
            ):
                raise PermissionError(
                    "Setup storage must be private and controller-owned."
                )
    except FileNotFoundError:
        if create:
            raise
    finally:
        if parent >= 0:
            os.close(parent)
