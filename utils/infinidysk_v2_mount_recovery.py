"""Recover only a disconnected, positively identified native delivery mount.

Mount inspection stays read-only everywhere else. The caller must own a managed
startup operation; neither migration previews nor generic topology checks detach.
"""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys

from utils.infinidysk_v2_topology import mount_records, validate_native_mount_target

RECOVERY_REFUSED = "Native mount recovery could not establish exclusive ownership; the existing mount was preserved"
RECOVERY_FAILED = "Disconnected native mount recovery failed; startup remains blocked"


def _same_mount(records, target):
    matches = [
        row
        for row in records
        if Path(row["path"]) == target or target in Path(row["path"]).parents
    ]
    if len(matches) != 1 or Path(matches[0]["path"]) != target:
        raise ValueError(RECOVERY_REFUSED)
    return matches[0]


def _identity(row, uid, gid):
    if (
        row.get("filesystem") != "fuse"
        or row.get("source") != "infinidysk"
        or row.get("root") != "/"
        or f"user_id={uid}" not in row.get("options", ())
        or f"group_id={gid}" not in row.get("options", ())
        or not str(row.get("mount_id", "")).isdecimal()
        or not row.get("device")
    ):
        raise ValueError(RECOVERY_REFUSED)
    return (
        row["mount_id"],
        row["device"],
        row.get("parent_id"),
        row["root"],
        row["filesystem"],
        row["source"],
        frozenset(row["options"]),
    )


def _require_disconnected(fd):
    # Even a read-only probe can hang on a live but unresponsive filesystem.
    # Only this descriptor crosses into the disposable, time-limited child.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(Path(__file__).with_name("infinidysk_v2_mount_probe.py")),
            str(fd),
        ],
        pass_fds=(fd,),
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )
    if result.returncode != 0 or result.stdout != b"disconnected\n":
        raise ValueError(RECOVERY_REFUSED)


def _require_direct_parents(target):
    for parent in target.parents:
        if parent.is_symlink():
            raise ValueError(RECOVERY_REFUSED)


@contextmanager
def _pinned_mount(target, mount_id):
    fd = os.open(target, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if _fd_mount_id(fd) != mount_id:
            raise ValueError(RECOVERY_REFUSED)
        yield fd
    finally:
        os.close(fd)


def _fd_mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split(":", 1)[1].strip()
    raise ValueError(RECOVERY_REFUSED)


@contextmanager
def _exclusive_native_data(data, uid, gid):
    """Use the same kernel lock as native beta.12, including across containers."""
    directory = Path(data)
    if directory.is_symlink():
        raise ValueError(RECOVERY_REFUSED)
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (uid, gid):
        raise ValueError(RECOVERY_REFUSED)
    directory_fd = os.open(
        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    fd = None
    try:
        directory_identity = os.fstat(directory_fd)
        if (info.st_dev, info.st_ino) != (
            directory_identity.st_dev,
            directory_identity.st_ino,
        ):
            raise ValueError(RECOVERY_REFUSED)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        try:
            fd = os.open(
                "infinidysk.lock",
                flags | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=directory_fd,
            )
            created = True
        except FileExistsError:
            fd = os.open("infinidysk.lock", flags, dir_fd=directory_fd)
            created = False
        if created and os.geteuid() == 0:
            os.fchown(fd, uid, gid)
        lock_identity = os.fstat(fd)
        if (
            not stat.S_ISREG(lock_identity.st_mode)
            or lock_identity.st_nlink != 1
            or (lock_identity.st_uid, lock_identity.st_gid) != (uid, gid)
        ):
            raise ValueError(RECOVERY_REFUSED)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def still_owned():
            named_directory = directory.stat(follow_symlinks=False)
            named_lock = os.stat(
                "infinidysk.lock", dir_fd=directory_fd, follow_symlinks=False
            )
            if (
                (named_directory.st_dev, named_directory.st_ino)
                != (directory_identity.st_dev, directory_identity.st_ino)
                or (named_lock.st_dev, named_lock.st_ino)
                != (lock_identity.st_dev, lock_identity.st_ino)
                or not stat.S_ISREG(named_lock.st_mode)
                or named_lock.st_nlink != 1
                or (named_lock.st_uid, named_lock.st_gid) != (uid, gid)
            ):
                raise ValueError(RECOVERY_REFUSED)

        still_owned()
        yield still_owned
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory_fd)


def _unmount_native(target, uid, gid):
    # Run the FUSE helper as the proven mount owner. Never force, lazy detach,
    # recurse, or let upstream's unconditional startup detach clear this path.
    identity = (
        {"user": uid, "group": gid, "extra_groups": []} if os.geteuid() == 0 else {}
    )
    if os.geteuid() != 0 and (os.geteuid(), os.getegid()) != (uid, gid):
        raise ValueError(RECOVERY_REFUSED)
    subprocess.run(
        ["fusermount3", "-u", "--", str(target)],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        **identity,
    )


def recover_disconnected_native_mount(path, data, uid, gid, *, logger=None):
    """Detach an exact dead native mount and verify the directory is reusable."""
    attempted = False
    try:
        target = Path(path)
        if (
            not target.is_absolute()
            or target == Path("/")
            or ".." in target.parts
            or type(uid) is not int
            or type(gid) is not int
            or min(uid, gid) < 0
        ):
            raise ValueError(RECOVERY_REFUSED)
        records = mount_records()
        if not any(
            Path(row["path"]) == target or target in Path(row["path"]).parents
            for row in records
        ):
            return True, None
        row = _same_mount(records, target)
        identity = _identity(row, uid, gid)
        _require_direct_parents(target)
        with _exclusive_native_data(data, uid, gid) as still_owned:
            with _pinned_mount(target, identity[0]) as fd:
                _require_disconnected(fd)
                if (
                    _identity(_same_mount(mount_records(), target), uid, gid)
                    != identity
                ):
                    raise ValueError(RECOVERY_REFUSED)
                _require_disconnected(fd)
                # Reopen by name under the original pin: a replacement mount
                # must not inherit either of the old endpoint's observations.
                _require_direct_parents(target)
                with _pinned_mount(target, identity[0]):
                    current = _same_mount(mount_records(), target)
                    if _identity(current, uid, gid) != identity:
                        raise ValueError(RECOVERY_REFUSED)
                    still_owned()
            # Both descriptors would keep the normal owner unmount busy.
            attempted = True
            _unmount_native(target, uid, gid)
            valid, reason = validate_native_mount_target(target)
            if not valid:
                return False, reason
        if logger is not None:
            logger.info(
                "Recovered the disconnected InfiniDysk native delivery mount before startup"
            )
        return True, None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False, RECOVERY_FAILED if attempted else RECOVERY_REFUSED
