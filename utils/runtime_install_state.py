"""Strict controller-owned accepted runtime targets, never installation health.

Receipts survive disposable program directories and cache eviction. Their bytes
authorize an exact accepted target, so service-owned records are never adopted.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import parse_qsl, unquote, urlsplit

ROOT_NAME = "runtime-installations"
LOCK_NAME = ".lock"
FORMAT = 1
MAX_FILE_BYTES = 131072
MAX_ENTRIES = 64
SOURCE_SERVICES = frozenset(
    {
        "cleanuparr",
        "silo",
        "chaptarr",
        "audiobookshelf",
        "sabnzbd",
        "phalanx_db",
        "riven_backend",
        "riven_frontend",
        "dumb_frontend",
        "cli_debrid",
        "zilean",
    }
)
RELEASE_SERVICES = frozenset(
    {
        "bazarr",
        "sonarr",
        "radarr",
        "sportarr",
        "lidarr",
        "prowlarr",
        "readarr",
        "whisparr",
        "authelia",
        "altmount",
        "cloudflared",
        "decypharr",
        "zurg",
        "traefik",
    }
)
PACKAGE_SERVICES = frozenset({"plex", "jellyfin", "emby"})
SERVICES = SOURCE_SERVICES | RELEASE_SERVICES | PACKAGE_SERVICES
IDENTITY_FIELDS = frozenset(
    {
        "source_kind",
        "branch",
        "commit_sha",
        "version",
        "release_tag",
        "architecture",
        "package_url",
        "repo_owner",
        "repo_name",
    }
)
COMPATIBILITY_FIELDS = frozenset(
    {
        "system",
        "machine",
        "libc",
        "abi",
        "builder",
        "compatibility_patch",
        "toolchain",
        "node_major",
        "node_abi",
        "napi",
        "npm_version",
        "dotnet_major",
        "package_architecture",
        "go_version",
        "node_version",
        "pnpm_version",
        "cgo_enabled",
        "goos",
        "goarch",
        "build_flags",
        "source_modified",
        "python_version",
        "python_abi",
        "interpreter_sha256",
        "runtime_path",
        "image_origin_sha256",
    }
)
_HASH = re.compile(r"[a-f0-9]{64}")
_COMMIT = re.compile(r"[a-f0-9]{40}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+~-]{0,127}")
_NAME = re.compile(r"(?:" + "|".join(sorted(SERVICES)) + r")-[a-f0-9]{64}\.json")
_TEMPORARY = re.compile(r"\.receipt-[a-f0-9]{32}\.tmp")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class RuntimeInstallStateError(ValueError):
    """Existing authority is unsafe, unavailable, busy or changed."""


def _unavailable():
    return RuntimeInstallStateError(
        "Runtime installation authority is unavailable. Preserve its private "
        "records and review controller ownership, permissions and storage."
    )


def _changed():
    return RuntimeInstallStateError(
        "Runtime installation authority changed during the operation. "
        "Preserve existing records and retry after reviewing storage."
    )


def _text(value, maximum=512, *, empty=False):
    return (
        isinstance(value, str)
        and (empty or bool(value))
        and len(value) <= maximum
        and value == value.strip()
        and all(character.isprintable() for character in value)
    )


def _path(value):
    value = os.fspath(value)
    path = Path(value)
    if (
        not _text(value, 4096)
        or not path.is_absolute()
        or path == Path("/")
        or ".." in path.parts
        or str(path) != value
    ):
        raise ValueError("Invalid runtime authority path.")
    return value


def _selector(service, value):
    if service != "plex":
        return _text(value, 4096)
    return (
        isinstance(value, dict)
        and set(value) == {"pinned_version", "channel", "distro", "authenticated"}
        and _text(value["pinned_version"], 128, empty=True)
        and (
            not value["pinned_version"]
            or _TOKEN.fullmatch(value["pinned_version"]) is not None
        )
        and type(value["channel"]) is int
        and value["channel"] in {8, 16}
        and value["distro"] == "debian"
        and type(value["authenticated"]) is bool
    )


def _package_url(service, value, identity=None):
    if not _text(value, 2048) or not value.isascii():
        return False
    parsed = urlsplit(value)
    decoded = unquote(parsed.path)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.port not in {None, 443}
        or ".." in decoded.split("/")
        or "//" in decoded
        or any(ord(char) < 32 for char in decoded)
    ):
        return False
    if service != "plex":
        if parsed.hostname == "github.com" and not parsed.query:
            parts = decoded.split("/")
            if len(parts) < 7 or parts[3:5] != ["releases", "download"]:
                return False
            if (
                identity
                and identity.get("repo_owner")
                and parts[1].lower() != identity["repo_owner"].lower()
            ):
                return False
            if (
                identity
                and identity.get("repo_name")
                and parts[2].lower() != identity["repo_name"].lower()
            ):
                return False
            return service in RELEASE_SERVICES | {"emby", "bazarr"}
        if service in {"sonarr", "radarr", "lidarr", "prowlarr", "readarr", "whisparr"}:
            query = parse_qsl(parsed.query, keep_blank_values=True)
            return (
                parsed.hostname in {f"{service}.servarr.com", f"services.{service}.tv"}
                and parsed.path.startswith(("/v1/update/", "/v1/download/"))
                and all(
                    key in {"version", "os", "runtime", "arch"} and _text(item, 256)
                    for key, item in query
                )
            )
        return (
            service == "emby" and parsed.hostname == "emby.media" and not parsed.query
        )
    return (
        parsed.scheme == "https"
        and parsed.netloc == "downloads.plex.tv"
        and not parsed.query
        and not parsed.fragment
        and not parsed.username
        and not parsed.password
        and parsed.path.startswith("/plex-media-server-new/")
        and parsed.path.endswith(".deb")
        and "%" not in parsed.path
        and ".." not in parsed.path.split("/")
        and "//" not in parsed.path
    )


def _branch(value):
    return (
        _text(value, 255)
        and not value.startswith(("-", "/", "."))
        and not value.endswith(("/", "."))
        and not any(character.isspace() for character in value)
        and not any(character in value for character in "~^:?*[\\")
        and ".." not in value
        and "@{" not in value
        and value != "@"
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
    )


def _identity(service, value):
    fields = IDENTITY_FIELDS
    if service == "audiobookshelf" and isinstance(value, dict):
        client = {"client_release", "client_sha256"}
        if client.intersection(value) or str(value.get("version", "")).startswith("3."):
            if (
                not str(value.get("version", "")).startswith("3.")
                or not re.fullmatch(
                    r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?",
                    str(value.get("client_release", "")),
                )
                or not _HASH.fullmatch(str(value.get("client_sha256", "")))
            ):
                return False
            fields = fields | client
    if (
        not isinstance(value, dict)
        or not value
        or set(value) - fields
        or not all(_text(item, 2048, empty=True) for item in value.values())
    ):
        return False
    for key, item in value.items():
        if key == "package_url":
            if not _package_url(service, item, value):
                return False
        elif key == "commit_sha":
            if _COMMIT.fullmatch(item) is None:
                return False
        elif key == "branch":
            if item and not _branch(item):
                return False
        elif key == "release_tag":
            if item and (
                not _text(item, 255)
                or (service not in RELEASE_SERVICES and _TOKEN.fullmatch(item) is None)
            ):
                return False
        elif key == "version" and service in {"jellyfin", "emby"}:
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:~_-]{0,127}", item) is None:
                return False
        elif _TOKEN.fullmatch(item) is None:
            return False
    if service in SOURCE_SERVICES:
        kind = value.get("source_kind")
        if service != "silo" and not value.get("version"):
            return False
        if kind == "release":
            return (
                service != "silo"
                and bool(value.get("release_tag"))
                and not value.get("branch")
                and _COMMIT.fullmatch(value.get("commit_sha", "")) is not None
            )
        return (
            kind in {"commit", "branch"}
            and not value.get("release_tag")
            and _COMMIT.fullmatch(value.get("commit_sha", "")) is not None
            and (
                bool(value.get("branch"))
                if value["source_kind"] == "branch"
                else not value.get("branch")
            )
        )
    return value.get("source_kind") == (
        "release" if service in RELEASE_SERVICES else "package"
    ) and bool(value.get("version"))


def _packages(service, values):
    if values is None:
        return True
    if (
        service != "jellyfin"
        or not isinstance(values, list)
        or not 1 <= len(values) <= 96
    ):
        return False
    seen = set()
    for package in values:
        if not isinstance(package, dict) or set(package) != {
            "name",
            "version",
            "architecture",
            "url",
            "sha256",
        }:
            return False
        if not all(isinstance(value, str) for value in package.values()):
            return False
        name = package["name"]
        if re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,127}", name) is None or name in seen:
            return False
        seen.add(name)
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:~_-]{0,127}", package["version"])
            is None
            or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", package["architecture"])
            is None
            or _HASH.fullmatch(package["sha256"]) is None
        ):
            return False
        address = package["url"]
        if not _text(address, 2048) or not address.isascii():
            return False
        url = urlsplit(address)
        host = url.hostname or ""
        if (
            url.scheme not in {"http", "https"}
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.port not in {None, 80, 443}
            or ".." in unquote(url.path).split("/")
            or not (
                host
                in {
                    "repo.jellyfin.org",
                    "deb.debian.org",
                    "security.debian.org",
                    "ftp.debian.org",
                    "ports.ubuntu.com",
                    "archive.ubuntu.com",
                    "security.ubuntu.com",
                }
                or host.endswith(".archive.ubuntu.com")
            )
        ):
            return False
    return True


def _compatibility(value):
    return (
        isinstance(value, dict)
        and bool(value)
        and not set(value) - COMPATIBILITY_FIELDS
        and all(
            (
                type(item) is int and 0 <= item <= 65535
                if key
                in {
                    "node_major",
                    "node_abi",
                    "napi",
                    "dotnet_major",
                    "compatibility_patch",
                }
                and not isinstance(item, str)
                else _text(item, 1024, empty=key == "build_flags")
            )
            for key, item in value.items()
        )
    )


def _validate_record(value):
    fields = {
        "format",
        "service_key",
        "runtime_dir",
        "selector",
        "identity",
        "compatibility",
        "cache_key",
        "artifact_manifest_sha256",
        "package_sha256",
        "updated_at",
    }
    if (
        not isinstance(value, dict)
        or set(value) - {"packages"} != fields
        or type(value["format"]) is not int
        or value["format"] != FORMAT
        or not isinstance(value["service_key"], str)
        or value["service_key"] not in SERVICES
        or _path(value["runtime_dir"]) != value["runtime_dir"]
        or not _selector(value["service_key"], value["selector"])
        or not _identity(value["service_key"], value["identity"])
        or not _compatibility(value["compatibility"])
        or not _packages(value["service_key"], value.get("packages"))
        or any(
            value[name] is not None
            and (
                not isinstance(value[name], str) or _HASH.fullmatch(value[name]) is None
            )
            for name in ("cache_key", "artifact_manifest_sha256", "package_sha256")
        )
        or type(value["updated_at"]) is not int
        or not 0 < value["updated_at"] < 2**63
    ):
        raise ValueError("Invalid runtime installation receipt.")


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate runtime receipt field.")
        value[key] = item
    return value


def _mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise _unavailable()


def _stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _node(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)


@contextmanager
def _persistence_work():
    from utils.installation_backup import installation_persistence_work

    with installation_persistence_work("Runtime installation authority") as admitted:
        if not admitted:
            raise RuntimeInstallStateError(
                "Installation backup or recovery currently owns persistence."
            )
        yield


class RuntimeInstallState:
    @staticmethod
    def validate_target(service_key, selector, identity, compatibility):
        """Validate incoming target metadata before download or native probing."""
        try:
            if (
                service_key not in SERVICES
                or not _selector(service_key, selector)
                or not _identity(service_key, identity)
                or not _compatibility(compatibility)
            ):
                raise _unavailable()
        except (ValueError, TypeError):
            raise _unavailable() from None

    def __init__(self, config_path, *, persistence_work=None, clock=time.time):
        try:
            self.config_path = Path(_path(config_path))
            if self.config_path.parent == Path("/"):
                raise ValueError("Configuration requires its own directory.")
        except (ValueError, TypeError):
            raise _unavailable() from None
        self.parent = self.config_path.parent
        self.persistence_work = persistence_work or _persistence_work
        self.clock = clock

    @staticmethod
    def _name(service_key, runtime_dir):
        if not isinstance(service_key, str) or service_key not in SERVICES:
            raise ValueError("Unsupported runtime receipt service.")
        path = _path(runtime_dir)
        return f"{service_key}-{hashlib.sha256(path.encode()).hexdigest()}.json"

    def _parent_fd(self):
        current = os.open("/", _DIRECTORY_FLAGS)
        try:
            for part in self.parent.parts[1:]:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=current)
                os.close(current)
                current = child
            return os.dup(current)
        finally:
            os.close(current)

    @staticmethod
    def _directory_info(parent, root):
        info = os.fstat(root)
        if (
            not stat.S_ISDIR(info.st_mode)
            or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
            or stat.S_IMODE(info.st_mode) != 0o700
            or _mount_id(root) != _mount_id(parent)
        ):
            raise _unavailable()
        return info

    @contextmanager
    def _directory(self, create):
        parent, root = self._parent_fd(), None
        created = False
        try:
            if create:
                try:
                    os.mkdir(ROOT_NAME, 0o700, dir_fd=parent)
                    created = True
                except FileExistsError:
                    pass
            try:
                root = os.open(ROOT_NAME, _DIRECTORY_FLAGS, dir_fd=parent)
            except FileNotFoundError:
                if create:
                    raise
            if root is not None:
                if created:
                    if os.fstat(root).st_uid != os.geteuid():
                        raise _unavailable()
                    os.fchown(root, os.geteuid(), os.getegid())
                    os.fchmod(root, 0o700)
                    os.fsync(parent)
                self._directory_info(parent, root)
            yield parent, root
        finally:
            if root is not None:
                os.close(root)
            os.close(parent)

    @staticmethod
    def _file(descriptor, root, *, lock=False):
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > (0 if lock else MAX_FILE_BYTES)
            or _mount_id(descriptor) != _mount_id(root)
        ):
            raise _unavailable()
        return info

    def _binding(self, parent, root, lock):
        fresh = self._parent_fd()
        try:
            if _node(os.fstat(parent)) != _node(os.fstat(fresh)) or _mount_id(
                parent
            ) != _mount_id(fresh):
                raise _changed()
        finally:
            os.close(fresh)
        try:
            named = os.stat(ROOT_NAME, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if root is None:
                return
            raise _changed() from None
        if root is None:
            raise _changed()
        if _node(named) != _node(self._directory_info(parent, root)):
            raise _changed()
        if lock is None:
            if os.listdir(root):
                raise _changed()
        elif _stamp(os.stat(LOCK_NAME, dir_fd=root, follow_symlinks=False)) != _stamp(
            self._file(lock, root, lock=True)
        ):
            raise _changed()

    @contextmanager
    def _lock(self, root, create):
        descriptor = None
        try:
            try:
                descriptor = os.open(
                    LOCK_NAME,
                    _FILE_FLAGS | (os.O_RDWR if create else os.O_RDONLY),
                    dir_fd=root,
                )
            except FileNotFoundError:
                if create:
                    try:
                        descriptor = os.open(
                            LOCK_NAME,
                            _FILE_FLAGS | os.O_RDWR | os.O_CREAT | os.O_EXCL,
                            0o600,
                            dir_fd=root,
                        )
                        os.fchown(descriptor, os.geteuid(), os.getegid())
                        os.fchmod(descriptor, 0o600)
                        os.fsync(descriptor)
                        os.fsync(root)
                    except FileExistsError:
                        descriptor = os.open(
                            LOCK_NAME, _FILE_FLAGS | os.O_RDWR, dir_fd=root
                        )
            if descriptor is None:
                if os.listdir(root):
                    raise _unavailable()
                yield None
                return
            self._file(descriptor, root, lock=True)
            deadline = time.monotonic() + 2
            operation = fcntl.LOCK_EX if create else fcntl.LOCK_SH
            while True:
                try:
                    fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeInstallStateError(
                            "Runtime installation authority is busy. Retry later."
                        ) from None
                    time.sleep(0.01)
            self._scan(root)
            yield descriptor
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _read(self, root, name):
        try:
            descriptor = os.open(name, _FILE_FLAGS | os.O_RDONLY, dir_fd=root)
        except FileNotFoundError:
            return None, None
        try:
            before = self._file(descriptor, root)
            with os.fdopen(os.dup(descriptor), "rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
            if (
                len(raw) != before.st_size
                or _stamp(before) != _stamp(os.fstat(descriptor))
                or _stamp(before)
                != _stamp(os.stat(name, dir_fd=root, follow_symlinks=False))
            ):
                raise _changed()
            value = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
            )
            _validate_record(value)
            if self._name(value["service_key"], value["runtime_dir"]) != name:
                raise _unavailable()
            if _stamp(before) != _stamp(os.fstat(descriptor)) or _stamp(
                before
            ) != _stamp(os.stat(name, dir_fd=root, follow_symlinks=False)):
                raise _changed()
            return value, _stamp(before)
        finally:
            os.close(descriptor)

    def _scan(self, root):
        names = os.listdir(root)
        if len(names) > MAX_ENTRIES:
            raise _unavailable()
        for name in names:
            if _NAME.fullmatch(name):
                if self._read(root, name)[0] is None:
                    raise _changed()
            elif name == LOCK_NAME or _TEMPORARY.fullmatch(name):
                descriptor = os.open(name, _FILE_FLAGS | os.O_RDONLY, dir_fd=root)
                try:
                    self._file(descriptor, root, lock=name == LOCK_NAME)
                finally:
                    os.close(descriptor)
            else:
                raise _unavailable()

    def read(self, service_key, runtime_dir):
        try:
            name = self._name(service_key, runtime_dir)
            with self._directory(False) as (parent, root):
                if root is None:
                    self._binding(parent, root, None)
                    return None
                before = _stamp(os.fstat(root))
                with self._lock(root, False) as lock:
                    value = self._read(root, name)[0] if lock is not None else None
                    self._binding(parent, root, lock)
                    if before != _stamp(os.fstat(root)):
                        raise _changed()
                    return copy.deepcopy(value)
        except RuntimeInstallStateError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise _unavailable() from None

    def _write(self, parent, root, lock, name, value, expected):
        raw = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(raw) > MAX_FILE_BYTES:
            raise _unavailable()
        temporary = f".receipt-{secrets.token_hex(16)}.tmp"
        descriptor = os.open(
            temporary,
            _FILE_FLAGS | os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=root,
        )
        try:
            os.fchown(descriptor, os.geteuid(), os.getegid())
            os.fchmod(descriptor, 0o600)
            with os.fdopen(os.dup(descriptor), "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            self._binding(parent, root, lock)
            try:
                current = _stamp(os.stat(name, dir_fd=root, follow_symlinks=False))
            except FileNotFoundError:
                current = None
            if current != expected or _stamp(
                os.stat(temporary, dir_fd=root, follow_symlinks=False)
            ) != _stamp(self._file(descriptor, root)):
                raise _changed()
            os.replace(temporary, name, src_dir_fd=root, dst_dir_fd=root)
            if _stamp(os.stat(name, dir_fd=root, follow_symlinks=False)) != _stamp(
                self._file(descriptor, root)
            ):
                raise _changed()
            self._binding(parent, root, lock)
            os.fsync(root)
        finally:
            try:
                named = os.stat(temporary, dir_fd=root, follow_symlinks=False)
                if (named.st_dev, named.st_ino) == (
                    os.fstat(descriptor).st_dev,
                    os.fstat(descriptor).st_ino,
                ):
                    os.unlink(temporary, dir_fd=root)
            except FileNotFoundError:
                pass
            os.close(descriptor)

    def write(
        self,
        service_key,
        runtime_dir,
        *,
        selector,
        identity,
        compatibility,
        cache_key=None,
        artifact_manifest_sha256=None,
        package_sha256=None,
        packages=None,
    ):
        try:
            name = self._name(service_key, runtime_dir)
            value = copy.deepcopy(
                {
                    "format": FORMAT,
                    "service_key": service_key,
                    "runtime_dir": _path(runtime_dir),
                    "selector": selector,
                    "identity": identity,
                    "compatibility": compatibility,
                    "cache_key": cache_key,
                    "artifact_manifest_sha256": artifact_manifest_sha256,
                    "package_sha256": package_sha256,
                    "updated_at": int(self.clock()),
                }
            )
            if packages is not None:
                value["packages"] = copy.deepcopy(packages)
            _validate_record(value)
            with self.persistence_work():
                with self._directory(True) as (parent, root):
                    with self._lock(root, True) as lock:
                        _, expected = self._read(root, name)
                        if len(os.listdir(root)) >= MAX_ENTRIES:
                            raise _unavailable()
                        self._binding(parent, root, lock)
                        self._write(parent, root, lock, name, value, expected)
            return copy.deepcopy(value)
        except RuntimeInstallStateError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise _unavailable() from None

    def validate_root(self):
        """Read-only startup protection; never chown or rewrite authority."""
        try:
            with self._directory(False) as (parent, root):
                if root is None:
                    self._binding(parent, root, None)
                    return
                before = _stamp(os.fstat(root))
                with self._lock(root, False) as lock:
                    self._binding(parent, root, lock)
                    if before != _stamp(os.fstat(root)):
                        raise _changed()
        except RuntimeInstallStateError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise _unavailable() from None


def validate_packages(service_key, packages):
    """Validate exact package descriptors before retained-URL acquisition."""
    try:
        if not _packages(service_key, packages):
            raise _unavailable()
    except (ValueError, TypeError):
        raise _unavailable() from None


def validate_target(service_key, selector, identity, compatibility):
    """Public pure preflight shared by service-specific adapters."""
    RuntimeInstallState.validate_target(service_key, selector, identity, compatibility)


def validate_runtime_installations(config_root, owner_uid, owner_gid):
    """Return the startup dispatcher contract without adopting service owners."""
    try:
        if (owner_uid, owner_gid) != (os.geteuid(), os.getegid()):
            raise _unavailable()
        RuntimeInstallState(Path(config_root) / "dumb_config.json").validate_root()
        return True, None
    except (RuntimeInstallStateError, OSError, ValueError, TypeError):
        return False, str(_unavailable())
