"""Recognize private monitoring state independently of its path."""

import os
import stat
from threading import Event

SECURITY_MARKER = ".dumb-security-v1"
_relocated = Event()


def has_security_marker(directory_fd):
    """Only trust a private controller-owned marker beneath its private parent."""
    parent = os.fstat(directory_fd)
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o077
    ):
        return False
    try:
        marker = os.stat(SECURITY_MARKER, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (
        stat.S_ISREG(marker.st_mode)
        and marker.st_uid == parent.st_uid
        and not marker.st_mode & 0o077
        and marker.st_nlink == 1
    )


def note_relocated():
    """Keep a startup fault latched until the operator restores the store."""
    _relocated.set()


def relocated():
    return _relocated.is_set()
