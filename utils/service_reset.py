"""Guarded service/instance reset and removal planning.

The reset workflow deliberately owns only DUMB configuration and paths that can
be attributed to one configured service.  Media mounts, symlink libraries,
shared caches, and PostgreSQL databases are outside this boundary.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from utils.config_write_lock import CONFIGURATION_WRITE_LOCK
from utils.service_lifecycle import ServiceLifecycleBusy

# API routes supply the persistent auth secret; keep direct helper calls opaque too.
_PROCESS_SERVICE_RESET_TOKEN_SECRET = secrets.token_bytes(32)


class ServiceResetError(ValueError):
    """Raised when a requested reset cannot be performed safely."""


_NAVIDROME_RECOVERY_DIRECTORY = ".dumb-navidrome-recovery"
_NAVIDROME_RECOVERY_FORMAT = 1
_NAVIDROME_RECOVERY_MANIFEST = "manifest.json"
_NAVIDROME_RECOVERY_JOURNAL_NAME = re.compile(r"^[0-9a-f]{32}$")
_NAVIDROME_RECOVERY_SNAPSHOT_NAME = re.compile(r"^database-[0-9]{4}$")


PROTECTED_SERVICE_KEYS = {"dumb", "dumb_api_service", "dumb_frontend"}
PROTECTED_PATHS = {
    "/",
    "/config",
    "/data",
    "/log",
    "/cache",
    "/mnt",
    "/mnt/debrid",
    "/dumb",
    "/utils",
    "/usr",
    "/opt",
    "/etc",
    "/var",
}
DIRECTORY_FIELDS = ("config_dir", "install_dir")
FILE_FIELDS = ("config_file", "log_file", "access_log_file")
IDENTITY_FIELDS = {
    "process_name",
    "port",
    "frontend_port",
    "backend_port",
    "jellyfin_port",
    "audiobookshelf_port",
    "runtime_dir",
    "config_dir",
    "install_dir",
    "config_file",
    "log_file",
    "access_log_file",
    "mount_dir",
    "mount_name",
    "cache_dir",
    "zurg_config_file",
    "key_type",
}

# Persistent locations created by utils.user_management.migrate_symlinks().
# These are data/config/runtime roots, not media-library or mount roots.
PERSISTENT_DATA_NAMES = {
    "riven_backend": "riven",
    "postgres": "postgres",
    "pgadmin": "pgadmin",
    "zilean": "zilean",
    "cli_debrid": "cli_debrid",
    "cli_battery": "cli_debrid",
    "phalanx_db": "phalanx_db",
    "decypharr": "decypharr",
    "infinidysk": "infinidysk",
    "plex": "plex",
    "tautulli": "tautulli",
    "bazarr": "bazarr",
    "seerr": "seerr",
    "jellyfin": "jellyfin",
    "silo": "silo",
    "emby": "emby",
    "sonarr": "sonarr",
    "radarr": "radarr",
    "sportarr": "sportarr",
    "lidarr": "lidarr",
    "prowlarr": "prowlarr",
    "whisparr": "whisparr",
    "traefik": "traefik",
    "traefik_proxy_admin": "traefik_proxy_admin",
    "cloudflared": "cloudflared",
    "neutarr": "neutarr",
    "cleanuparr": "cleanuparr",
    "profilarr": "profilarr",
    "pulsarr": "pulsarr",
    "maintainerr": "maintainerr",
    "aiostreams": "aiostreams",
    "audiobookshelf": "audiobookshelf",
    "chaptarr": "chaptarr",
    "sabnzbd": "sabnzbd",
    "mediastorm": "mediastorm",
    "altmount": "altmount",
}


def _directory_fields(service_key: str) -> tuple[str, ...]:
    if service_key == "sabnzbd":
        # Native folders can contain downloads and their resumable queue state.
        # Even explicit service-file removal owns only the installed runtime.
        return ("runtime_dir",)
    if service_key == "audiobookshelf":
        return (*DIRECTORY_FIELDS, "runtime_dir", "metadata_dir")
    if service_key in {"chaptarr", "cleanuparr"}:
        return (*DIRECTORY_FIELDS, "runtime_dir")
    if service_key == "silo":
        return (*DIRECTORY_FIELDS, "runtime_dir")
    if service_key in {"navidrome", "kavita"}:
        return ("runtime_dir", *DIRECTORY_FIELDS)
    return DIRECTORY_FIELDS


def _normalized_absolute(path: str) -> str:
    value = os.path.normpath(str(path or "").strip())
    if not value.startswith("/"):
        raise ServiceResetError("Managed cleanup paths must be absolute.")
    return value


def _is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def _path_exists(path: str) -> bool:
    return os.path.lexists(path) or os.path.exists(os.path.realpath(path))


def _safe_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


def _load_defaults(config_manager) -> dict[str, Any]:
    try:
        with open(config_manager.default_config_path, "r", encoding="utf-8") as handle:
            defaults = json.load(handle)
    except (OSError, json.JSONDecodeError) as error:
        raise ServiceResetError(
            "DUMB's default configuration is unavailable."
        ) from error
    if not isinstance(defaults, dict):
        raise ServiceResetError("DUMB's default configuration is invalid.")
    return defaults


def _resolve_service(config_manager, process_name: str) -> dict[str, Any]:
    requested = str(process_name or "").strip()
    if not requested:
        raise ServiceResetError("process_name is required.")
    service_key, instance_name = config_manager.find_key_for_process(requested)
    if not service_key or service_key in PROTECTED_SERVICE_KEYS:
        raise ServiceResetError("This DUMB control-plane service cannot be reset here.")

    section = config_manager.config.get(service_key)
    if not isinstance(section, dict):
        raise ServiceResetError("Service configuration was not found.")
    if instance_name is not None:
        instances = section.get("instances")
        current = instances.get(instance_name) if isinstance(instances, dict) else None
    else:
        current = section
    if not isinstance(current, dict) or current.get("process_name") != requested:
        raise ServiceResetError("Service configuration changed; refresh and try again.")
    return {
        "process_name": requested,
        "service_key": service_key,
        "instance_name": instance_name,
        "section": section,
        "current": current,
    }


def _default_template(
    defaults: dict[str, Any], resolved: dict[str, Any]
) -> tuple[str | None, dict[str, Any]]:
    service_key = resolved["service_key"]
    default_section = defaults.get(service_key)
    if not isinstance(default_section, dict):
        raise ServiceResetError("No reset template is available for this service.")
    if resolved["instance_name"] is None:
        return None, copy.deepcopy(default_section)

    default_instances = default_section.get("instances")
    if not isinstance(default_instances, dict) or not default_instances:
        raise ServiceResetError(
            "No instance reset template is available for this service."
        )
    template_name, template = next(iter(default_instances.items()))
    if not isinstance(template, dict):
        raise ServiceResetError("The instance reset template is invalid.")
    return template_name, copy.deepcopy(template)


def _replace_template_values(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        updated = value
        for old, new in sorted(
            replacements.items(), key=lambda item: len(item[0]), reverse=True
        ):
            if old:
                updated = updated.replace(old, new)
        return updated
    if isinstance(value, list):
        return [_replace_template_values(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            key: _replace_template_values(item, replacements)
            for key, item in value.items()
        }
    return value


def _reset_instance_config(
    template: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    replacements: dict[str, str] = {}
    for field in IDENTITY_FIELDS:
        old = template.get(field)
        new = current.get(field)
        if isinstance(old, str) and isinstance(new, str) and old != new:
            replacements[old] = new
    reset = _replace_template_values(template, replacements)
    for field in IDENTITY_FIELDS:
        if field in current:
            reset[field] = copy.deepcopy(current[field])
    reset["enabled"] = False
    return reset


def _configured_entries(config: dict[str, Any]):
    for service_key, section in config.items():
        if not isinstance(section, dict):
            continue
        instances = section.get("instances")
        if isinstance(instances, dict):
            for instance_name, instance in instances.items():
                if isinstance(instance, dict):
                    yield service_key, instance_name, instance
        elif section.get("process_name"):
            yield service_key, None, section


def _default_owned_roots(defaults: dict[str, Any], service_key: str) -> list[str]:
    section = defaults.get(service_key)
    if not isinstance(section, dict):
        return []
    instances = section.get("instances")
    template = (
        next(iter(instances.values()), {})
        if isinstance(instances, dict) and instances
        else section
    )
    roots = []
    for field in _directory_fields(service_key):
        value = template.get(field) if isinstance(template, dict) else None
        if not isinstance(value, str) or not value.startswith("/"):
            continue
        normalized = _normalized_absolute(value)
        if isinstance(instances, dict):
            normalized = os.path.dirname(normalized)
        roots.append(normalized)
    return roots


def _persistent_data_path(
    config: dict[str, Any],
    service_key: str,
    instance_name: str | None,
    current: dict[str, Any],
) -> str | None:
    data_root = str(config.get("data_root") or "/data").strip() or "/data"
    if not data_root.startswith("/"):
        return None
    if service_key == "zurg":
        config_dir = str(current.get("config_dir") or "").strip()
        leaf = os.path.basename(config_dir.rstrip("/"))
        return os.path.join(data_root, f"zurg_{leaf}") if leaf else None
    if service_key == "infinidysk":
        config_dir = str(current.get("config_dir") or "").strip()
        leaf = os.path.basename(config_dir.rstrip("/"))
        return os.path.join(data_root, leaf or "infinidysk")
    name = PERSISTENT_DATA_NAMES.get(service_key)
    if not name:
        return None
    base = os.path.join(data_root, name)
    if instance_name is None:
        return base
    config_dir = str(current.get("config_dir") or "").strip()
    leaf = os.path.basename(config_dir.rstrip("/"))
    return os.path.join(base, leaf) if leaf else None


def _other_owned_roots(
    config: dict[str, Any], selected_process: str
) -> list[tuple[str, str]]:
    roots: list[tuple[str, str]] = []
    for service_key, instance_name, entry in _configured_entries(config):
        process_name = str(entry.get("process_name") or "").strip()
        if not process_name or process_name == selected_process:
            continue
        # Read extra application-owned paths for exclusion only; this does
        # not authorize deleting these fields for services without a policy.
        for field in (*DIRECTORY_FIELDS, "runtime_dir", "metadata_dir"):
            path = entry.get(field)
            if isinstance(path, str) and path.startswith("/"):
                roots.append(
                    (process_name, os.path.realpath(_normalized_absolute(path)))
                )
        persistent = _persistent_data_path(config, service_key, instance_name, entry)
        if persistent:
            roots.append(
                (process_name, os.path.realpath(_normalized_absolute(persistent)))
            )
        if service_key == "navidrome":
            from utils.navidrome_settings import navidrome_database_path

            try:
                database_path = navidrome_database_path(entry)
            except (OSError, TypeError, ValueError):
                database_path = None
            if database_path is not None:
                try:
                    database_parent = _normalized_absolute(str(database_path.parent))
                except ServiceResetError:
                    continue
                roots.append((process_name, os.path.realpath(database_parent)))
    return roots


def _is_shared_directory(
    path: str,
    other_roots: list[tuple[str, str]],
    *,
    protect_ancestor_roots: bool = False,
) -> list[str]:
    resolved = os.path.realpath(path)
    owners = []
    for process_name, other in other_roots:
        if (
            resolved == other
            or _is_within(other, resolved)
            or (protect_ancestor_roots and _is_within(resolved, other))
        ):
            owners.append(process_name)
    return sorted(set(owners))


def _navidrome_database_root(data_root: Any) -> str | None:
    try:
        root = _normalized_absolute(data_root or "/data")
    except ServiceResetError:
        return None
    if root == "/":
        return None

    container_roots = {"/config", "/data"}
    extra_protected_roots = {
        "/bin",
        "/boot",
        "/dev",
        "/lib",
        "/lib64",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/sys",
    }
    if any(
        protected != "/"
        and protected not in container_roots
        and (root == protected or _is_within(root, protected))
        for protected in PROTECTED_PATHS | extra_protected_roots
    ):
        return None
    if os.path.realpath(root) != root:
        return None

    database_root = _normalized_absolute(os.path.join(root, "navidrome"))
    if (
        database_root in PROTECTED_PATHS
        or os.path.realpath(database_root) != database_root
    ):
        return None
    return database_root


def _navidrome_external_database_targets(
    service: dict[str, Any],
    accepted_directories: list[str],
    other_roots: list[tuple[str, str]],
    managed_database_root: str | None,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Plan exact SQLite-file removal or retain the key when ownership is unclear."""
    from utils.navidrome_settings import (
        NavidromeConfigurationError,
        navidrome_database_path,
    )

    try:
        database_path = navidrome_database_path(service)
    except (NavidromeConfigurationError, OSError, ValueError):
        return (
            [],
            [
                "Navidrome's SQLite location could not be resolved; its config directory and private encryption key will be retained. Fix ND_DBPATH or the Navidrome configuration file before removing it."
            ],
            True,
        )
    if database_path is None:
        return [], [], False

    try:
        path = _normalized_absolute(str(database_path))
    except ServiceResetError:
        return (
            [],
            [
                "Navidrome's SQLite location is not an absolute file path; its config directory and private encryption key will be retained."
            ],
            True,
        )

    if os.path.realpath(path) != path:
        return (
            [],
            [
                f"Navidrome's SQLite path {path} uses a symbolic link; its config directory and private encryption key will be retained."
            ],
            True,
        )
    if path in PROTECTED_PATHS or any(
        _is_within(path, protected)
        for protected in PROTECTED_PATHS - {"/", "/config", "/data"}
    ):
        return (
            [],
            [
                "Navidrome's SQLite path is protected system or shared storage; its config directory and private encryption key will be retained."
            ],
            True,
        )
    if any(_is_within(path, directory) for directory in accepted_directories):
        return [], [], False
    if not managed_database_root or not _is_within(path, managed_database_root):
        return (
            [],
            [
                f"Navidrome's SQLite path {path} is outside DUMB-managed Navidrome storage; its config directory and private encryption key will be retained."
            ],
            True,
        )

    for field in _directory_fields("navidrome"):
        directory = service.get(field)
        if not isinstance(directory, str) or not directory.startswith("/"):
            continue
        normalized = _normalized_absolute(directory)
        if _is_within(path, normalized):
            return (
                [],
                [
                    f"Navidrome's SQLite path {path} is inside a directory that was retained; its config directory and private encryption key will also be retained."
                ],
                True,
            )

    music_folder = service.get("music_folder")
    if isinstance(music_folder, str) and music_folder.startswith("/"):
        if _is_within(path, _normalized_absolute(music_folder)):
            return (
                [],
                [
                    f"Navidrome's SQLite path {path} is inside its music library; its config directory and private encryption key will be retained."
                ],
                True,
            )

    shared_with = _is_shared_directory(path, other_roots, protect_ancestor_roots=True)
    if shared_with:
        owners = ", ".join(shared_with)
        return (
            [],
            [
                f"Navidrome's SQLite path {path} is inside a path also used by {owners}; its config directory and private encryption key will be retained."
            ],
            True,
        )

    targets = []
    # Unlink the main database first. If cleanup stops partway through, never
    # leave a surviving database after removing a WAL or rollback journal that
    # may still be required to recover its last committed state.
    suffixes = ("", "-wal", "-shm", "-journal")
    for suffix in suffixes:
        candidate = path + suffix
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            return (
                [],
                [
                    f"Navidrome's SQLite file {candidate} could not be inspected; its config directory and private encryption key will be retained."
                ],
                True,
            )
        if not stat.S_ISREG(info.st_mode) or os.path.realpath(candidate) != candidate:
            return (
                [],
                [
                    f"Navidrome's SQLite file {candidate} is not a regular local file; its config directory and private encryption key will be retained."
                ],
                True,
            )
        if info.st_nlink > 1:
            return (
                [],
                [
                    f"Navidrome's SQLite file {candidate} has multiple hard links; its config directory and private encryption key will be retained."
                ],
                True,
            )
        parent_fd = None
        file_fd = None
        try:
            parent_fd = _open_directory_without_symlinks(os.path.dirname(candidate))
            file_fd = _open_path_at(parent_fd, os.path.basename(candidate))
            pinned_info = os.fstat(file_fd)
            if (pinned_info.st_dev, pinned_info.st_ino, pinned_info.st_mode) != (
                info.st_dev,
                info.st_ino,
                info.st_mode,
            ):
                raise ServiceResetError(
                    "Navidrome's SQLite file changed during preview."
                )
            parent_info = os.fstat(parent_fd)
            parent_mount_id = _mount_id_for_fd(parent_fd)
            mount_id = _mount_id_for_fd(file_fd)
            if mount_id != parent_mount_id:
                return (
                    [
                        {
                            "path": candidate,
                            "resolved_path": candidate,
                            "kind": "file",
                            "source": "navidrome_database" + (suffix or "_main"),
                            "operation": "delete_file",
                            "exists": True,
                            "managed_root": managed_database_root,
                            "device": info.st_dev,
                            "inode": info.st_ino,
                            "parent_device": parent_info.st_dev,
                            "parent_inode": parent_info.st_ino,
                            "parent_mount_id": parent_mount_id,
                            "mount_id": mount_id,
                            "preflight_blocked": True,
                        }
                    ],
                    [
                        f"Navidrome's SQLite file {candidate} is mounted separately from its parent; its config directory and private encryption key will be retained."
                    ],
                    True,
                )
        except (OSError, ServiceResetError):
            return (
                [
                    {
                        "path": candidate,
                        "resolved_path": candidate,
                        "kind": "file",
                        "source": "navidrome_database" + (suffix or "_main"),
                        "operation": "delete_file",
                        "exists": True,
                        "managed_root": managed_database_root,
                        "preflight_blocked": True,
                    }
                ],
                [
                    f"Navidrome's SQLite file {candidate} could not be safely pinned; its config directory and private encryption key will be retained."
                ],
                True,
            )
        finally:
            if file_fd is not None:
                os.close(file_fd)
            if parent_fd is not None:
                os.close(parent_fd)
        targets.append(
            {
                "path": candidate,
                "resolved_path": candidate,
                "kind": "file",
                "source": "navidrome_database" + (suffix or "_main"),
                "operation": "delete_file",
                "exists": True,
                "managed_root": managed_database_root,
                "device": info.st_dev,
                "inode": info.st_ino,
                "parent_device": parent_info.st_dev,
                "parent_inode": parent_info.st_ino,
                "parent_mount_id": parent_mount_id,
                "mount_id": mount_id,
            }
        )
    return targets, [], False


