"""Write individual managed settings without changing the process umask or a tree.

Linux appdata mappings are intentional directory aliases. Pin the declared
destination rather than resolving symlinks supplied by the application.
"""

from contextlib import contextmanager
import ctypes
import io
import os
from pathlib import Path
import stat

from utils.managed_data_aliases import MANAGED_DATA_ALIASES, service_data_alias

_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY
_LIMIT = 32 * 1024 * 1024


class AuthenticationStorageError(PermissionError):
    """Safe API explanation; never include a user document or a storage path."""

    def __init__(self):
        super().__init__(
            "Authentication storage unavailable. Check that users.json and its "
            "directory are controller-owned and not writable by other accounts. "
            "For updates, mount its writable parent directory rather than a single file."
        )


def _absolute(path):
    path = Path(path)
    if ".." in path.parts or path.anchor == "//":
        raise PermissionError("A direct configuration path is required.")
    return path.absolute()


def _alias_target(path, data_root):
    if data_root is False:
        return None
    candidate = next(
        (child for _, alias, child in MANAGED_DATA_ALIASES if path == Path(alias)), None
    )
    if not candidate and path not in (
        Path("/cli_debrid/data"),
        Path("/infinidysk"),
        Path("/nzbdav"),
    ):
        return None
    if data_root is None or not candidate:
        from utils.config_loader import CONFIG_MANAGER

        data_root = CONFIG_MANAGER.get("data_root") or "/data"
    root = Path(data_root)
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        return None
    if candidate:
        return root / candidate
    # CLI and legacy InfiniDysk have conditional rather than fixed mappings.
    key = "cli_debrid" if path == Path("/cli_debrid/data") else "infinidysk"
    mapping = service_data_alias(key, CONFIG_MANAGER.get(key) or {}, root)
    return mapping[1] if mapping and mapping[0] == path else None


