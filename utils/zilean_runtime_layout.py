"""Prepare Zilean's program-only webroot alias before runtime qualification."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import stat


def prepare_zilean_webroot(runtime_dir: str | Path) -> bool:
    """Create a missing, relocatable alias without adopting existing entries.

    Existing files, directories and even dangling/custom links are deliberately
    opaque. Only real ``app/wwwroot`` program directories may supply a new alias.
    """
    root = Path(runtime_dir)
    try:
        (root / "wwwroot").lstat()
    except FileNotFoundError:
        pass
    except NotADirectoryError as error:
        raise ValueError("Zilean runtime is not a directory.") from error
    else:
        return False

    try:
        anchor = root.resolve(strict=True)
    except FileNotFoundError:
        return False
    if not anchor.is_dir():
        raise ValueError("Zilean runtime is not a directory.")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as descriptors:
        root_fd = os.open(anchor, flags)
        descriptors.callback(os.close, root_fd)
        try:
            os.stat("wwwroot", dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return False

        parent_fd = root_fd
        for name in ("app", "wwwroot"):
            try:
                before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if not stat.S_ISDIR(before.st_mode):
                raise ValueError(
                    "Zilean webroot target is not a real program directory."
                )
            child_fd = os.open(name, flags, dir_fd=parent_fd)
            descriptors.callback(os.close, child_fd)
            after = os.fstat(child_fd)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ValueError("Zilean webroot target changed during preparation.")
            parent_fd = child_fd

        try:
            os.symlink("app/wwwroot", "wwwroot", dir_fd=root_fd)
        except FileExistsError:
            return False
        return True


def _entry_key(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_mode,
        info.st_nlink,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _trusted_directory(info: os.stat_result, trusted_uid: int) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == trusted_uid
        and not info.st_mode & 0o022
    )


def _webroot_mounts() -> tuple[Path, ...]:
    """Read a bounded Linux mount inventory, including same-device binds."""
    limit = 4 * 1024 * 1024
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Zilean webroot mount inventory exceeds its bound.")
    mounts = []
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) < 10:
            raise ValueError("Zilean webroot mount inventory is unavailable.")
        separator = fields.index("-", 6)
        if len(fields) < separator + 4:
            raise ValueError("Zilean webroot mount inventory is unavailable.")
        value = fields[4]
        for encoded, decoded in (
            (r"\040", " "),
            (r"\011", "\t"),
            (r"\012", "\n"),
            (r"\134", "\\"),
        ):
            value = value.replace(encoded, decoded)
        mount = Path(value)
        if not mount.is_absolute() or ".." in mount.parts:
            raise ValueError("Zilean webroot mount inventory is unavailable.")
        mounts.append(mount)
    if not mounts:
        raise ValueError("Zilean webroot mount inventory is unavailable.")
    return tuple(mounts)


def _webroot_has_mount(root: Path, anchor: Path) -> bool:
    roots = {anchor, Path(os.path.abspath(root))}
    targets = {path / name for path in roots for name in ("wwwroot", "app/wwwroot")}
    critical = roots | {path / "app" for path in roots} | targets
    return any(
        mount in critical or any(target in mount.parents for target in targets)
        for mount in _webroot_mounts()
    )


def is_zilean_webroot_alias(
    runtime_dir: str | Path,
    relative_path: str | Path = "wwwroot",
    *,
    trusted_uid: int | None = None,
    allow_legacy_absolute: bool = False,
) -> bool:
    """Read-only admission for the one program alias; invalid entries stay opaque.

    Artifact/cache callers admit only the portable relative form. The exact old
    runtime-absolute spelling is reserved for explicit legacy-origin validation.
    All other directory symlinks remain outside this service-specific exception.
    """
    try:
        if (
            not isinstance(relative_path, (str, Path))
            or str(relative_path) != "wwwroot"
        ):
            return False
        uid = os.geteuid() if trusted_uid is None else trusted_uid
        if type(uid) is not int or uid < 0:
            return False
        root = Path(runtime_dir)
        anchor = root.resolve(strict=True)
        root_info = anchor.lstat()
        if not _trusted_directory(root_info, uid):
            return False
        if _webroot_has_mount(root, anchor):
            return False

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        with ExitStack() as descriptors:
            root_fd = os.open(anchor, flags)
            descriptors.callback(os.close, root_fd)
            if _entry_key(root_info) != _entry_key(os.fstat(root_fd)):
                return False
            alias = os.stat("wwwroot", dir_fd=root_fd, follow_symlinks=False)
            if (
                not stat.S_ISLNK(alias.st_mode)
                or alias.st_uid != uid
                or alias.st_nlink != 1
            ):
                return False
            target = os.readlink("wwwroot", dir_fd=root_fd)
            if target != "app/wwwroot":
                legacy_targets = {
                    str(anchor / "app" / "wwwroot"),
                    str(Path(os.path.abspath(root)) / "app" / "wwwroot"),
                }
                if allow_legacy_absolute is not True or target not in legacy_targets:
                    return False

            parent_fd = root_fd
            bindings = []
            for name in ("app", "wwwroot"):
                info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if not _trusted_directory(info, uid):
                    return False
                child_fd = os.open(name, flags, dir_fd=parent_fd)
                descriptors.callback(os.close, child_fd)
                if _entry_key(info) != _entry_key(os.fstat(child_fd)):
                    return False
                bindings.append((parent_fd, name, info))
                parent_fd = child_fd

            if root.resolve(strict=True) != anchor:
                return False
            if _entry_key(root_info) != _entry_key(anchor.lstat()):
                return False
            for parent_fd, name, info in bindings:
                if _entry_key(info) != _entry_key(
                    os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                ):
                    return False
            if _webroot_has_mount(root, anchor):
                return False
            current = os.stat("wwwroot", dir_fd=root_fd, follow_symlinks=False)
            return (
                _entry_key(alias) == _entry_key(current)
                and os.readlink("wwwroot", dir_fd=root_fd) == target
            )
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime_dir", help="Zilean program directory")
    arguments = parser.parse_args(argv)
    prepare_zilean_webroot(arguments.runtime_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