def _directory_allowed(path: str, allowed_roots: list[str]) -> bool:
    normalized = _normalized_absolute(path)
    if normalized in PROTECTED_PATHS:
        return False
    if not any(_is_within(normalized, root) for root in allowed_roots):
        return False
    resolved = os.path.realpath(normalized)
    canonical_roots = [root for root in allowed_roots if os.path.realpath(root) == root]
    return any(_is_within(resolved, root) for root in canonical_roots)


def _audiobookshelf_cleanup_warning(path: str, source: str) -> str | None:
    if source == "runtime_dir" and os.path.islink(path):
        return f"Retained symbolic-link runtime {path}."
    if not _path_exists(path):
        return None
    if not os.path.isdir(path):
        return f"Retained {path}: the configured {source} is not a directory."
    if source == "runtime_dir":
        from utils.audiobookshelf_installer import audiobookshelf_runtime_owned

        try:
            nonempty = bool(os.listdir(path))
        except OSError:
            return f"Retained {path}: runtime ownership could not be checked."
        if nonempty and not audiobookshelf_runtime_owned(path):
            return f"Retained {path}: it is not a recognized controller-owned Audiobookshelf runtime."
    return None


def _chaptarr_cleanup_warning(path: str, source: str) -> str | None:
    if source == "runtime_dir" and os.path.islink(path):
        return f"Retained symbolic-link runtime {path}."
    if not _path_exists(path):
        return None
    if not os.path.isdir(path):
        return f"Retained {path}: the configured {source} is not a directory."
    if source == "runtime_dir":
        from utils.chaptarr_installer import chaptarr_runtime_owned

        try:
            nonempty = bool(os.listdir(path))
        except OSError:
            return f"Retained {path}: runtime ownership could not be checked."
        if nonempty and not chaptarr_runtime_owned(path):
            return f"Retained {path}: it is not a recognized controller-owned Chaptarr runtime."
    return None


def _silo_cleanup_warning(path: str, source: str) -> str | None:
    if source != "runtime_dir":
        return None
    if os.path.islink(path):
        return f"Retained symbolic-link runtime {path}."
    if not _path_exists(path):
        return None
    from utils.silo_installer import silo_runtime_owned

    if not os.path.isdir(path) or not silo_runtime_owned(path):
        return f"Retained {path}: it is not a recognized controller-owned Silo runtime."
    return None


def _sabnzbd_cleanup_warning(path: str, config: dict) -> str | None:
    if os.path.islink(path):
        return f"Retained symbolic-link runtime {path}."
    if not _path_exists(path):
        return None
    from utils.sabnzbd_installer import sabnzbd_runtime_owned
    from utils.sabnzbd_settings import sabnzbd_paths

    try:
        sabnzbd_paths(config)
    except (OSError, ValueError):
        return (
            f"Retained {path}: native SABnzbd storage separation could not be verified."
        )

    if not os.path.isdir(path) or not sabnzbd_runtime_owned(path):
        return (
            f"Retained {path}: it is not a recognized controller-owned SABnzbd runtime."
        )
    return None


