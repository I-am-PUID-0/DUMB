"""In-process provenance for the single supervised storage diagnostic.

No process discovery, arguments or child environment. A missing receipt never
blocks maintenance or authorizes access. Scope ends before timeout cleanup.
"""

from contextlib import contextmanager
import os
import sys
import time

_active = None


@contextmanager
def storage_probe(child, uid, gid, timeout):
    global _active
    # The caller holds its single-worker lock throughout this context.
    receipt = None
    try:
        pid = child.pid
        if type(pid) is int and pid > 0:
            with open(f"/proc/{pid}/stat", "rb") as stream:
                fields = stream.read(16384).rsplit(b")", 1)[1].split()
            if int(fields[1]) == os.getpid():
                receipt = (child, int(fields[19]), uid, gid, time.monotonic() + timeout)
    except (AttributeError, OSError, ValueError, IndexError):
        pass
    _active = receipt
    try:
        yield
    finally:
        _active = None


def storage_worker(inv, pid, uid, gid, image):
    receipt = _active
    if receipt is None or not image or uid is None or gid is None:
        return False
    child, ticks, user, group, deadline = receipt
    return (
        inv.pid == os.getpid()
        and pid == child.pid
        and inv.stats[pid] == (inv.pid, ticks)
        and (uid, gid) == (user, group)
        and image == os.path.realpath(sys.executable)
        and inv._current(pid)
        and child.returncode is None
        and time.monotonic() < deadline
        and _active is receipt
    )
