"""Prepare TPA's generated Next.js assets without relaxing the application tree."""

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from utils import controller_storage
from utils.managed_config_files import _mount_id
from utils.security_storage_marker import has_security_marker
from utils.security_targets import binding, mapping_for, open_target


def _anchor(fd):
    return Path(f"/proc/self/fd/{fd}")


@contextmanager
def _entry(parent, name, *, directory=True):
    # O_PATH can pin even a mode-000 object. Never open a device or follow
    # a link supplied by the service to perform a privileged repair.
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if _mount_id(fd) != _mount_id(parent):
            raise PermissionError("Nested TPA asset mount.")
        if stat.S_ISDIR(info.st_mode):
            if has_security_marker(fd):
                raise PermissionError("Reserved TPA storage.")
        elif (
            directory
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_mode & (stat.S_ISUID | stat.S_ISGID)
        ):
            raise PermissionError("Unexpected TPA asset type or link.")
        yield fd
        if not os.path.samestat(
            os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)
        ):
            raise PermissionError("TPA asset changed during setup.")
    finally:
        os.close(fd)


def _exists(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _ensure_access(fd, uid, *, groups=None):
    """Add only owner bits. Do not change the ACL mask, group or other bits."""
    info = os.fstat(fd)
    needed = 0o500 if stat.S_ISDIR(info.st_mode) else 0o400
    if info.st_uid not in (os.geteuid(), uid):
        raise PermissionError("Unexpected TPA asset owner.")
    # A matching group takes precedence over "other" even when more restrictive.
    # Don't grant ownership (and possibly write access) to an existing reader.
    if groups is not None and info.st_uid != uid:
        required = needed >> (3 if info.st_gid in groups else 6)
        if info.st_mode & required == required:
            return
        os.chown(_anchor(fd), uid, -1)
        if os.fstat(fd).st_uid != uid:
            raise PermissionError("TPA asset ownership was not retained.")
    if info.st_mode & needed != needed:
        os.chmod(_anchor(fd), stat.S_IMODE(info.st_mode) | needed)
        if os.fstat(fd).st_mode & needed != needed:
            raise PermissionError("TPA asset mode was not retained.")


def _tree(fd, uid, *, groups=None, copy_to=None, depth=0):
    """Walk pinned objects. Only the static tree needs source mode repair."""
    if depth > 32:
        raise PermissionError("Unexpected TPA asset depth.")
    if uid is not None:
        _ensure_access(fd, uid, groups=groups)
    source = _anchor(fd)
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        if copy_to is not None:
            shutil.copy2(source, copy_to)
        return 1
    if copy_to is not None:
        copy_to.mkdir(mode=0o700)
    count = 0
    with os.scandir(source) as entries:
        for entry in entries:
            with _entry(fd, entry.name, directory=False) as child:
                count += _tree(
                    child,
                    uid,
                    groups=groups,
                    depth=depth + 1,
                    copy_to=copy_to / entry.name if copy_to is not None else None,
                )
    if copy_to is not None:
        shutil.copystat(source, copy_to)
    return count


def _sync(source, target, name, uid):
    """Validate the old output and finish copying before replacing it."""
    exists = _exists(target, name)
    if exists:
        with _entry(target, name) as old:
            _tree(old, None)
            previous = os.fstat(old)
    # The server owns the parent. Pin a private staging directory before
    # writing, so renaming it cannot redirect a privileged copy.
    scratch = Path(tempfile.mkdtemp(dir=_anchor(target))).name
    keep_previous = False
    staging_info = None
    try:
        with _entry(target, scratch) as stage:
            info = os.fstat(stage)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError("TPA staging directory is not private.")
            staging_info = info
            with _entry(source, name) as original:
                count = _tree(
                    original,
                    uid if name == "static" else None,
                    copy_to=_anchor(stage) / "new",
                )
                if name == "static" and not count:
                    raise PermissionError("Empty TPA static build.")
            if name == "public":
                # public is application source: fix only the generated copy.
                with _entry(stage, "new") as public:
                    _tree(public, uid)
            if exists:
                os.rename(name, "old", src_dir_fd=target, dst_dir_fd=stage)
                keep_previous = True
            try:
                if exists and not os.path.samestat(
                    previous, os.stat("old", dir_fd=stage, follow_symlinks=False)
                ):
                    raise PermissionError("TPA asset destination changed during setup.")
                os.rename("new", name, src_dir_fd=stage, dst_dir_fd=target)
            except OSError:
                if exists:
                    os.rename("old", name, src_dir_fd=stage, dst_dir_fd=target)
                    keep_previous = False
                raise
            keep_previous = False
    finally:
        if not keep_previous and staging_info is not None:
            current = os.stat(scratch, dir_fd=target, follow_symlinks=False)
            if not os.path.samestat(staging_info, current):
                raise PermissionError("TPA staging directory changed during setup.")
            shutil.rmtree(scratch, dir_fd=target)


def _verify(paths, identity):
    # Run the kernel checks with the same credentials as the Node process.
    # Next indexes every directory on boot, so readable leaves alone aren't enough.
    result = subprocess.run(
        [
            "/usr/bin/find",
            *map(str, paths),
            "-xdev",
            "(",
            "!",
            "-readable",
            "-o",
            "-type",
            "d",
            "!",
            "-executable",
            "-o",
            "-type",
            "l",
            ")",
            "-printf",
            "denied",
            "-quit",
        ],
        **identity,
        cwd="/",
        env={},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=20,
    )
    if result.returncode or result.stdout:
        raise PermissionError("TPA cannot read its generated static assets.")


def _serve_existing(parent, uid, groups):
    with _entry(parent, "static") as assets:
        if not _tree(assets, uid, groups=groups):
            raise PermissionError("Empty TPA static build.")


def _prepare_standalone(app, build, uid, groups, root):
    if not _exists(build, "standalone"):
        return []
    with _entry(build, "standalone") as server:
        if not _exists(server, "server.js"):
            return []
        with _entry(server, "server.js", directory=False) as launcher:
            if not stat.S_ISREG(os.fstat(launcher).st_mode):
                raise PermissionError("Invalid TPA standalone entry point.")
        _ensure_access(server, uid, groups=groups)
        with _entry(server, ".next") as output:
            _ensure_access(output, uid, groups=groups)
            if _exists(build, "static"):
                _sync(build, output, "static", uid)
            else:
                _serve_existing(output, uid, groups)
        paths = [root / "standalone" / ".next" / "static"]
        if _exists(app, "public"):
            _sync(app, server, "public", uid)
        elif _exists(server, "public"):
            with _entry(server, "public") as public:
                _tree(public, uid, groups=groups)
        if _exists(server, "public"):
            paths.append(root / "standalone" / "public")
        return paths


def sync_assets(config_dir, uid, gid, data_root, own_standalone):
    """Prepare every managed build, including existing installs and restored updates."""
    if any(type(value) is not int or not 0 < value < 2**32 - 1 for value in (uid, gid)):
        raise PermissionError("Invalid TPA service identity.")
    from utils.processes import _process_identity

    identity = _process_identity(uid, gid)
    groups = {gid, *identity.get("extra_groups", os.getgroups())}
    path = Path(config_dir) / ".next"
    mapping = mapping_for(
        {"data_root": data_root, "puid": uid}, "traefik_proxy_admin", {}
    )
    with (
        open_target(path, set(), mapping) as (app, target, _),
        _entry(app, ".next") as build,
    ):
        root = target.physical
        if (
            controller_storage.protected_path(root.parent)
            or has_security_marker(app)
            or any(
                root.is_relative_to(controller_storage.CONFIG_ROOT / reserved)
                for reserved in controller_storage.CONTROLLER_OWNED_CONFIG_ENTRIES
            )
        ):
            raise PermissionError("Reserved TPA configuration path.")
        _ensure_access(build, uid, groups=groups)
        paths = _prepare_standalone(app, build, uid, groups, root)
        standalone = bool(paths)
        if standalone:
            current = binding(path, set(), mapping)
            if (
                current.holder_identity != target.holder_identity
                or current.info is None
                or not os.path.samestat(current.info, os.fstat(build))
            ):
                raise PermissionError("TPA build changed during setup.")
            # Keep the established ownership pass for bundled server dependencies.
            own_standalone(str(root / "standalone"), uid, gid)
        else:
            # The configured fallback uses next start against the original tree.
            _serve_existing(build, uid, groups)
            paths = [root / "static"]
        _verify(paths, identity)
        if binding(path, set(), mapping).holder_identity != target.holder_identity:
            raise PermissionError("TPA installation changed during setup.")
        return standalone