def _managed_runtime_cleanup_warning(path: str, service_key: str) -> str | None:
    if os.path.islink(path):
        return f"Retained symbolic-link runtime {path}."
    if not _path_exists(path):
        return None
    if service_key == "navidrome":
        from utils.navidrome_installer import navidrome_runtime_owned

        runtime_owned = navidrome_runtime_owned
    else:
        from utils.kavita_installer import kavita_runtime_owned

        runtime_owned = kavita_runtime_owned
    if not os.path.isdir(path) or not runtime_owned(path):
        service_name = "Navidrome" if service_key == "navidrome" else "Kavita"
        return (
            f"Retained {path}: it is not a recognized controller-owned "
            f"{service_name} runtime."
        )
    return None


def _candidate_targets(
    config_manager, defaults: dict[str, Any], resolved: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str], bool]:
    service_key = resolved["service_key"]
    current = resolved["current"]
    process_name = resolved["process_name"]
    instance_name = resolved["instance_name"]
    warnings: list[str] = []
    navidrome_database_cleanup_planned = False
    if service_key == "sabnzbd":
        warnings.append(
            "SABnzbd settings, queue/history and all download folders are retained. "
            "Only its recognized application runtime can be removed."
        )
    if service_key == "kometa":
        # User YAML, libraries and assets coexist with the downloaded source.
        # Never traverse the persistent runtime link to delete operator data.
        warnings.append(
            "Kometa runtime, configuration and library assets are retained together. "
            "Only the default log is eligible for file removal."
        )
    candidates: list[tuple[str, str, str]] = []
    allowed_roots = _default_owned_roots(defaults, service_key)

    persistent = (
        None
        if service_key in {"navidrome", "kavita"}
        else _persistent_data_path(
            config_manager.config, service_key, instance_name, current
        )
    )
    if persistent:
        if service_key in {"audiobookshelf", "chaptarr"}:
            # Only these dedicated service leaves are managed. Never clear
            # their containing namespace, which can hold unrelated siblings.
            allowed_roots.extend(
                os.path.join(persistent, name)
                for name in (
                    ("config",) if service_key == "chaptarr" else ("config", "metadata")
                )
            )
        else:
            allowed_roots.append(_normalized_absolute(persistent))

    for field in _directory_fields(service_key):
        value = current.get(field)
        if isinstance(value, str) and value.startswith("/"):
            candidates.append((value, "directory", field))
    if persistent and service_key not in {"audiobookshelf", "chaptarr", "sabnzbd"}:
        candidates.append((persistent, "directory", "persistent_data"))

    other_roots = _other_owned_roots(config_manager.config, process_name)
    targets: list[dict[str, Any]] = []
    seen_resolved: set[str] = set()
    accepted_directories: list[str] = []
    for raw_path, kind, source in candidates:
        if service_key == "kometa":
            continue
        path = _normalized_absolute(raw_path)
        if not _directory_allowed(path, allowed_roots):
            warnings.append(
                f"Retained {path}: it is outside this service's DUMB-managed root."
            )
            continue
        if service_key == "audiobookshelf":
            warning = _audiobookshelf_cleanup_warning(path, source)
            if warning:
                warnings.append(warning)
                continue
        if service_key == "cleanuparr" and source == "runtime_dir":
            from utils.cleanuparr_installer import cleanuparr_runtime_owned

            if not cleanuparr_runtime_owned(path):
                warnings.append("Cleanuparr runtime is unrecognized; it was retained.")
                continue
        if service_key == "chaptarr":
            warning = _chaptarr_cleanup_warning(path, source)
            if warning:
                warnings.append(warning)
                continue
        if service_key == "silo":
            warning = _silo_cleanup_warning(path, source)
            if warning:
                warnings.append(warning)
                continue
        if service_key == "sabnzbd":
            warning = _sabnzbd_cleanup_warning(path, current)
            if warning:
                warnings.append(warning)
                continue
        runtime_dir = current.get("runtime_dir")
        is_runtime_alias = (
            service_key in {"navidrome", "kavita"}
            and isinstance(runtime_dir, str)
            and runtime_dir.startswith("/")
            and os.path.realpath(path) == os.path.realpath(runtime_dir)
        )
        if service_key in {"navidrome", "kavita"} and (
            source == "runtime_dir" or is_runtime_alias
        ):
            warning = _managed_runtime_cleanup_warning(path, service_key)
            if warning:
                warnings.append(warning)
                continue
        shared_with = _is_shared_directory(
            path,
            other_roots,
            protect_ancestor_roots=service_key
            in {
                "audiobookshelf",
                "chaptarr",
                "silo",
                "sabnzbd",
                "cleanuparr",
                "navidrome",
                "kavita",
            },
        )
        if shared_with:
            warnings.append(
                f"Retained shared path {path}; it is also used by {', '.join(shared_with)}."
            )
            continue
        resolved_path = os.path.realpath(path)
        if resolved_path in seen_resolved:
            continue
        seen_resolved.add(resolved_path)
        target = {
            "path": path,
            "resolved_path": resolved_path,
            "kind": kind,
            "source": source,
            "operation": "clear_directory",
            "exists": _path_exists(path),
        }
        try:
            directory_info = os.stat(resolved_path, follow_symlinks=False)
        except FileNotFoundError:
            # A missing managed directory may still authorize its exact future
            # path, but it cannot hide an existing external SQLite target.
            pass
        except OSError:
            warnings.append(
                f"Retained {path}: its directory identity and mount could not be pinned safely."
            )
            continue
        else:
            if not stat.S_ISDIR(directory_info.st_mode):
                warnings.append(
                    f"Retained {path}: the configured cleanup target is not a directory."
                )
                continue
            parent_fd = None
            directory_fd = None
            try:
                parent_path = os.path.dirname(resolved_path)
                parent_fd = _open_directory_without_symlinks(parent_path)
                directory_fd = os.open(
                    os.path.basename(resolved_path),
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=parent_fd,
                )
                pinned_parent = os.fstat(parent_fd)
                pinned_directory = os.fstat(directory_fd)
                target.update(
                    {
                        "device": pinned_directory.st_dev,
                        "inode": pinned_directory.st_ino,
                        "parent_device": pinned_parent.st_dev,
                        "parent_inode": pinned_parent.st_ino,
                        "mount_id": _mount_id_for_fd(directory_fd),
                        "parent_mount_id": _mount_id_for_fd(parent_fd),
                    }
                )
                if target["mount_id"] != target["parent_mount_id"]:
                    warnings.append(
                        f"Retained {path}: it is mounted separately from its parent."
                    )
                    continue
            except (OSError, ServiceResetError):
                warnings.append(
                    f"Retained {path}: its directory identity and mount could not be pinned safely."
                )
                continue
            finally:
                if directory_fd is not None:
                    os.close(directory_fd)
                if parent_fd is not None:
                    os.close(parent_fd)
        targets.append(target)
        accepted_directories.append(path)

    _, default_template = _default_template(defaults, resolved)
    rclone_shared_config = service_key == "rclone"
    for field in FILE_FIELDS:
        if service_key == "kometa" and field != "log_file":
            continue
        if service_key == "sabnzbd":
            # An INI or log may share a native state/download tree. Do not infer
            # permission to delete it from the DUMB service-removal action.
            continue
        value = current.get(field)
        default_value = default_template.get(field)
        if not isinstance(value, str) or not value.startswith("/"):
            continue
        path = _normalized_absolute(value)
        if any(_is_within(path, directory) for directory in accepted_directories):
            continue
        if rclone_shared_config and field == "config_file":
            warnings.append(f"Retained shared rclone configuration file {path}.")
            continue
        if not isinstance(default_value, str) or path != os.path.normpath(
            default_value
        ):
            warnings.append(
                f"Retained custom {field} path {path}; only template-owned files are removed."
            )
            continue
        resolved_path = os.path.realpath(path)
        if resolved_path in seen_resolved or path in PROTECTED_PATHS:
            continue
        seen_resolved.add(resolved_path)
        target = {
            "path": path,
            "resolved_path": resolved_path,
            "kind": "file",
            "source": field,
            "operation": "delete_file",
            "exists": _path_exists(path),
        }
        if target["exists"]:
            parent_fd = None
            try:
                parent_fd = _open_directory_without_symlinks(os.path.dirname(path))
                pinned_parent = os.fstat(parent_fd)
                filename = os.path.basename(path)
                file_fd = _open_path_at(parent_fd, filename)
                try:
                    info = os.fstat(file_fd)
                    parent_mount_id = _mount_id_for_fd(parent_fd)
                    mount_id = _mount_id_for_fd(file_fd)
                finally:
                    os.close(file_fd)
                if stat.S_ISDIR(info.st_mode):
                    warnings.append(
                        f"Retained {path}: the configured cleanup target is not a file."
                    )
                    continue
                target.update(
                    {
                        "device": info.st_dev,
                        "inode": info.st_ino,
                        "mode": info.st_mode,
                        "parent_device": pinned_parent.st_dev,
                        "parent_inode": pinned_parent.st_ino,
                        "parent_mount_id": parent_mount_id,
                        "mount_id": mount_id,
                    }
                )
                if mount_id != parent_mount_id:
                    warnings.append(
                        f"Retained {path}: it is mounted separately from its parent."
                    )
                    target["preflight_blocked"] = True
            except (OSError, ServiceResetError):
                warnings.append(
                    f"Retained {path}: its file identity could not be pinned safely."
                )
                target["preflight_blocked"] = True
            finally:
                if parent_fd is not None:
                    os.close(parent_fd)
        targets.append(target)

    if service_key == "navidrome":
        managed_database_root = _navidrome_database_root(
            config_manager.config.get("data_root")
        )
        database_targets, database_warnings, retain_config = (
            _navidrome_external_database_targets(
                current,
                accepted_directories,
                other_roots,
                managed_database_root,
            )
        )
        warnings.extend(database_warnings)
        navidrome_database_cleanup_planned = not retain_config
        if retain_config:
            targets = [
                target
                for target in targets
                if not (
                    target["operation"] == "clear_directory"
                    and target["source"] == "config_dir"
                )
            ]
            targets.extend(
                target for target in database_targets if target.get("preflight_blocked")
            )
        else:
            targets = database_targets + targets

    return targets, warnings, navidrome_database_cleanup_planned


