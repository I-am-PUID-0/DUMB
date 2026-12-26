"""Scope checks for a helper-installed, unprivileged native DUMB guest.

This is capability discovery, not consent. Guest-wide collection also requires
the operator to designate this LXC as dedicated to this installation.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import stat


class GuestScopeLost(BlockingIOError):
    """A requested guest batch no longer has a verified boundary."""


def _mount_id(proc, fd):
    with (proc / "self/fdinfo" / str(fd)).open() as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise ValueError("Missing mount identity")


@contextmanager
def _local_file(proc, path, mount, *, metadata_only=False):
    # No symlink, blocking FIFO or separate bind mount (including binds to a
    # different file on the same filesystem). Read only through the checked fd.
    access = os.O_PATH if metadata_only else os.O_RDONLY | os.O_NONBLOCK
    fd = os.open(path, access | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
            or _mount_id(proc, fd) != mount
        ):
            raise PermissionError("Not a local guest file")
        yield fd
    finally:
        os.close(fd)


def _root_mount(proc, root):
    fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        return _mount_id(proc, fd)
    finally:
        os.close(fd)


def guest_account_file(name):
    if name not in {"passwd", "group"}:
        raise ValueError("Unknown account file")
    proc = Path("/proc")
    return _local_file(proc, Path("/etc") / name, _root_mount(proc, Path("/")))


def _mapped_root(path):
    with path.open() as mapping:
        first = mapping.readline(128).split()
    return (
        len(first) == 3
        and int(first[0]) == 0
        and int(first[1]) > 0
        and int(first[2]) > 0
    )


def lxc_guest_available():
    try:
        return os.geteuid() == 0 and _verified(Path("/proc"), Path("/"))
    except (OSError, ValueError, IndexError, OverflowError):
        return False


def _verified(proc, root):
    current = proc / "self"
    init = proc / "1"
    if (
        (root / ".dockerenv").exists()
        or (root / "run/.containerenv").exists()
        or os.environ.get("DUMB_PROJECT_ROOT") != "/opt/dumb"
        or os.readlink(current) != str(os.getpid())
        or (root / "run/systemd/container").read_text().strip() != "lxc"
        or (init / "exe").readlink().name != "systemd"
        or (current / "cgroup").read_text().strip() != "0::/system.slice/dumb.service"
        or (init / "cgroup").read_text().strip() != "0::/init.scope"
    ):
        return False
    # A shared host procfs or a chroot is not a guest boundary. Require
    # remapped root and the same namespace and root as the guest init.
    if not all(_mapped_root(current / name) for name in ("uid_map", "gid_map")):
        return False
    if not all(
        os.path.samefile(init / ns, current / ns)
        for ns in ("ns/pid", "ns/user", "ns/mnt", "ns/net", "root")
    ):
        return False
    if not os.path.samefile(root, init / "root"):
        return False
    mount = _root_mount(proc, root)
    for name in ("etc", "etc/dumb"):
        info = (root / name).lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            return False
    with _local_file(proc, root / "etc/dumb/controller-source", mount) as fd:
        marker = os.read(fd, 512).decode().strip()
    if marker != "release" and not (marker.startswith("branch:") and len(marker) > 7):
        return False
    for name in ("passwd", "group", "crontab"):
        try:
            with _local_file(proc, root / "etc" / name, mount, metadata_only=True):
                pass
        except FileNotFoundError:
            if name != "crontab":
                return False
    return True
