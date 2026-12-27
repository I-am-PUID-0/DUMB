"""Opt-in probes for one executing service account and mount namespace.

Use only in a disposable worker with an external timeout. A blocked network
filesystem can suspend any syscall. The caller must authenticate the consumer,
resolve current revisions, obtain write consent and supervise the worker.
Missing roots are never created. Active probes use private scratch directories
and read only the temporary marker files they create.
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from utils.shared_storage import StorageInventory
from utils.storage_paths import Namespace, root_for


@dataclass(frozen=True, slots=True)
class Observation:
    directory: str
    write: str = "unknown"
    readback: str = "unknown"


@dataclass(frozen=True, slots=True)
class Compatibility:
    source: Observation
    destination: Observation
    same_device: bool | None
    same_mount: bool | None
    hardlink: str
    symlink: str
    cleanup_complete: bool


def _failure(error):
    if error.errno == errno.ENOENT:
        return "missing"
    if error.errno in (
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
        errno.ENOTDIR,
        errno.ELOOP,
    ):
        return "blocked"
    if error.errno in (errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS):
        return "unsupported"
    return "unknown"


class ProbeRefused(ValueError):
    """The worker rejected the opened roots before creating any scratch."""


def _directory(path, lineage=None):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in PurePosixPath(path).parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if lineage is not None:
                if len(lineage) >= 128:
                    raise ValueError("Storage root exceeds identity depth.")
                lineage.append(list(_identity(os.fstat(fd))))
        if lineage is not None:
            # An inode may be reused after deletion. Only the selected leaf
            # needs a change-time fence; unrelated ancestor churn is common.
            lineage[-1].append(os.fstat(fd).st_ctime_ns)
        return fd
    except BaseException:
        os.close(fd)
        raise


def root_identities(paths):
    """Bounded worker only: keep device and inode lineage private to the host."""
    result = []
    for path in paths:
        lineage = []
        fd = _directory(path, lineage)
        os.close(fd)
        result.append(lineage)
    return result


def _mount(fd):
    try:
        for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
            if line.startswith("mnt_id:"):
                return int(line.partition(":")[2])
    except (OSError, ValueError):
        pass
    return None


def _same(a, b):
    return a == b if a is not None and b is not None else None


def _identity(info):
    return info.st_dev, info.st_ino


def _readback(fd, name, identity, payload, *, follow=False):
    # O_PATH pins the resolved target without opening a device or reading data.
    # Reopen only that pinned inode, never an untrusted second lookup by name.
    flags = os.O_PATH | os.O_CLOEXEC
    if not follow:
        flags |= os.O_NOFOLLOW
    try:
        target = os.open(name, flags, dir_fd=fd)
        try:
            info = os.fstat(target)
            if _identity(info) != identity or not stat.S_ISREG(info.st_mode):
                return "blocked"
            opened = os.open(f"/proc/self/fd/{target}", os.O_RDONLY | os.O_CLOEXEC)
            try:
                return (
                    "verified"
                    if os.read(opened, len(payload) + 1) == payload
                    else "unknown"
                )
            finally:
                os.close(opened)
        finally:
            os.close(target)
    except OSError as error:
        return _failure(error)


class _Scratch:
    """Keep all marker names inside one controller-created private directory.

    Cleanup never recursively removes a directory, deletes an unidentified
    entry or follows a replacement. Other processes with the same UID must
    respect the worker's private scratch area.
    """

    def __init__(self, root, name):
        self.root = root
        self.name = name
        self.fd = None
        self.identity = None
        self.created = False
        self.files = {}

    def observe(self, stack, payload):
        try:
            os.mkdir(self.name, 0o700, dir_fd=self.root)
            self.created = True
            self.fd = os.open(
                self.name,
                os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=self.root,
            )
            stack.callback(os.close, self.fd)
            info = os.fstat(self.fd)
            if info.st_uid != os.geteuid():
                return Observation("verified", "blocked"), None
            self.identity = _identity(info)
            if info.st_mode & 0o777 != 0o700:
                return Observation("verified", "blocked"), None
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
            descriptor = os.open("marker", flags, 0o600, dir_fd=self.fd)
            self.files["marker"] = None
            try:
                identity = _identity(os.fstat(descriptor))
                self.files["marker"] = identity
                if os.write(descriptor, payload) != len(payload):
                    return Observation("verified"), None
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as error:
            return Observation("verified", _failure(error)), None
        result = _readback(self.fd, "marker", identity, payload)
        return Observation("verified", "verified", result), identity

    def cleanup(self):
        if not self.created:
            return True
        if self.identity is None:
            return False
        clean = True
        for name, expected in reversed(self.files.items()):
            try:
                actual = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
                if _identity(actual) != expected:
                    clean = False
                    continue
                os.unlink(name, dir_fd=self.fd)
            except OSError:
                clean = False
        try:
            info = os.stat(self.name, dir_fd=self.root, follow_symlinks=False)
            if _identity(info) != self.identity:
                return False
            # A create followed by failed identification leaves an entry
            # we cannot safely remove. ENOTEMPTY must be visible to the caller.
            os.rmdir(self.name, dir_fd=self.root)
            # A clean result permits the agent to remove its durable recovery
            # receipt on a separate filesystem. Commit this removal first.
            os.fsync(self.root)
        except OSError:
            return False
        return clean


def _links(source, destination, source_root, identity, payload):
    hard, soft = "probe-hard", "probe-soft"
    try:
        original = os.stat("marker", dir_fd=source.fd, follow_symlinks=False)
        if _identity(original) != identity or not stat.S_ISREG(original.st_mode):
            return "blocked", "blocked"
        os.link(
            "marker",
            hard,
            src_dir_fd=source.fd,
            dst_dir_fd=destination.fd,
            follow_symlinks=False,
        )
        destination.files[hard] = identity
        hardlink = _readback(destination.fd, hard, identity, payload)
    except OSError as error:
        hardlink = _failure(error)
    try:
        target = str(PurePosixPath(source_root) / source.name / "marker")
        os.symlink(target, soft, dir_fd=destination.fd)
        destination.files[soft] = None
        info = os.stat(soft, dir_fd=destination.fd, follow_symlinks=False)
        if (
            not stat.S_ISLNK(info.st_mode)
            or os.readlink(soft, dir_fd=destination.fd) != target
        ):
            symlink = "blocked"
        else:
            destination.files[soft] = _identity(info)
            symlink = _readback(destination.fd, soft, identity, payload, follow=True)
    except OSError as error:
        symlink = _failure(error)
    return hardlink, symlink


def measure(
    inventory: StorageInventory,
    namespace: Namespace,
    source: str,
    destination: str,
    *,
    allow_write: bool = False,
    _scratch_token: str | None = None,
    _approved_roots: list | None = None,
    _excluded_roots: list | None = None,
) -> Compatibility:
    """Check explicitly selected roots in the caller's actual namespace only."""
    paths = [root_for(inventory, key, namespace) for key in (source, destination)]
    payload = secrets.token_bytes(32)
    if _scratch_token is not None and (
        not isinstance(_scratch_token, str)
        or not re.fullmatch("[0-9a-f]{32}", _scratch_token)
    ):
        raise ValueError("Invalid diagnostic scratch token.")
    prefix = ".dumb-check-" + (_scratch_token or secrets.token_hex(16))
    clean = True
    with ExitStack() as stack:
        fds, results, identities, areas = [], [], [], []
        hardlink = symlink = "unknown"
        device = mount = None
        try:
            # When a host approval is supplied, pin and compare both roots
            # before writing even the first marker. Never reopen a checked path.
            if _approved_roots is not None:
                observed = []
                for path in paths:
                    lineage = []
                    try:
                        fd = _directory(path, lineage)
                    except (OSError, ValueError):
                        raise ProbeRefused(
                            "Storage root unavailable before write."
                        ) from None
                    stack.callback(os.close, fd)
                    fds.append(fd)
                    observed.append(lineage)
                if allow_write is not True:
                    # Directory activity matters for write approval only.
                    observed = [[node[:2] for node in path] for path in observed]
                    _approved_roots = [
                        [node[:2] for node in path] for path in _approved_roots
                    ]
                if observed != _approved_roots:
                    raise ProbeRefused("Storage roots changed after review.")
            for index, path in enumerate(paths):
                if _approved_roots is not None:
                    fd = fds[index]
                else:
                    lineage = [] if _excluded_roots else None
                    try:
                        fd = _directory(path, lineage)
                    except OSError as error:
                        fds.append(None)
                        identities.append(None)
                        results.append(Observation(_failure(error)))
                        continue
                    stack.callback(os.close, fd)
                    fds.append(fd)
                    if lineage:
                        # Compare only directory identity for visibility. A
                        # download arriving in an unrelated root is harmless.
                        current = [node[:2] for node in lineage]
                        for chain in _excluded_roots:
                            old = [node[:2] for node in chain]
                            if current[-1] in old or old[-1] in current:
                                raise ProbeRefused("Storage recovery pending.")
                if allow_write is True:
                    area = _Scratch(fd, prefix + str(index))
                    areas.append(area)
                    result, identity = area.observe(stack, payload)
                else:
                    result, identity = Observation("verified"), None
                results.append(result)
                identities.append(identity)
            first, second = fds
            if first is not None and second is not None:
                try:
                    device = os.fstat(first).st_dev == os.fstat(second).st_dev
                except OSError:
                    pass
                mount = _same(_mount(first), _mount(second))
            if identities[0] is not None and identities[1] is not None:
                hardlink, symlink = _links(
                    areas[0], areas[1], paths[0], identities[0], payload
                )
        finally:
            for area in reversed(areas):
                if not area.cleanup():
                    clean = False
    return Compatibility(*results, device, mount, hardlink, symlink, clean)