def _reference_warnings(config: dict[str, Any], resolved: dict[str, Any]) -> list[str]:
    selected_tokens = {
        str(resolved["service_key"]).casefold(),
        str(resolved["process_name"]).casefold(),
    }
    # core_service names a provider, not the suffix of every consumer
    # provisioned for it (e.g. NeutArr InfiniDysk and Sonarr InfiniDysk).
    instance = str(resolved["instance_name"] or "").casefold()
    if instance and instance not in {key.casefold() for key in config}:
        owners = [
            key
            for key, name, _ in _configured_entries(config)
            if str(name or "").casefold() == instance
        ]
        if len(owners) == 1:
            selected_tokens.add(instance)
    references = []
    for _, _, entry in _configured_entries(config):
        owner = str(entry.get("process_name") or "").strip()
        if not owner or owner == resolved["process_name"]:
            continue
        values = []
        for field in ("core_service", "core_services"):
            value = entry.get(field)
            values.extend(value if isinstance(value, list) else [value])
        if any(str(value or "").casefold() in selected_tokens for value in values):
            references.append(owner)
    if not references:
        return []
    return [
        "Other configured services reference this target: "
        + ", ".join(sorted(set(references)))
        + ". Their configuration will not be changed."
    ]


def _service_reset_preview_token(
    preview: dict[str, Any], token_secret: str | bytes | None = None
) -> str:
    serialized = json.dumps(
        preview,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    if token_secret is None:
        key = _PROCESS_SERVICE_RESET_TOKEN_SECRET
    elif isinstance(token_secret, str):
        key = token_secret.encode("utf-8")
    else:
        key = token_secret
    if len(key) < 32:
        raise ServiceResetError("Service reset token secret must be at least 32 bytes.")
    return hmac.new(key, serialized, hashlib.sha256).hexdigest()


def _service_reset_configuration_fingerprint(config_manager, defaults) -> str:
    serialized = json.dumps(
        {"config": config_manager.config, "defaults": defaults},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def service_reset_preview_token_matches(
    preview: dict[str, Any], token: str | None
) -> bool:
    if not isinstance(token, str):
        return False
    expected = preview.get("preview_token")
    if not isinstance(expected, str):
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))


def _public_service_reset_preview(preview: dict[str, Any]) -> dict[str, Any]:
    public_preview = dict(preview)
    public_preview.pop("navidrome_database_cleanup_planned", None)
    public_preview.pop("navidrome_database_path_for_cleanup", None)
    public_preview.pop("configuration_fingerprint", None)
    public_target_fields = {
        "path",
        "resolved_path",
        "kind",
        "source",
        "operation",
        "exists",
    }
    public_preview["file_targets"] = [
        {key: value for key, value in target.items() if key in public_target_fields}
        for target in preview["file_targets"]
        if not target.get("preflight_blocked")
    ]
    return public_preview


def build_service_reset_preview(
    config_manager,
    process_name: str,
    action: str,
    *,
    _include_private_target_metadata: bool = False,
    _token_secret: str | bytes | None = None,
) -> dict[str, Any]:
    action = str(action or "reset").strip().lower()
    if action not in {"reset", "remove", "detach"}:
        raise ServiceResetError("action must be 'reset', 'detach' or 'remove'.")
    defaults = _load_defaults(config_manager)
    resolved = _resolve_service(config_manager, process_name)
    template_name, _ = _default_template(defaults, resolved)
    is_custom_instance = bool(
        resolved["instance_name"] is not None
        and resolved["instance_name"] != template_name
    )
    if action == "detach" and not is_custom_instance:
        raise ServiceResetError(
            "Only a custom instance can be removed while keeping files."
        )
    instances = resolved["section"].get("instances")
    default_instance_after_removal = (
        template_name
        if action in {"remove", "detach"}
        and is_custom_instance
        and isinstance(instances, dict)
        and len(instances) == 1
        else None
    )
    config_action = (
        "remove_instance"
        if action in {"remove", "detach"} and is_custom_instance
        else "reset_to_defaults"
    )
    targets: list[dict[str, Any]] = []
    navidrome_database_cleanup_planned = False
    navidrome_database_path_for_cleanup: str | None = None
    warnings = _reference_warnings(config_manager.config, resolved)
    if action == "remove":
        if resolved["service_key"] == "postgres":
            warnings.append(
                "PostgreSQL is a shared dependency. Its cluster files and databases are retained; only its DUMB configuration can be reset."
            )
        else:
            targets, path_warnings, navidrome_database_cleanup_planned = (
                _candidate_targets(config_manager, defaults, resolved)
            )
            warnings.extend(path_warnings)
            if navidrome_database_cleanup_planned:
                from utils.navidrome_settings import (
                    NavidromeConfigurationError,
                    navidrome_database_path as resolve_navidrome_database_path,
                )

                try:
                    captured_database_path = resolve_navidrome_database_path(
                        resolved["current"]
                    )
                    if captured_database_path is not None:
                        navidrome_database_path_for_cleanup = _normalized_absolute(
                            str(captured_database_path)
                        )
                except (
                    NavidromeConfigurationError,
                    OSError,
                    ServiceResetError,
                    ValueError,
                ) as error:
                    raise ServiceResetError(
                        "Navidrome's SQLite location could not be captured safely for removal."
                    ) from error
        if resolved["service_key"] != "navidrome":
            navidrome_database_cleanup_planned = False
    retained = [
        "Media mounts and symlink libraries",
        "Shared install/dependency caches",
        "PostgreSQL databases and other external data stores",
        "Configuration belonging to other services",
    ]
    preview = {
        "process_name": resolved["process_name"],
        "service_key": resolved["service_key"],
        "instance_name": resolved["instance_name"],
        "action": action,
        "config_action": config_action,
        "can_detach": is_custom_instance,
        "default_instance_after_removal": default_instance_after_removal,
        "will_stop": True,
        "file_targets": targets,
        "warnings": warnings,
        "retained": retained,
        "confirmation": resolved["process_name"],
        "navidrome_database_cleanup_planned": navidrome_database_cleanup_planned,
        "navidrome_database_path_for_cleanup": navidrome_database_path_for_cleanup,
        "configuration_fingerprint": _service_reset_configuration_fingerprint(
            config_manager, defaults
        ),
    }
    preview["preview_token"] = _service_reset_preview_token(preview, _token_secret)
    if _include_private_target_metadata:
        return preview
    return _public_service_reset_preview(preview)


