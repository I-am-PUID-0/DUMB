"""Recognize private monitoring state independently of its path."""

import os
import stat
from threading import Event

SECURITY_MARKER = ".dumb-security-v1"
PENDING_MARKER = ".dumb-security-initializing-v1"
_relocated = Event()


def _private_marker(directory_fd, name):
    """Only trust a private controller-owned marker beneath its private parent."""
    parent = os.fstat(directory_fd)
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o077
    ):
        return False
    try:
        marker = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (
        stat.S_ISREG(marker.st_mode)
        and marker.st_uid == parent.st_uid
        and not marker.st_mode & 0o077
        and marker.st_nlink == 1
    )


def has_security_marker(directory_fd):
    return _private_marker(directory_fd, SECURITY_MARKER) or _private_marker(
        directory_fd, PENDING_MARKER
    )


def unpublished(directory_fd):
    """Only a private staging marker qualifies, never the directory name alone."""
    return _private_marker(directory_fd, PENDING_MARKER) and not _private_marker(
        directory_fd, SECURITY_MARKER
    )


def note_relocated(directory_fd):
    """Preserve abandoned staging trees, but only latch established evidence."""
    if unpublished(directory_fd):
        return False
    _relocated.set()
    return True


def relocated():
    return _relocated.is_set()
