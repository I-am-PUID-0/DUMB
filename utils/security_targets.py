"""Prove a local target without traversing user-controlled symlinks."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import stat

from utils.managed_data_aliases import service_data_alias


def _excluded_mounts():
    """Fail closed for unknown filesystems, even at a bind-mounted file."""
    excluded = set()
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as mounts:
        for line in mounts:
            head, _, tail = line.partition(" - ")
            if tail.split()[0] not in {
                "overlay",
                "ext2",
                "ext3",
                "ext4",
                "btrfs",
                "xfs",
                "zfs",
                "tmpfs",
                "ramfs",
                "squashfs",
                "f2fs",
                "rootfs",
                "bcachefs",
            }:
                excluded.add(
                    Path(
                        re.sub(
                            r"\\([0-7]{3})",
                            lambda m: chr(int(m[1], 8)),
                            head.split()[4],
                        )
                    )
                )
    return excluded


class TargetError(OSError):
    """Only fixed, public reasons may be passed to this exception."""


def safe_reason(exc):
    if isinstance(exc, TargetError):
        return exc.args[0]
    if isinstance(exc, PermissionError):
        return "Permission denied."
    if isinstance(exc, FileNotFoundError):
        return "Parent directory unavailable."
    if getattr(exc, "errno", None) in {errno.ELOOP, errno.ENOTDIR}:
        return "Unexpected link or directory type."
    return "Target could not be verified."


@dataclass(frozen=True)
class Mapping:
    logical: Path
    destination: Path
    owners: frozenset

    def translated(self, path):
        return self.destination / path.relative_to(self.logical)


def mapping_for(config, kind, profile):
    root = config.get("data_root", "/data")
    if (
        not isinstance(root, str)
        or not root.startswith("/")
        or root.startswith("//")
        or not root.strip("/")
        or ".." in Path(root).parts
        or "\x00" in root
    ):
        return None
    pair = service_data_alias(kind, profile, root)
    if not pair:
        return None
    owners = {0, os.geteuid()}
    if type(config.get("puid")) is int:
        owners.add(config["puid"])
    return Mapping(*pair, frozenset(owners))


def _mount(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
        for line in stream:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise TargetError("Mount identity unavailable.")


def _identity(info):
    return info.st_dev, info.st_ino


def _traversal_identity(fd):
    info = os.fstat(fd)
    return [
        info.st_dev,
        info.st_ino,
        info.st_ctime_ns,
        info.st_mode,
        info.st_uid,
        info.st_gid,
    ]


_FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


@contextmanager
def _directory(path, excluded, mapping=None, *, direct=False, ancestry=None):
    """Pin a no-follow chain; an alias target must stay on its data-root mount."""
    if (
        path.anchor != "/"
        or ".." in path.parts
        or not path.name
        or len(path.parts) > 128
        or len(os.fsencode(path)) > 4096
    ):
        raise TargetError("Invalid target path.")
    if path in excluded or any(parent in excluded for parent in path.parents):
        raise TargetError("Unsupported or remote mount.")
    fd = os.open("/", _FLAGS | os.O_DIRECTORY)
    mount = None
    anchor = None
    if mapping:
        anchor = mapping.logical if direct else mapping.destination.parent
    try:
        if ancestry is not None:
            ancestry.append(_traversal_identity(fd))
        for depth, part in enumerate(path.parts[1:-1], start=1):
            child = os.open(part, _FLAGS | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if ancestry is not None:
                ancestry.append(_traversal_identity(fd))
            if mapping is not None:
                if depth == len(anchor.parts) - 1:
                    mount = _mount(fd)
                elif mount is not None and _mount(fd) != mount:
                    raise TargetError("Unexpected nested mount.")
                if (
                    not direct
                    and depth == len(mapping.destination.parts) - 1
                    and os.fstat(fd).st_uid not in mapping.owners
                ):
                    raise TargetError("Service data ownership could not be verified.")
        yield fd, mount
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Binding:
    physical: Path
    alias: tuple | None
    parent: tuple
    info: os.stat_result | None

    @property
    def holder_identity(self):
        # An open descriptor can outlive an edit or replacement. The path
        # mapping and parent must still be the same; the leaf need not be.
        return self.physical, self.alias, self.parent

    @property
    def identity(self):
        leaf = (
            None if self.info is None else (_identity(self.info), self.info.st_ctime_ns)
        )
        return (*self.holder_identity, leaf)


@contextmanager
def open_target(path, excluded, mapping=None, watch=None, *, ancestry=None):
    """Read one declared alias as data. Walk its expected destination independently."""
    alias = None
    watched = True
    if mapping and path.is_relative_to(mapping.logical):
        logical = mapping.logical
        with _directory(logical, excluded) as (parent, _):
            if watch:
                watched = watch(parent, logical.name)
            link = os.open(logical.name, _FLAGS, dir_fd=parent)
            try:
                info = os.fstat(link)
                if stat.S_ISLNK(info.st_mode):
                    if (
                        info.st_uid not in mapping.owners
                        or info.st_nlink != 1
                        or os.readlink("", dir_fd=link) != str(mapping.destination)
                    ):
                        raise TargetError("Service alias could not be verified.")
                    alias = _identity(info), info.st_ctime_ns
                    path = mapping.translated(path)
            finally:
                os.close(link)
    direct = bool(mapping and not alias and path.is_relative_to(mapping.logical))
    if mapping and not direct and not path.is_relative_to(mapping.destination):
        mapping = None
    with _directory(path, excluded, mapping, direct=direct, ancestry=ancestry) as (
        directory,
        mount,
    ):
        if watch:
            watched = watch(directory, path.name) and watched
        try:
            leaf = os.open(path.name, _FLAGS, dir_fd=directory)
        except FileNotFoundError:
            info = None
        else:
            try:
                if mount is not None and _mount(leaf) != mount:
                    raise TargetError("Unexpected nested mount.")
                info = os.fstat(leaf)
            finally:
                os.close(leaf)
        yield directory, Binding(
            path, alias, (_identity(os.fstat(directory)), mount), info
        ), watched


def binding(path, excluded, mapping):
    with open_target(path, excluded, mapping) as (_, observed, _):
        return observed


@contextmanager
def verified_target(path, excluded, mapping, watch):
    with open_target(path, excluded, mapping, watch) as (directory, observed, watched):
        yield directory, observed, watched
        if binding(path, excluded, mapping).identity != observed.identity:
            raise TargetError("Target changed during inspection.")


def managed_image_matches(config, kind, profile, logical, image):
    """A kernel-reported physical executable is not proof of a declared alias."""
    try:
        mapping = mapping_for(config, kind, profile)
        if not mapping or image != str(mapping.translated(logical)):
            return False
        with verified_target(logical, _excluded_mounts(), mapping, None) as (
            _,
            observed,
            _,
        ):
            return bool(
                observed.alias and observed.info and stat.S_ISREG(observed.info.st_mode)
            )
    except (OSError, ValueError, IndexError):
        return False
