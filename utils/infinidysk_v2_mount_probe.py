"""Bounded by the parent; inspect only an inherited native mount descriptor."""

import errno
import os
import sys


def disconnected(fd):
    try:
        os.fstat(fd)
    except OSError as error:
        return error.errno == errno.ENOTCONN

    # The kernel can still serve cached root attributes after the FUSE daemon
    # exits. Require both a fresh directory open and an uncached lookup to
    # report disconnection. Neither probe creates a file or enumerates entries.
    try:
        directory = os.open(
            ".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
        )
    except OSError as error:
        if error.errno != errno.ENOTCONN:
            return False
    else:
        os.close(directory)
        return False
    try:
        os.stat(
            ".dumb-mount-probe-" + os.urandom(16).hex(),
            dir_fd=fd,
            follow_symlinks=False,
        )
    except OSError as error:
        return error.errno == errno.ENOTCONN
    return False


if __name__ == "__main__":
    if disconnected(int(sys.argv[1])):
        print("disconnected")