def _write_private_config_backup(config_manager, process_name: str) -> str:
    backup_dir = os.path.join(
        os.path.dirname(config_manager.file_path), "service-reset-backups"
    )
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass
    filename = (
        f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-"
        f"{_safe_slug(process_name) or 'service'}-{uuid.uuid4().hex[:8]}.json"
    )
    fd, temporary = tempfile.mkstemp(dir=backup_dir, suffix=".tmp")
    destination = os.path.join(backup_dir, filename)
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config_manager.config, handle, indent=4)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        return destination
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _mount_id_for_fd(directory_fd: int) -> int:
    """Return Linux's mount ID for an open file or directory descriptor."""
    try:
        with open(f"/proc/self/fdinfo/{directory_fd}", "r", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("mnt_id:"):
                    return int(line.partition(":")[2].strip())
    except (OSError, ValueError) as error:
        raise ServiceResetError(
            "The managed directory's mount identity could not be verified."
        ) from error
    raise ServiceResetError(
        "The managed directory's mount identity could not be verified."
    )


def _open_path_at(directory_fd: int, name: str) -> int:
    """Open a child without following it, including FIFOs and symlinks safely."""
    path_flag = getattr(os, "O_PATH", None)
    if path_flag is None or not hasattr(os, "O_NOFOLLOW"):
        raise ServiceResetError(
            "This platform cannot safely verify managed file mount boundaries."
        )
    return os.open(name, path_flag | os.O_NOFOLLOW, dir_fd=directory_fd)


def _clear_directory_contents(
    directory_fd: int, expected_mount_id: int | None = None, *, dry_run=False
) -> None:
    if expected_mount_id is None:
        expected_mount_id = _mount_id_for_fd(directory_fd)
    if not dry_run:
        # Inspect the complete tree before removing the first entry. This avoids
        # partial cleanup when a nested mount appears later in directory order.
        _clear_directory_contents(directory_fd, expected_mount_id, dry_run=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    for name in os.listdir(directory_fd):
        try:
            entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue

        if stat.S_ISDIR(entry.st_mode):
            try:
                child_fd = os.open(name, flags, dir_fd=directory_fd)
            except OSError as error:
                raise ServiceResetError(
                    "A managed directory changed while it was being cleaned."
                ) from error
            try:
                child = os.fstat(child_fd)
                if (child.st_dev, child.st_ino) != (entry.st_dev, entry.st_ino):
                    raise ServiceResetError(
                        "A managed directory changed while it was being cleaned."
                    )
                if _mount_id_for_fd(child_fd) != expected_mount_id:
                    raise ServiceResetError(
                        "A managed directory contains a nested mountpoint and cannot be cleaned safely."
                    )
                _clear_directory_contents(child_fd, expected_mount_id, dry_run=dry_run)
            finally:
                os.close(child_fd)

            try:
                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(current.st_mode) or (
                current.st_dev,
                current.st_ino,
            ) != (entry.st_dev, entry.st_ino):
                raise ServiceResetError(
                    "A managed directory changed while it was being cleaned."
                )
            if not dry_run:
                try:
                    os.rmdir(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    continue
        else:
            file_fd = None
            try:
                file_fd = _open_path_at(directory_fd, name)
                current = os.fstat(file_fd)
                if (current.st_dev, current.st_ino, current.st_mode) != (
                    entry.st_dev,
                    entry.st_ino,
                    entry.st_mode,
                ):
                    raise ServiceResetError(
                        "A managed file changed while its directory was being cleaned."
                    )
                if _mount_id_for_fd(file_fd) != expected_mount_id:
                    raise ServiceResetError(
                        "A managed directory contains a nested mountpoint and cannot be cleaned safely."
                    )
            except ServiceResetError:
                raise
            except OSError as error:
                raise ServiceResetError(
                    "A managed file's mount could not be verified safely."
                ) from error
            finally:
                if file_fd is not None:
                    os.close(file_fd)
            if not dry_run:
                try:
                    os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    continue


def _open_directory_without_symlinks(path: str) -> int:
    """Open an absolute directory by walking each component without following links."""
    if (
        os.name != "posix"
        or not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not all(
            operation in os.supports_dir_fd
            for operation in (os.open, os.stat, os.unlink, os.rmdir)
        )
    ):
        raise ServiceResetError(
            "This platform cannot safely remove managed service paths."
        )

    absolute_path = _normalized_absolute(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current_fd = os.open(os.path.sep, flags)
    try:
        for component in absolute_path.split(os.path.sep):
            if not component:
                continue
            next_fd = os.open(component, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def _supports_safe_directory_cleanup() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "supports_fd")
        and all(
            operation in os.supports_dir_fd
            for operation in (os.open, os.stat, os.unlink, os.rmdir)
        )
        and os.listdir in os.supports_fd
    )


def _clear_directory(target: dict[str, Any], *, dry_run=False) -> bool:
    if not target.get("exists"):
        if os.path.lexists(target["path"]):
            raise ServiceResetError(
                "A cleanup directory appeared after the removal preview; refresh before confirming."
            )
        return False
    if not _supports_safe_directory_cleanup():
        raise ServiceResetError(
            "This platform cannot safely remove managed service directories."
        )
    expected_device = target.get("device")
    expected_inode = target.get("inode")
    expected_parent_device = target.get("parent_device")
    expected_parent_inode = target.get("parent_inode")
    expected_mount_id = target.get("mount_id")
    expected_parent_mount_id = target.get("parent_mount_id")
    if any(
        value is None
        for value in (
            expected_device,
            expected_inode,
            expected_parent_device,
            expected_parent_inode,
            expected_mount_id,
            expected_parent_mount_id,
        )
    ):
        raise ServiceResetError(
            "The managed directory changed after the removal preview."
        )

    path = _normalized_absolute(target["resolved_path"])
    parent_fd = None
    directory_fd = None
    try:
        parent_fd = _open_directory_without_symlinks(os.path.dirname(path))
        parent_info = os.fstat(parent_fd)
        if (parent_info.st_dev, parent_info.st_ino) != (
            expected_parent_device,
            expected_parent_inode,
        ) or _mount_id_for_fd(parent_fd) != expected_parent_mount_id:
            raise ServiceResetError(
                "The managed directory changed after the removal preview."
            )
        directory_fd = os.open(
            os.path.basename(path),
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
        directory_info = os.fstat(directory_fd)
        if (directory_info.st_dev, directory_info.st_ino) != (
            expected_device,
            expected_inode,
        ) or _mount_id_for_fd(directory_fd) != expected_mount_id:
            raise ServiceResetError(
                "The managed directory changed after the removal preview."
            )
        if expected_mount_id != expected_parent_mount_id:
            raise ServiceResetError(
                "A managed directory is a separate mountpoint and cannot be cleaned safely."
            )
        _clear_directory_contents(directory_fd, expected_mount_id, dry_run=dry_run)
    except ServiceResetError:
        raise
    except OSError as error:
        raise ServiceResetError(
            "The managed directory changed or could not be cleared safely."
        ) from error
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        if parent_fd is not None:
            os.close(parent_fd)
    return True


def _delete_navidrome_database_target(target: dict[str, Any], *, dry_run=False) -> bool:
    """Unlink a planned Navidrome database file beneath its pinned managed root."""
    root = _normalized_absolute(target["managed_root"])
    path = _normalized_absolute(target["path"])
    if path == root or not _is_within(path, root):
        raise ServiceResetError(
            "Navidrome's SQLite file is no longer beneath its managed storage root."
        )

    relative_path = os.path.relpath(path, root)
    components = relative_path.split(os.path.sep)
    if not components or any(part in {"", ".", ".."} for part in components):
        raise ServiceResetError("Navidrome's SQLite path is invalid.")
    if any(
        target.get(key) is None
        for key in (
            "device",
            "inode",
            "parent_device",
            "parent_inode",
            "parent_mount_id",
            "mount_id",
        )
    ):
        raise ServiceResetError(
            "Navidrome's SQLite file changed after the removal preview. Refresh before confirming."
        )

    try:
        parent_fd = _open_directory_without_symlinks(root)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ServiceResetError(
            "Navidrome's managed database root could not be opened safely."
        ) from error
    file_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        for component in components[:-1]:
            next_fd = os.open(component, flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd

        filename = components[-1]
        try:
            file_fd = _open_path_at(parent_fd, filename)
        except FileNotFoundError:
            return False
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ServiceResetError(
                "Navidrome's SQLite file is no longer a regular, uniquely linked file."
            )
        parent_info = os.fstat(parent_fd)
        parent_mount_id = _mount_id_for_fd(parent_fd)
        mount_id = _mount_id_for_fd(file_fd)
        if (parent_info.st_dev, parent_info.st_ino, parent_mount_id) != (
            target["parent_device"],
            target["parent_inode"],
            target["parent_mount_id"],
        ):
            raise ServiceResetError(
                "Navidrome's SQLite parent changed after the removal preview. Refresh before confirming."
            )
        if (info.st_dev, info.st_ino, mount_id) != (
            target["device"],
            target["inode"],
            target["mount_id"],
        ) or mount_id != parent_mount_id:
            raise ServiceResetError(
                "Navidrome's SQLite file changed after the removal preview. Refresh the preview before confirming."
            )
        if not dry_run:
            try:
                _unlink_navidrome_database_file(parent_fd, filename)
            except FileNotFoundError:
                return False
        return True
    except OSError as error:
        raise ServiceResetError(
            "Navidrome's SQLite file could not be safely removed."
        ) from error
    finally:
        if file_fd is not None:
            os.close(file_fd)
        os.close(parent_fd)


def _unlink_navidrome_database_file(parent_fd: int, filename: str) -> None:
    """Unlink one SQLite file relative to its already verified parent."""
    os.unlink(filename, dir_fd=parent_fd)


def _copy_fd_contents(source_fd: int, destination_fd: int) -> None:
    while True:
        chunk = os.read(source_fd, 1024 * 1024)
        if not chunk:
            return
        view = memoryview(chunk)
        while view:
            written = os.write(destination_fd, view)
            if written <= 0:
                raise OSError("Short write while preserving Navidrome database state")
            view = view[written:]


def _copy_navidrome_file(source_fd: int, destination_fd: int, source_info) -> None:
    _copy_fd_contents(source_fd, destination_fd)
    if hasattr(os, "fchown"):
        destination_info = os.fstat(destination_fd)
        if (destination_info.st_uid, destination_info.st_gid) != (
            source_info.st_uid,
            source_info.st_gid,
        ):
            os.fchown(destination_fd, source_info.st_uid, source_info.st_gid)
    os.fchmod(destination_fd, stat.S_IMODE(source_info.st_mode))
    os.fsync(destination_fd)


def _navidrome_recovery_root(config_manager, *, create: bool) -> tuple[str, int] | None:
    """Open the private, durable journal directory beside DUMB's config file."""
    config_path = getattr(config_manager, "file_path", None) or getattr(
        config_manager, "default_config_path", None
    )
    if not config_path:
        raise ServiceResetError(
            "DUMB's configuration path is unavailable for Navidrome recovery."
        )
    config_parent = os.path.dirname(_normalized_absolute(str(config_path)))
    parent_fd = _open_directory_without_symlinks(config_parent)
    root_fd = None
    try:
        try:
            root_fd = os.open(
                _NAVIDROME_RECOVERY_DIRECTORY,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(_NAVIDROME_RECOVERY_DIRECTORY, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            os.fsync(parent_fd)
            root_fd = os.open(
                _NAVIDROME_RECOVERY_DIRECTORY,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )

        info = os.fstat(root_fd)
        effective_uid = getattr(os, "geteuid", lambda: info.st_uid)()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != effective_uid:
            raise ServiceResetError(
                "Navidrome recovery storage is not a private DUMB-owned directory."
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(root_fd, 0o700)
            os.fsync(root_fd)
        root_path = os.path.join(config_parent, _NAVIDROME_RECOVERY_DIRECTORY)
        result_fd = root_fd
        root_fd = None
        return root_path, result_fd
    finally:
        if root_fd is not None:
            os.close(root_fd)
        os.close(parent_fd)


def _write_all(fd: int, value: bytes) -> None:
    view = memoryview(value)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("Short write while publishing Navidrome recovery metadata")
        view = view[written:]


def _sha256_fd(fd: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while True:
        chunk = os.pread(fd, 1024 * 1024, offset)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)
        offset += len(chunk)


def _write_navidrome_recovery_manifest(
    journal_fd: int, manifest: dict[str, Any]
) -> None:
    """Atomically publish or advance the durable reset state marker."""
    temporary_name = f".manifest-{uuid.uuid4().hex}.tmp"
    temporary_fd = None
    try:
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        temporary_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=journal_fd,
        )
        _write_all(temporary_fd, encoded)
        os.fsync(temporary_fd)
        os.close(temporary_fd)
        temporary_fd = None
        os.replace(
            temporary_name,
            _NAVIDROME_RECOVERY_MANIFEST,
            src_dir_fd=journal_fd,
            dst_dir_fd=journal_fd,
        )
        os.fsync(journal_fd)
    finally:
        if temporary_fd is not None:
            os.close(temporary_fd)
        try:
            os.unlink(temporary_name, dir_fd=journal_fd)
        except FileNotFoundError:
            pass


def _navidrome_manifest_entry(
    target: dict[str, Any], source_info, snapshot_name: str, digest: str
) -> dict[str, Any]:
    return {
        "path": target["path"],
        "device": int(source_info.st_dev),
        "inode": int(source_info.st_ino),
        "mode": int(stat.S_IMODE(source_info.st_mode)),
        "uid": int(source_info.st_uid),
        "gid": int(source_info.st_gid),
        "size": int(source_info.st_size),
        "parent_device": int(target["parent_device"]),
        "parent_inode": int(target["parent_inode"]),
        "parent_mount_id": int(target["parent_mount_id"]),
        "mount_id": int(target["mount_id"]),
        "sha256": digest,
        "snapshot": snapshot_name,
    }


def _snapshot_navidrome_database_targets(
    targets: list[dict[str, Any]],
    config_manager,
) -> tuple[str, list[dict[str, Any]]]:
    """Durably journal the full SQLite file set before deleting any member."""
    if not targets:
        return "", []
    parent_paths = {os.path.dirname(target["path"]) for target in targets}
    if len(parent_paths) != 1:
        raise ServiceResetError(
            "Navidrome's SQLite files do not share one safe parent directory."
        )
    parent_path = parent_paths.pop()
    recovery_root = _navidrome_recovery_root(config_manager, create=True)
    if recovery_root is None:
        raise ServiceResetError("Navidrome recovery storage could not be created.")
    root_path, root_fd = recovery_root
    journal_name = uuid.uuid4().hex
    journal_fd = None
    snapshot_dir = os.path.join(root_path, journal_name)
    entries = []
    parent_fd = None
    manifest_published = False
    try:
        os.mkdir(journal_name, 0o700, dir_fd=root_fd)
        os.fsync(root_fd)
        journal_fd = os.open(
            journal_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_fd,
        )
        parent_fd = _open_directory_without_symlinks(parent_path)
        parent_info = os.fstat(parent_fd)
        for index, target in enumerate(targets):
            if not _delete_navidrome_database_target(target, dry_run=True):
                continue
            filename = os.path.basename(target["path"])
            source_fd = None
            snapshot_fd = None
            snapshot_name = f"database-{index:04d}"
            snapshot_path = os.path.join(snapshot_dir, snapshot_name)
            try:
                source_fd = os.open(
                    filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd
                )
                source_info = os.fstat(source_fd)
                if (
                    (source_info.st_dev, source_info.st_ino)
                    != (target["device"], target["inode"])
                    or (parent_info.st_dev, parent_info.st_ino)
                    != (target["parent_device"], target["parent_inode"])
                    or _mount_id_for_fd(source_fd) != target["mount_id"]
                ):
                    raise ServiceResetError(
                        "A Navidrome SQLite file changed while its recovery copy was created."
                    )
                snapshot_fd = os.open(
                    snapshot_name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=journal_fd,
                )
                _copy_navidrome_file(source_fd, snapshot_fd, source_info)
                after_copy = os.fstat(source_fd)
                if (
                    after_copy.st_size != source_info.st_size
                    or after_copy.st_mtime_ns != source_info.st_mtime_ns
                    or after_copy.st_ctime_ns != source_info.st_ctime_ns
                ):
                    raise ServiceResetError(
                        "A Navidrome SQLite file changed while its recovery copy was created."
                    )
                digest = _sha256_fd(snapshot_fd)
                snapshot_info = os.fstat(snapshot_fd)
                if snapshot_info.st_size != source_info.st_size:
                    raise ServiceResetError(
                        "A Navidrome SQLite recovery copy is incomplete."
                    )
                os.fsync(journal_fd)
                entries.append(
                    {
                        "target": target,
                        "snapshot_name": snapshot_name,
                        "snapshot_path": snapshot_path,
                        "source_info": source_info,
                        "sha256": digest,
                    }
                )
            finally:
                if snapshot_fd is not None:
                    os.close(snapshot_fd)
                if source_fd is not None:
                    os.close(source_fd)
        if not entries:
            for name in os.listdir(journal_fd):
                os.unlink(name, dir_fd=journal_fd)
            os.fsync(journal_fd)
            os.rmdir(journal_name, dir_fd=root_fd)
            os.fsync(root_fd)
            return "", []
        os.fsync(journal_fd)
        manifest = {
            "format": _NAVIDROME_RECOVERY_FORMAT,
            "state": "prepared",
            "entries": [
                _navidrome_manifest_entry(
                    entry["target"],
                    entry["source_info"],
                    entry["snapshot_name"],
                    entry["sha256"],
                )
                for entry in entries
            ],
        }
        _write_navidrome_recovery_manifest(journal_fd, manifest)
        manifest_published = True
        os.fsync(root_fd)
        return snapshot_dir, entries
    except Exception:
        # If the durable marker exists, recovery owns this journal even though
        # no database entry may have been unlinked yet. Never destroy it here.
        if not manifest_published and journal_fd is not None:
            for name in os.listdir(journal_fd):
                try:
                    info = os.stat(name, dir_fd=journal_fd, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        os.unlink(name, dir_fd=journal_fd)
                except OSError:
                    pass
            try:
                os.rmdir(journal_name, dir_fd=root_fd)
                os.fsync(root_fd)
            except OSError:
                pass
        raise
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
        if journal_fd is not None:
            os.close(journal_fd)
        os.close(root_fd)


def _restore_navidrome_database_snapshot(
    snapshot_dir: str,
    entries: list[dict[str, Any]],
    *,
    journal_fd: int | None = None,
) -> None:
    """Restore every removed SQLite member after a partial cleanup failure."""
    failures = []
    for entry in entries:
        target = entry["target"]
        path = target["path"]
        parent_path = os.path.dirname(path)
        filename = os.path.basename(path)
        parent_fd = None
        source_fd = None
        temporary_fd = None
        temporary_name = f".{filename}.dumb-restore-{uuid.uuid4().hex}"
        try:
            parent_fd = _open_directory_without_symlinks(parent_path)
            parent_info = os.fstat(parent_fd)
            if (parent_info.st_dev, parent_info.st_ino) != (
                target["parent_device"],
                target["parent_inode"],
            ) or _mount_id_for_fd(parent_fd) != target["parent_mount_id"]:
                raise ServiceResetError(
                    f"Navidrome's database parent for {filename} changed; its recovery copy was retained."
                )
            try:
                current_fd = os.open(
                    filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd
                )
            except FileNotFoundError:
                current_fd = None
            if current_fd is not None:
                try:
                    current_info = os.fstat(current_fd)
                    current_is_original = (
                        current_info.st_dev,
                        current_info.st_ino,
                    ) == (target["device"], target["inode"])
                    current_matches_snapshot = (
                        stat.S_ISREG(current_info.st_mode)
                        and _mount_id_for_fd(current_fd) == target["mount_id"]
                        and _sha256_fd(current_fd) == entry["sha256"]
                        and stat.S_IMODE(current_info.st_mode)
                        == stat.S_IMODE(entry["source_info"].st_mode)
                        and current_info.st_uid == entry["source_info"].st_uid
                        and current_info.st_gid == entry["source_info"].st_gid
                    )
                    if current_matches_snapshot:
                        continue
                    if current_is_original:
                        raise ServiceResetError(
                            f"Navidrome's {filename} changed after its recovery copy was created."
                        )
                finally:
                    os.close(current_fd)
                raise ServiceResetError(
                    f"Navidrome's {filename} was replaced during cleanup; its recovery copy was retained."
                )

            snapshot_name = entry.get("snapshot_name")
            if journal_fd is not None and snapshot_name:
                source_fd = os.open(
                    snapshot_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=journal_fd
                )
            else:
                source_fd = os.open(entry["snapshot_path"], os.O_RDONLY | os.O_NOFOLLOW)
            temporary_fd = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
            _copy_navidrome_file(source_fd, temporary_fd, entry["source_info"])
            os.close(temporary_fd)
            temporary_fd = None
            os.link(
                temporary_name,
                filename,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
            os.unlink(temporary_name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except Exception as error:
            failures.append(f"{filename}: {error}")
        finally:
            if temporary_fd is not None:
                os.close(temporary_fd)
            if source_fd is not None:
                os.close(source_fd)
            if parent_fd is not None:
                try:
                    os.unlink(temporary_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
                os.close(parent_fd)

    if failures:
        raise ServiceResetError(
            "Navidrome's SQLite cleanup could not be fully rolled back; "
            f"the complete recovery copy remains at {snapshot_dir} ("
            + "; ".join(failures)
            + ")."
        )


def _cleanup_navidrome_recovery_journal(
    root_fd: int, journal_name: str, journal_fd: int
) -> None:
    """Remove only flat regular files from a validated private journal."""
    for name in os.listdir(journal_fd):
        if name != _NAVIDROME_RECOVERY_MANIFEST and not (
            _NAVIDROME_RECOVERY_SNAPSHOT_NAME.fullmatch(name)
            or re.fullmatch(r"\.manifest-[0-9a-f]{32}\.tmp", name)
        ):
            raise ServiceResetError(
                "Navidrome recovery storage contains an unexpected entry; it was retained."
            )
        info = os.stat(name, dir_fd=journal_fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ServiceResetError(
                "Navidrome recovery storage contains a non-file entry; it was retained."
            )
        os.unlink(name, dir_fd=journal_fd)
    os.fsync(journal_fd)
    os.rmdir(journal_name, dir_fd=root_fd)
    os.fsync(root_fd)


def _open_navidrome_recovery_journal(
    config_manager, snapshot_dir: str
) -> tuple[int, str, int]:
    opened_root = _navidrome_recovery_root(config_manager, create=False)
    if opened_root is None:
        raise ServiceResetError("Navidrome's recovery journal is missing.")
    root_path, root_fd = opened_root
    journal_name = os.path.basename(snapshot_dir)
    if (
        not _NAVIDROME_RECOVERY_JOURNAL_NAME.fullmatch(journal_name)
        or _normalized_absolute(os.path.dirname(snapshot_dir)) != root_path
    ):
        os.close(root_fd)
        raise ServiceResetError("Navidrome's recovery journal path changed.")
    try:
        journal_fd = os.open(
            journal_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_fd,
        )
        journal_info = os.fstat(journal_fd)
        effective_uid = getattr(os, "geteuid", lambda: journal_info.st_uid)()
        if (
            not stat.S_ISDIR(journal_info.st_mode)
            or journal_info.st_uid != effective_uid
            or stat.S_IMODE(journal_info.st_mode) & 0o077
        ):
            os.close(journal_fd)
            raise ServiceResetError(
                "Navidrome's recovery journal is not private; it was retained."
            )
        return root_fd, journal_name, journal_fd
    except Exception:
        os.close(root_fd)
        raise


def _set_navidrome_recovery_state(
    config_manager, snapshot_dir: str, state: str, *, cleanup: bool = False
) -> None:
    root_fd, journal_name, journal_fd = _open_navidrome_recovery_journal(
        config_manager, snapshot_dir
    )
    try:
        manifest = _read_navidrome_recovery_manifest(journal_fd)
        if state not in {"prepared", "restored", "committed"}:
            raise ServiceResetError("Invalid Navidrome recovery state.")
        manifest["state"] = state
        _write_navidrome_recovery_manifest(journal_fd, manifest)
        if cleanup:
            _cleanup_navidrome_recovery_journal(root_fd, journal_name, journal_fd)
    finally:
        os.close(journal_fd)
        os.close(root_fd)


def _rollback_navidrome_recovery_journal(
    config_manager, snapshot_dir: str, entries: list[dict[str, Any]]
) -> None:
    root_fd, journal_name, journal_fd = _open_navidrome_recovery_journal(
        config_manager, snapshot_dir
    )
    try:
        _restore_navidrome_database_snapshot(
            snapshot_dir, entries, journal_fd=journal_fd
        )
        manifest = _read_navidrome_recovery_manifest(journal_fd)
        manifest["state"] = "restored"
        _write_navidrome_recovery_manifest(journal_fd, manifest)
        _cleanup_navidrome_recovery_journal(root_fd, journal_name, journal_fd)
    finally:
        os.close(journal_fd)
        os.close(root_fd)


def _read_navidrome_recovery_manifest(journal_fd: int) -> dict[str, Any]:
    manifest_fd = os.open(
        _NAVIDROME_RECOVERY_MANIFEST, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=journal_fd
    )
    try:
        info = os.fstat(manifest_fd)
        effective_uid = getattr(os, "geteuid", lambda: info.st_uid)()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != effective_uid
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 1024 * 1024
        ):
            raise ServiceResetError(
                "Navidrome recovery metadata is not a private regular file."
            )
        chunks = []
        remaining = info.st_size
        while remaining:
            chunk = os.read(manifest_fd, min(remaining, 64 * 1024))
            if not chunk:
                raise ServiceResetError("Navidrome recovery metadata is truncated.")
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(manifest_fd)
    try:
        manifest = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ServiceResetError("Navidrome recovery metadata is invalid.") from error
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != _NAVIDROME_RECOVERY_FORMAT
        or manifest.get("state") not in {"prepared", "restored", "committed"}
        or not isinstance(manifest.get("entries"), list)
        or not manifest["entries"]
    ):
        raise ServiceResetError("Navidrome recovery metadata has an invalid schema.")
    return manifest


def _manifest_integer(entry: dict[str, Any], key: str) -> int:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ServiceResetError(
            "Navidrome recovery metadata has invalid file identities."
        )
    return value


def _validated_navidrome_recovery_entries(
    manifest: dict[str, Any], journal_path: str
) -> list[dict[str, Any]]:
    entries = []
    paths = set()
    snapshots = set()
    for value in manifest["entries"]:
        if not isinstance(value, dict):
            raise ServiceResetError("Navidrome recovery metadata has an invalid entry.")
        path = value.get("path")
        snapshot_name = value.get("snapshot")
        if (
            not isinstance(path, str)
            or path != _normalized_absolute(path)
            or os.path.basename(path) in {"", ".", ".."}
            or not _NAVIDROME_RECOVERY_SNAPSHOT_NAME.fullmatch(str(snapshot_name or ""))
            or path in paths
            or snapshot_name in snapshots
        ):
            raise ServiceResetError(
                "Navidrome recovery metadata names an unsafe or duplicate file."
            )
        paths.add(path)
        snapshots.add(snapshot_name)
        digest = value.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ServiceResetError(
                "Navidrome recovery metadata has an invalid digest."
            )
        target = {
            "path": path,
            "device": _manifest_integer(value, "device"),
            "inode": _manifest_integer(value, "inode"),
            "parent_device": _manifest_integer(value, "parent_device"),
            "parent_inode": _manifest_integer(value, "parent_inode"),
            "parent_mount_id": _manifest_integer(value, "parent_mount_id"),
            "mount_id": _manifest_integer(value, "mount_id"),
        }
        source_info = SimpleNamespace(
            st_mode=_manifest_integer(value, "mode"),
            st_uid=_manifest_integer(value, "uid"),
            st_gid=_manifest_integer(value, "gid"),
            st_size=_manifest_integer(value, "size"),
        )
        entries.append(
            {
                "target": target,
                "snapshot_name": snapshot_name,
                "snapshot_path": os.path.join(journal_path, snapshot_name),
                "source_info": source_info,
                "sha256": digest,
            }
        )
    return entries


def _validate_navidrome_recovery_snapshot_files(
    journal_fd: int, entries: list[dict[str, Any]]
) -> None:
    for entry in entries:
        snapshot_fd = os.open(
            entry["snapshot_name"], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=journal_fd
        )
        try:
            info = os.fstat(snapshot_fd)
            expected = entry["source_info"]
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != expected.st_size
                or stat.S_IMODE(info.st_mode) != stat.S_IMODE(expected.st_mode)
                or info.st_uid != expected.st_uid
                or info.st_gid != expected.st_gid
                or _sha256_fd(snapshot_fd) != entry["sha256"]
            ):
                raise ServiceResetError(
                    "A Navidrome recovery copy is incomplete or changed; it was retained."
                )
        finally:
            os.close(snapshot_fd)


def recover_navidrome_reset_journals(config_manager) -> int:
    """Restore incomplete Navidrome resets before the service can be started.

    The journals live beside DUMB's config file, outside Navidrome cleanup
    targets. A ``prepared`` journal means deletion may have started and must be
    rolled back. ``restored`` and ``committed`` journals are cleanup-only.
    """
    if os.name != "posix":
        return 0
    opened_root = _navidrome_recovery_root(config_manager, create=False)
    if opened_root is None:
        return 0
    root_path, root_fd = opened_root
    recovered = 0
    try:
        journal_names = sorted(os.listdir(root_fd))
        for journal_name in journal_names:
            if not _NAVIDROME_RECOVERY_JOURNAL_NAME.fullmatch(journal_name):
                raise ServiceResetError(
                    "Navidrome recovery storage contains an unexpected journal; it was retained."
                )
            journal_fd = os.open(
                journal_name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=root_fd,
            )
            try:
                journal_info = os.fstat(journal_fd)
                effective_uid = getattr(os, "geteuid", lambda: journal_info.st_uid)()
                if (
                    not stat.S_ISDIR(journal_info.st_mode)
                    or journal_info.st_uid != effective_uid
                    or stat.S_IMODE(journal_info.st_mode) & 0o077
                ):
                    raise ServiceResetError(
                        "A Navidrome recovery journal is not private; it was retained."
                    )
                try:
                    manifest = _read_navidrome_recovery_manifest(journal_fd)
                except FileNotFoundError:
                    # A crash while copying cannot have deleted a database file:
                    # the manifest is fsynced before the first unlink.
                    continue
                if manifest["state"] == "prepared":
                    journal_path = os.path.join(root_path, journal_name)
                    entries = _validated_navidrome_recovery_entries(
                        manifest, journal_path
                    )
                    _validate_navidrome_recovery_snapshot_files(journal_fd, entries)
                    _restore_navidrome_database_snapshot(
                        journal_path, entries, journal_fd=journal_fd
                    )
                    manifest["state"] = "restored"
                    _write_navidrome_recovery_manifest(journal_fd, manifest)
                    recovered += 1
                _cleanup_navidrome_recovery_journal(root_fd, journal_name, journal_fd)
            finally:
                os.close(journal_fd)
        return recovered
    finally:
        os.close(root_fd)


def _remove_navidrome_database_targets(
    targets: list[dict[str, Any]],
    config_manager,
) -> tuple[list[str], str, list[dict[str, Any]]]:
    """Remove SQLite files while retaining the complete recovery snapshot.

    The caller owns the snapshot until every later file cleanup, final database
    validation, and configuration persistence step has committed.
    """
    snapshot_dir, entries = _snapshot_navidrome_database_targets(
        targets, config_manager
    )
    if not entries:
        return [], "", []
    removed = []
    try:
        for entry in entries:
            target = entry["target"]
            if _delete_navidrome_database_target(target):
                removed.append(target["path"])
    except Exception as error:
        try:
            _rollback_navidrome_recovery_journal(config_manager, snapshot_dir, entries)
        except Exception as recovery_error:
            raise recovery_error from error
        raise
    return removed, snapshot_dir, entries


def _delete_target(target: dict[str, Any], *, dry_run=False) -> bool:
    path = target["path"]
    if target["operation"] == "clear_directory":
        return _clear_directory(target, dry_run=dry_run)
    if target["operation"] == "delete_file":
        if target.get("preflight_blocked"):
            raise ServiceResetError(
                "A cleanup file is a separate mountpoint or could not be pinned safely; no service paths were removed."
            )
        if str(target.get("source", "")).startswith("navidrome_database"):
            return _delete_navidrome_database_target(target, dry_run=dry_run)
        if not target.get("exists"):
            if os.path.lexists(path):
                raise ServiceResetError(
                    "A cleanup file appeared after the removal preview; refresh before confirming."
                )
            return False
        if any(
            target.get(key) is None
            for key in (
                "device",
                "inode",
                "mode",
                "parent_device",
                "parent_inode",
                "parent_mount_id",
                "mount_id",
            )
        ):
            raise ServiceResetError(
                "The managed file changed after the removal preview."
            )
        parent_fd = None
        file_fd = None
        try:
            parent_fd = _open_directory_without_symlinks(os.path.dirname(path))
            parent_info = os.fstat(parent_fd)
            if (parent_info.st_dev, parent_info.st_ino) != (
                target["parent_device"],
                target["parent_inode"],
            ) or _mount_id_for_fd(parent_fd) != target["parent_mount_id"]:
                raise ServiceResetError(
                    "The managed file changed after the removal preview."
                )
            file_fd = _open_path_at(parent_fd, os.path.basename(path))
            info = os.fstat(file_fd)
            mount_id = _mount_id_for_fd(file_fd)
            if (
                (info.st_dev, info.st_ino, info.st_mode)
                != (
                    target["device"],
                    target["inode"],
                    target["mode"],
                )
                or mount_id != target["mount_id"]
                or mount_id != target["parent_mount_id"]
            ):
                raise ServiceResetError(
                    "The managed file changed after the removal preview or is a separate mountpoint. Refresh before confirming."
                )
            if not dry_run:
                os.unlink(os.path.basename(path), dir_fd=parent_fd)
        except FileNotFoundError:
            return False
        except ServiceResetError:
            raise
        except OSError as error:
            raise ServiceResetError(
                "The managed file changed or could not be removed safely."
            ) from error
        finally:
            if file_fd is not None:
                os.close(file_fd)
            if parent_fd is not None:
                os.close(parent_fd)
        return True
    raise ServiceResetError("Unknown managed cleanup operation.")


def _stop_and_verify(process_handler, process_name: str) -> None:
    process = None
    process_group = None
    process_names = getattr(process_handler, "process_names", None)
    if isinstance(process_names, dict):
        internal_name = process_name
        prefixed_name = getattr(process_handler, "_prefixed_name", None)
        if callable(prefixed_name):
            internal_name = (
                process_name
                if process_name in process_names
                else prefixed_name(process_name)
            )
        process = process_names.get(internal_name)
        if process is not None:
            try:
                process_group = os.getpgid(process.pid)
            except (OSError, AttributeError):
                process_group = None

    stop_result = process_handler.stop_process(process_name)
    if stop_result is False or (
        isinstance(stop_result, tuple) and bool(stop_result) and stop_result[0] is False
    ):
        raise ServiceResetError(
            "The selected service refused to stop completely; no files or configuration were changed."
        )
    process_alive = process is not None and process.poll() is None
    group_alive = False
    group_check = getattr(process_handler, "_process_group_alive", None)
    if process_group is not None and callable(group_check):
        group_alive = group_check(process_group)
    if process_alive or group_alive:
        raise ServiceResetError(
            "The selected service did not stop completely; no files or configuration were changed."
        )


def _apply_config_reset(
    config_manager, preview: dict[str, Any], defaults: dict[str, Any]
) -> None:
    resolved = _resolve_service(config_manager, preview["process_name"])
    template_name, template = _default_template(defaults, resolved)
    service_key = resolved["service_key"]
    instance_name = resolved["instance_name"]
    if preview["config_action"] == "remove_instance":
        instances = config_manager.config[service_key].get("instances")
        if not isinstance(instances, dict) or instance_name not in instances:
            raise ServiceResetError("The selected instance no longer exists.")
        del instances[instance_name]
        # ConfigManager's normal default merge restores the built-in template
        # whenever an instance map is empty. Persist that stable state now so
        # observers never see an intermediate ``instances: {}`` and a later,
        # apparently unrelated config save does not appear to change it.
        if not instances:
            template["enabled"] = False
            instances[template_name] = template
    elif instance_name is None:
        template["enabled"] = False
        if service_key in {"navidrome", "kavita"}:
            fields = (
                ("runtime_dir", "config_dir", "data_dir", "music_folder", "port")
                if service_key == "navidrome"
                else ("runtime_dir", "config_dir", "data_dir", "port")
            )
            for field in fields:
                if field in resolved["current"]:
                    template[field] = copy.deepcopy(resolved["current"][field])
        config_manager.config[service_key] = template
    else:
        instances = config_manager.config[service_key].get("instances")
        if not isinstance(instances, dict):
            raise ServiceResetError("The selected instance no longer exists.")
        if instance_name == template_name:
            template["enabled"] = False
            instances[instance_name] = template
        elif service_key == "kometa":
            # Generic name substitution would rewrite Kometa-Team/Kometa.
            current = resolved["current"]
            for field in ("process_name", "config_dir", "config_file", "log_file"):
                template[field] = current[field]
            venv = Path(current["config_dir"]) / "venv"
            template["exclude_dirs"] = [str(venv)]
            template["command"][0] = str(venv / "bin/python")
            command = current.get("command") or []
            if (
                len(command) >= 2
                and command[-2] == "--times"
                and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", str(command[-1]))
            ):
                template["command"].extend(command[-2:])
            instances[instance_name] = template
        else:
            instances[instance_name] = _reset_instance_config(
                template, resolved["current"]
            )
    config_manager.save_config()


def _validate_navidrome_database_target_set(
    preview: dict[str, Any], *, after_cleanup=False
) -> None:
    """Reject SQLite companions using the path pinned before cleanup starts."""
    if preview.get("service_key") != "navidrome" or not preview.get(
        "navidrome_database_cleanup_planned"
    ):
        return

    database_path = preview.get("navidrome_database_path_for_cleanup")
    if database_path is None:
        return
    if not isinstance(database_path, str):
        raise ServiceResetError(
            "Navidrome's SQLite location could not be revalidated after stopping; no service paths were removed."
        )
    try:
        database_path = _normalized_absolute(database_path)
    except ServiceResetError as error:
        raise ServiceResetError(
            "Navidrome's SQLite location could not be revalidated after stopping; no service paths were removed."
        ) from error

    planned_files = {
        target["path"]
        for target in preview.get("file_targets", [])
        if str(target.get("source", "")).startswith("navidrome_database")
    }
    clearing_directories = [
        target["path"]
        for target in preview.get("file_targets", [])
        if target.get("operation") == "clear_directory"
    ]
    for candidate in (
        f"{database_path}-wal",
        f"{database_path}-shm",
        f"{database_path}-journal",
        database_path,
    ):
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ServiceResetError(
                "A Navidrome SQLite file could not be inspected after stopping; no service paths were removed."
            ) from error

        if not after_cleanup and (
            candidate in planned_files
            or any(
                _is_within(candidate, directory) for directory in clearing_directories
            )
        ):
            continue
        if after_cleanup:
            raise ServiceResetError(
                "A Navidrome SQLite file remains or appeared after cleanup; the configuration reset was aborted."
            )
        raise ServiceResetError(
            "A Navidrome SQLite file appeared after the removal preview; refresh the preview before confirming."
        )


def _execute_service_reset_after_admission(
    config_manager,
    process_handler,
    preview: dict[str, Any],
    before_stop: Callable[[], None] | None,
    confirmation: str,
    preview_token: str | None,
    token_secret: str | bytes | None,
) -> dict[str, Any]:
    if preview["action"] == "remove":
        for target in preview["file_targets"]:
            _delete_target(target, dry_run=True)
    if before_stop is not None:
        before_stop()
    _stop_and_verify(process_handler, preview["process_name"])
    if preview.get("service_key") == "navidrome":
        # A previous process may have crashed after unlinking only part of the
        # SQLite file set. Recover it while the service lifecycle guard still
        # owns Navidrome and before this reset plans any further cleanup.
        recover_navidrome_reset_journals(config_manager)

    # Rebuild and revalidate the preview only after the service is stopped, then
    # hold the shared config lock from that point through filesystem changes and
    # persistence. An API edit to config_dir during the stop therefore invalidates
    # the removal token instead of redirecting cleanup to a new destination.
    with CONFIGURATION_WRITE_LOCK:
        current_preview = build_service_reset_preview(
            config_manager,
            preview["process_name"],
            preview["action"],
            _include_private_target_metadata=True,
            _token_secret=token_secret,
        )
        if str(confirmation or "") != current_preview["confirmation"]:
            raise ServiceResetError("Confirmation must exactly match the process name.")
        if current_preview["configuration_fingerprint"] != preview.get(
            "configuration_fingerprint"
        ):
            raise ServiceResetError(
                "The service configuration changed after preview. Refresh the preview before confirming."
            )
        if current_preview["action"] in {"detach", "remove"} and not preview_token:
            raise ServiceResetError(
                "A current removal preview is required. Refresh the preview before confirming."
            )

        # Preserve the originally previewed file identities. A fresh preview
        # may have new inode data after a stop-time race; validating the old
        # identities below must refuse those replacements instead of adopting
        # them as newly approved cleanup targets.
        current_preview = preview
        if current_preview["action"] == "remove":
            _validate_navidrome_database_target_set(current_preview)
            for target in current_preview["file_targets"]:
                _delete_target(target, dry_run=True)

        config_before = copy.deepcopy(config_manager.config)
        backup_path = _write_private_config_backup(
            config_manager, current_preview["process_name"]
        )
        removed_paths = []
        cleanup_warnings = []
        recovery_snapshot = None
        deferred_config = None
        try:
            if current_preview["action"] == "remove":
                database_targets = [
                    target
                    for target in current_preview["file_targets"]
                    if str(target.get("source", "")).startswith("navidrome_database")
                ]
                if database_targets:
                    _validate_navidrome_database_target_set(current_preview)
                    (
                        database_paths,
                        snapshot_dir,
                        snapshot_entries,
                    ) = _remove_navidrome_database_targets(
                        database_targets, config_manager
                    )
                    removed_paths.extend(database_paths)
                    if snapshot_dir:
                        recovery_snapshot = (snapshot_dir, snapshot_entries)
                for target in current_preview["file_targets"]:
                    if str(target.get("source", "")).startswith("navidrome_database"):
                        continue
                    # A prepared journal can restore the external database after
                    # an exception or restart. Keep its encryption key until the
                    # journal commits; a restored DB without this key is unusable.
                    if recovery_snapshot and target.get("source") == "config_dir":
                        deferred_config = target
                        continue
                    if _delete_target(target):
                        removed_paths.append(target["path"])
                _validate_navidrome_database_target_set(
                    current_preview, after_cleanup=True
                )
            defaults = _load_defaults(config_manager)
            _apply_config_reset(config_manager, current_preview, defaults)
        except Exception as error:
            config_manager.config = config_before
            if recovery_snapshot is not None:
                snapshot_dir, snapshot_entries = recovery_snapshot
                try:
                    _rollback_navidrome_recovery_journal(
                        config_manager, snapshot_dir, snapshot_entries
                    )
                except Exception as recovery_error:
                    raise recovery_error from error
            raise

        if recovery_snapshot is not None:
            snapshot_dir, _snapshot_entries = recovery_snapshot
            try:
                # Persist the commit decision before deleting any recovery
                # material. If that write fails, the prepared journal remains
                # and the next start restores the complete SQLite set.
                _set_navidrome_recovery_state(
                    config_manager, snapshot_dir, "committed", cleanup=True
                )
            except (OSError, ServiceResetError) as error:
                cleanup_warnings.append(
                    "Navidrome's reset configuration was saved, but its durable "
                    "database recovery journal could not be committed or cleaned. "
                    "The complete database copy was retained and will be checked "
                    f"before Navidrome starts: {error}"
                )

            else:
                if deferred_config is not None:
                    try:
                        if _delete_target(deferred_config):
                            removed_paths.append(deferred_config["path"])
                    except (OSError, ServiceResetError) as error:
                        cleanup_warnings.append(
                            f"Navidrome removal committed, but configuration cleanup was incomplete: {error}"
                        )

        result = {
            **_public_service_reset_preview(current_preview),
            "status": "completed",
            "config_backup_path": backup_path,
            "removed_paths": removed_paths,
        }
        if cleanup_warnings:
            result["cleanup_warnings"] = cleanup_warnings
        return result


def execute_service_reset(
    config_manager,
    process_handler,
    process_name: str,
    action: str,
    confirmation: str,
    preview_token: str | None = None,
    before_stop: Callable[[], None] | None = None,
    _token_secret: str | bytes | None = None,
) -> dict[str, Any]:
    preview = build_service_reset_preview(
        config_manager,
        process_name,
        action,
        _include_private_target_metadata=True,
        _token_secret=_token_secret,
    )
    if str(confirmation or "") != preview["confirmation"]:
        raise ServiceResetError("Confirmation must exactly match the process name.")
    if preview_token is not None and not service_reset_preview_token_matches(
        preview, preview_token
    ):
        raise ServiceResetError(
            "The service configuration changed after preview. Refresh the preview before confirming."
        )
    if preview["action"] in {"detach", "remove"} and not preview_token:
        raise ServiceResetError(
            "A current removal preview is required. Refresh the preview before confirming."
        )

    guard = getattr(process_handler, "service_reset_guard", None)
    if callable(guard):
        try:
            if preview["action"] == "remove" and (
                preview["file_targets"]
                or preview.get("navidrome_database_cleanup_planned")
            ):
                lifecycle_guard = guard(preview["process_name"])
            else:
                # Removing a custom instance with no cleanup targets is also
                # configuration-only. Still stop the selected service
                # and write its config. Block any concurrent managed start for
                # the whole operation, but don't require unrelated services to
                # stop because no shared runtime files are being removed.
                lifecycle_guard = guard(
                    preview["process_name"], require_siblings_stopped=False
                )
            with lifecycle_guard:
                return _execute_service_reset_after_admission(
                    config_manager,
                    process_handler,
                    preview,
                    before_stop,
                    confirmation,
                    preview_token,
                    _token_secret,
                )
        except ServiceLifecycleBusy as error:
            raise ServiceResetError(str(error)) from error

    return _execute_service_reset_after_admission(
        config_manager,
        process_handler,
        preview,
        before_stop,
        confirmation,
        preview_token,
        _token_secret,
    )
