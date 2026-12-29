"""Measure permissions as one unprivileged identity, never as the controller.

The parent supplies already verified physical targets on stdin. Walk components
without following links and ask the kernel about pinned objects, not just mode
bits. No file contents, test writes, controller environment or inherited groups.
"""

import ctypes
import errno
import json
import os
from pathlib import Path
import stat
import sys

_AT_EMPTY_PATH = 0x1000
_ACCESS = ctypes.CDLL(None, use_errno=True).faccessat
_FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


def _allowed(fd, mode):
    # Older kernels/libcs may not support AT_EMPTY_PATH. Do not present a
    # failed or unsupported check as proof that access is denied.
    if _ACCESS(fd, b"", mode, _AT_EMPTY_PATH) == 0:
        return True
    error = ctypes.get_errno()
    if error in {errno.EACCES, errno.EROFS}:
        return False
    raise OSError(error, "Access check unavailable")


def _identity(fd):
    info = os.fstat(fd)
    return [
        info.st_dev,
        info.st_ino,
        info.st_ctime_ns,
        info.st_mode,
        info.st_uid,
        info.st_gid,
    ]


def _check(request):
    name, ancestry, file_id = request
    path = Path(name)
    if path.anchor != "/" or ".." in path.parts or not path.name:
        return None
    parent = os.open("/", _FLAGS | os.O_DIRECTORY)
    try:
        if len(ancestry) != len(path.parts) - 1:
            return None
        for depth, part in enumerate(path.parts[1:]):
            if _identity(parent) != ancestry[depth]:
                return None
            # Denial is evidence only on a verified prefix. A failed open
            # after a positive search check remains unknown.
            if not _allowed(parent, os.X_OK):
                return [False, False, False]
            if depth == len(ancestry) - 1:
                break
            child = os.open(part, _FLAGS | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        leaf = os.open(path.name, _FLAGS, dir_fd=parent)
        try:
            if _identity(leaf) != file_id or not stat.S_ISREG(os.fstat(leaf).st_mode):
                return None
            folder = os.fstat(parent)
            sticky = folder.st_mode & stat.S_ISVTX and os.geteuid() not in (
                folder.st_uid,
                os.fstat(leaf).st_uid,
            )
            return [
                _allowed(leaf, os.R_OK),
                _allowed(leaf, os.W_OK),
                not sticky and _allowed(parent, os.W_OK | os.X_OK),
            ]
        finally:
            os.close(leaf)
    finally:
        os.close(parent)


def inspect(request):
    uid, gid, targets = request
    if (
        not uid
        or not gid
        or os.getuid() != uid
        or os.geteuid() != uid
        or os.getgid() != gid
        or os.getegid() != gid
        or os.getgroups()
        or len(targets) > 256
    ):
        raise PermissionError
    with open("/proc/self/status", encoding="ascii") as stream:
        caps = [line.split()[1] for line in stream if line.startswith("CapEff:")]
    if len(caps) != 1 or int(caps[0], 16):
        raise PermissionError
    results = []
    for target in targets:
        try:
            results.append(_check(target))
        except OSError:
            results.append(None)
    return results


if __name__ == "__main__":
    json.dump(inspect(json.load(sys.stdin)), sys.stdout)
