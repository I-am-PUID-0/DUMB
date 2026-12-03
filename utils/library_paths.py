"""Bounded, read-only folder navigation in the managed DUMB namespace."""

import errno
import os
from pathlib import Path
import queue
import threading

from utils.arrangement_catalog import MEDIA_KEYS

_BLOCKED = {"config", "dev", "etc", "proc", "root", "run", "sys"}
_ERRORS = {
    "invalid_path": "Choose an absolute directory path without traversal or hidden folders.",
    "invalid_resource": "Choose a configured managed media server.",
    "external_resource": "External media servers use a different filesystem; enter their paths manually.",
    "path_forbidden": "This directory is outside media folder navigation.",
    "path_permission": "DUMB cannot read or search this directory.",
    "path_missing": "The directory is unavailable or no longer exists inside DUMB.",
    "path_busy": "Folder navigation is busy waiting for filesystem responses. Retry later.",
    "path_timeout": "The filesystem did not respond in time. Check the mount before retrying.",
    "path_unavailable": "The filesystem is unavailable. Check the mount before retrying.",
}


class LibraryPathError(ValueError):
    def __init__(self, status_code, code):
        self.status_code, self.code = status_code, code
        super().__init__(_ERRORS[code])


def _path(value):
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or len(value) > 4096
        or len(Path(value).parts) > 128
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(part in {".", ".."} for part in value.split("/"))
    ):
        raise LibraryPathError(400, "invalid_path")
    normalized = os.path.normpath(value)
    parts = Path(normalized).parts[1:]
    if any(part.startswith(".") for part in parts) or (parts and parts[0] in _BLOCKED):
        raise LibraryPathError(403, "path_forbidden")
    return normalized


def _resource(config, identifier):
    if isinstance(identifier, str) and identifier.startswith("external"):
        raise LibraryPathError(409, "external_resource")
    if not isinstance(identifier, str) or len(identifier) > 128:
        raise LibraryPathError(400, "invalid_resource")
    key, separator, instance = identifier.partition(".")
    service = config.get(key)
    if key not in MEDIA_KEYS or not isinstance(service, dict):
        raise LibraryPathError(400, "invalid_resource")
    if separator:
        service = (service.get("instances") or {}).get(instance)
    if not isinstance(service, dict) or not service.get("process_name"):
        raise LibraryPathError(400, "invalid_resource")
    return identifier


def _scan(path, limit):
    canonical = Path(_path(os.path.realpath(path)))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    try:
        for component in canonical.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return _entries(path, canonical, descriptor, limit)
    finally:
        os.close(descriptor)


def _entries(path, canonical, descriptor, limit):
    rows, truncated = [], False
    with os.scandir(descriptor) as entries:
        for inspected, entry in enumerate(entries):
            if inspected >= 4096 or len(rows) >= limit:
                truncated = True
                break
            if entry.name.startswith(".") or any(
                ord(char) < 32 or ord(char) == 127 for char in entry.name
            ):
                continue
            candidate = os.path.join(path, entry.name)
            try:
                _path(candidate)
                if entry.is_symlink():
                    _path(os.path.realpath(os.path.join(canonical, entry.name)))
                if not entry.is_dir(follow_symlinks=True):
                    continue
            except (LibraryPathError, FileNotFoundError):
                continue
            rows.append({"name": entry.name, "path": candidate})
    return {
        "path": path,
        "parent_path": os.path.dirname(path) if path != "/" else None,
        "entries": sorted(rows, key=lambda row: row["name"].casefold()),
        "truncated": truncated,
    }


class LibraryPathBrowser:
    def __init__(self, workers=4, timeout=4.0):
        self.slots = threading.BoundedSemaphore(workers)
        self.timeout = timeout

    def browse(self, config, resource_id, path=None, limit=100):
        resource_id = _resource(config, resource_id)
        path = _path("/mnt" if path is None else path)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise LibraryPathError(400, "invalid_path")
        if not self.slots.acquire(blocking=False):
            raise LibraryPathError(429, "path_busy")
        output = queue.Queue(maxsize=1)

        def worker():
            try:
                result = _scan(path, limit)
            except LibraryPathError as error:
                result = error
            except OSError as error:
                code, status = {
                    errno.EACCES: ("path_permission", 403),
                    errno.EPERM: ("path_permission", 403),
                    errno.ENOENT: ("path_missing", 404),
                    errno.ENOTDIR: ("invalid_path", 400),
                }.get(error.errno, ("path_unavailable", 503))
                result = LibraryPathError(status, code)
            except (ValueError, TypeError):
                result = LibraryPathError(503, "path_unavailable")
            finally:
                self.slots.release()
            output.put(result)

        try:
            threading.Thread(
                target=worker, name="setup-library-paths", daemon=True
            ).start()
        except RuntimeError:
            self.slots.release()
            raise LibraryPathError(503, "path_unavailable") from None
        try:
            result = output.get(timeout=self.timeout)
        except queue.Empty:
            raise LibraryPathError(504, "path_timeout") from None
        if isinstance(result, LibraryPathError):
            raise result
        roots, seen = [], set()
        for label, value in (
            ("Mounted media", "/mnt"),
            ("Data", config.get("data_root") or "/data"),
            ("Media", "/media"),
            ("Container folders", "/"),
        ):
            try:
                value = _path(value)
            except LibraryPathError:
                continue
            if value not in seen:
                roots.append({"label": label, "path": value})
                seen.add(value)
        return {"resource_id": resource_id, **result, "roots": roots}


LIBRARY_PATH_BROWSER = LibraryPathBrowser()