@contextmanager
def _directory(path, *, create=False, owner=None, data_root=None):
    """Open each ancestor without following an arbitrary directory link."""
    path = _absolute(path)
    parent = os.open("/", _DIRECTORY)
    try:
        current = Path("/")
        for name in path.parts[1:]:
            current /= name
            created = False
            try:
                child = os.open(name, _DIRECTORY, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                    created = True
                except FileExistsError:
                    pass
                child = os.open(name, _DIRECTORY, dir_fd=parent)
            except NotADirectoryError:
                expected = _alias_target(current, data_root)
                if expected is None or os.readlink(name, dir_fd=parent) != str(
                    expected
                ):
                    raise PermissionError(
                        "Configuration directory alias is not managed."
                    ) from None
                with _directory(expected, data_root=False) as direct:
                    child = os.dup(direct)
            os.close(parent)
            parent = child
            if created and owner:
                _apply(parent, owner, 0o700)
        yield parent
    finally:
        os.close(parent)


def ensure_config_directory(path, owner=None):
    """Only newly created directories may need explicit service ownership."""
    with _directory(path, create=True, owner=owner) as fd:
        if owner:
            info = os.fstat(fd)
            shift = (
                6 if info.st_uid == owner[0] else 3 if info.st_gid == owner[1] else 0
            )
            if (info.st_mode >> shift) & 5 != 5:
                raise PermissionError(
                    "The managed service requires read and search access to its configuration directory."
                )


def _check(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_mode & 0o7000
        or info.st_size > _LIMIT
    ):
        raise PermissionError("Expected a single, bounded regular configuration file.")


def _snapshot(parent, name):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _check(info)
    return info


def _stamp(info):
    if info is None:
        return None
    return (
        info.st_dev,
        info.st_ino,
        info.st_ctime_ns,
        info.st_mtime_ns,
        info.st_size,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
    )


def _verify_parent(path, parent):
    # A service can rename its own config directory during a save. A pinned
    # descriptor prevents following the replacement; do not report success
    # when the reviewed directory has left its expected location.
    with _directory(path.parent) as check:
        if not os.path.samestat(os.fstat(check), os.fstat(parent)) or _mount_id(
            check
        ) != _mount_id(parent):
            raise PermissionError("Configuration parent changed during the operation.")


def _unchanged(parent, name, expected):
    if _stamp(_snapshot(parent, name)) != _stamp(expected):
        raise PermissionError("Configuration changed during the operation.")


def _open(parent, name, expected, flags):
    fd = os.open(
        name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
    )
    try:
        if _stamp(os.fstat(fd)) != _stamp(expected):
            raise PermissionError("Configuration changed while opening it.")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _apply(fd, owner, mode):
    info = os.fstat(fd)
    if owner and (info.st_uid, info.st_gid) != owner:
        os.fchown(fd, *owner)
    if owner or stat.S_IMODE(info.st_mode) != mode:
        os.fchmod(fd, mode)
    after = os.fstat(fd)
    if (owner and (after.st_uid, after.st_gid) != owner) or stat.S_IMODE(
        after.st_mode
    ) != mode:
        raise PermissionError(
            "Storage did not retain the required configuration permissions."
        )


def read_config(path):
    path = _absolute(path)
    with _directory(path.parent) as parent:
        info = _snapshot(parent, path.name)
        if info is None:
            raise FileNotFoundError(path)
        try:
            with os.fdopen(_open(parent, path.name, info, os.O_RDONLY), "rb") as handle:
                data = handle.read(_LIMIT + 1)
                _unchanged(parent, path.name, info)
                if len(data) != info.st_size:
                    raise OSError("Incomplete configuration read.")
                return data
        except FileNotFoundError:
            # Only initial absence is first use. A vanished inspected target
            # must not silently select default databases or seed new settings.
            raise PermissionError("Configuration disappeared while reading.") from None


def _service_access(info, owner, mode):
    """Do not transfer a foreign file or give existing group bits to a new group."""
    if not owner:
        return (info.st_uid, info.st_gid), mode
    if info.st_uid == owner[0] and mode & stat.S_IRUSR:
        return (info.st_uid, info.st_gid), mode
    if info.st_uid != owner[0] and info.st_gid == owner[1] and mode & stat.S_IRGRP:
        return (info.st_uid, info.st_gid), mode
    if info.st_uid != os.geteuid() or not mode & stat.S_IRUSR:
        raise PermissionError("Settings ownership does not allow service access.")
    return owner, mode if info.st_gid == owner[1] else mode & 0o600


def restrict_config(
    path, *, private=False, owner=None, managed_owner=False, preserve_mount=False
):
    """Reconcile one known file. Only generated settings can change owners."""
    path = _absolute(path)
    try:
        with _directory(path.parent) as parent:
            info = _snapshot(parent, path.name)
            if info is None:
                return False
            mode = stat.S_IMODE(info.st_mode) & (0o600 if private else 0o660)
            original = (info.st_uid, info.st_gid)
            desired = original
            if managed_owner:
                desired, mode = _service_access(info, owner, mode)
            elif (
                owner
                and info.st_uid != owner[0]
                and (info.st_gid != owner[1] or not mode & stat.S_IRGRP)
            ):
                raise PermissionError(
                    "Removing public access would prevent the service reading its settings."
                )
            if mode == stat.S_IMODE(info.st_mode) and desired == original:
                return False
            fd = _open(parent, path.name, info, os.O_RDONLY)
            try:
                _verify_parent(path, parent)
                if (preserve_mount or desired != original) and _mount_id(
                    fd
                ) != _mount_id(parent):
                    raise PermissionError(
                        "Set managed ownership on the host for this mounted file."
                    )
                _unchanged(parent, path.name, info)
                _apply(fd, desired if desired != original else None, mode)
                _unchanged(parent, path.name, os.fstat(fd))
            finally:
                os.close(fd)
            return True
    except FileNotFoundError:
        return False


def _mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as handle:
        for line in handle:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise OSError("Cannot verify the configuration mount.")


def _replace_contents(fd, data):
    remaining = memoryview(data)
    offset = 0
    while remaining:
        written = os.pwrite(fd, remaining, offset)
        if written <= 0:
            raise OSError("Incomplete configuration write.")
        remaining = remaining[written:]
        offset += written
    os.ftruncate(fd, offset)
    os.fsync(fd)


def _write_mount(parent, name, info, data, owner, mode):
    """A file bind cannot be renamed. Keep the host inode and recover on I/O errors."""
    if owner != (info.st_uid, info.st_gid):
        raise PermissionError(
            "Set managed ownership on the host for this mounted file."
        )
    fd = _open(parent, name, info, os.O_RDWR)
    try:
        original = os.pread(fd, info.st_size, 0)
        if len(original) != info.st_size:
            raise OSError("Cannot retain previous mounted configuration.")
        _unchanged(parent, name, info)
        _apply(fd, None, mode)
        try:
            _replace_contents(fd, data)
        except OSError:
            _replace_contents(fd, original)
            raise
        _unchanged(parent, name, os.fstat(fd))
    finally:
        os.close(fd)


def _publish_new(parent, temporary, name):
    """A single no-replace rename never leaves a second link to a live secret."""
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError("Atomic first-use publication is unavailable.")
    if rename(
        parent, os.fsencode(temporary), parent, os.fsencode(name), 1
    ):  # RENAME_NOREPLACE
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def write_config(
    path,
    content,
    *,
    private=False,
    owner=None,
    exclusive=False,
    create_parent=False,
    atomic_only=False,
):
    """Publish complete bytes with private staging, preserving authorized group sharing."""
    path = _absolute(path)
    data = content.encode("utf-8") if isinstance(content, str) else content
    if len(data) > _LIMIT:
        raise ValueError("Configuration is too large.")
    with _directory(path.parent, create=create_parent, owner=owner) as parent:
        info = _snapshot(parent, path.name)
        mode = 0o600
        if info is not None:
            if exclusive:
                raise FileExistsError(path)
            mode = stat.S_IMODE(info.st_mode) & (0o600 if private else 0o660)
            owner, mode = _service_access(info, owner, mode)
            fd = _open(parent, path.name, info, os.O_PATH)
            try:
                if _mount_id(fd) != _mount_id(parent):
                    if atomic_only:
                        raise PermissionError(
                            "This configuration requires atomic replacement."
                        )
                    _verify_parent(path, parent)
                    _write_mount(parent, path.name, info, data, owner, mode)
                    return
            finally:
                os.close(fd)
        temporary = ".dumb-config-" + os.urandom(16).hex() + ".tmp"
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=parent,
        )
        try:
            _apply(fd, None, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
            _apply(fd, owner, mode)
            os.fsync(fd)
            _verify_parent(path, parent)
            _unchanged(parent, temporary, os.fstat(fd))
            if exclusive:
                # The filesystem arbitrates concurrent first-use attempts.
                # Losing initializers must see FileExistsError, not a stamp error.
                _publish_new(parent, temporary, path.name)
            else:
                _unchanged(parent, path.name, info)
                os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                try:
                    staged = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    staged = None
                if staged and os.path.samestat(staged, os.fstat(fd)):
                    os.unlink(temporary, dir_fd=parent)
            finally:
                os.close(fd)
        try:
            os.fsync(parent)
        except OSError:
            # Some network filesystems cannot fsync directories.
            pass


@contextmanager
def config_writer(path, **kwargs):
    """Render first; a serialization failure must not truncate live settings."""
    with io.StringIO(newline="") as output:
        yield output
        write_config(path, output.getvalue(), **kwargs)
