"""Correlate the packaged Docker health check without inspecting process arguments.

The read lock is a short-lived attribution hint, not an authorization token.
It neither changes the file nor outlives the checking process. A privileged
peer inside the installation could forge local evidence.
"""

import fcntl
import os
from pathlib import Path
import stat

SCRIPT = Path("/healthcheck.py")
MAX_AGE = 12  # Packaged Docker timeout is ten seconds; allow scheduling jitter.


def _trusted(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and info.st_nlink == 1
        and not info.st_mode & 0o022
    )


def mark(script):
    """Best effort only: lack of evidence must never change readiness."""
    if script != str(SCRIPT) or os.geteuid() != 0:
        return None
    stream = None
    try:
        fd = os.open(SCRIPT, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        stream = os.fdopen(fd, "rb")
        if _trusted(os.fstat(fd)):
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return stream
    except OSError:
        pass
    if stream is not None:
        stream.close()
    return None


def _read_only(directory, number, *, marker=False):
    with (directory / "fdinfo" / str(number)).open("rb") as stream:
        fields = stream.read(4096).splitlines()
    flags = next(
        (int(x.split()[1], 8) for x in fields if x.startswith(b"flags:")), None
    )
    if flags is None or flags & (os.O_ACCMODE | os.O_PATH):
        return False
    if not marker:
        return True
    return bool(flags & os.O_CLOEXEC) and any(
        line.startswith(b"lock:")
        and line.split()[2:6]
        == [b"FLOCK", b"ADVISORY", b"READ", directory.name.encode()]
        for line in fields
    )


def attributed(inv, pid, uid, gid):
    parent, ticks = inv.stats[pid]
    if (
        not inv.container
        or inv.lxc_guest
        or parent not in {0, inv.pid}
        or (
            parent == inv.pid
            and (
                parent not in inv.stats
                or ticks < inv.stats[parent][1]
                or not inv._current(parent)
            )
        )
        or (uid, gid) != (0, 0)
        or not inv.boot
    ):
        return False
    directory = inv.proc / str(pid)
    controller = inv.proc / str(inv.pid)
    try:
        with (inv.proc / "uptime").open() as stream:
            age = float(stream.read(64).split()[0]) - ticks / inv.hz
        source = SCRIPT.lstat()
        if not 0 <= age <= MAX_AGE or not _trusted(source):
            return False
        if not all(
            os.path.samefile(directory / name, controller / name)
            for name in ("exe", "root", "ns/pid", "ns/mnt", "ns/user", "ns/net")
        ):
            return False
        # The marker is the first ordinary handle acquired during startup.
        # Do not walk all descriptors or read arbitrary file contents.
        for number in range(3, 16):
            handle = directory / "fd" / str(number)
            try:
                if os.readlink(handle) != str(SCRIPT) or not os.path.samestat(
                    source, handle.stat()
                ):
                    continue
                if _read_only(directory, number, marker=True):
                    return (
                        inv._current(pid)
                        and os.path.samestat(source, handle.stat())
                        and os.path.samestat(source, SCRIPT.lstat())
                    )
            except FileNotFoundError:
                continue
    except (OSError, ValueError, IndexError):
        return False
    return False


def expected_settings_handle(inv, pid, item, location):
    """Only the controller settings file and only an observed read-only handle."""
    if not isinstance(item, Path):
        return False
    row = inv.rows[pid]
    try:
        expected = Path(location).lstat()
        return (
            stat.S_ISREG(expected.st_mode)
            and attributed(inv, pid, row["user"], row["group"])
            and _read_only(inv.proc / str(pid), item.name)
            and os.path.samestat(expected, item.stat())
            and inv._current(pid)
        )
    except (OSError, ValueError, IndexError):
        return False
