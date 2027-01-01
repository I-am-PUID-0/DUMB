"""Protect media-server libraries while storage dependencies are unavailable.

The coordinator deliberately separates planned maintenance from unexpected
outages. Planned work may stop an idle media server, while outage handling
first inhibits scans and preserves active playback. All vendor mutations are
snapshotted so they can be restored after the dependency is stable again.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import requests

from utils.config_loader import CONFIG_MANAGER
from utils.infinidysk_migration_admission import (
    ACTIVE_NAMESPACE_MIGRATION_BLOCKER,
    INFINIDYSK_MIGRATION_ADMISSION_LOCK,
    infinidysk_namespace_migration_active,
)
from utils.notifications import notify_event
from utils.private_files import atomic_write_private_text

MEDIA_KEYS = ("plex", "jellyfin", "emby", "silo")
STORAGE_KEYS = {
    "rclone",
    "infinidysk",
    "decypharr",
    "zurg",
    "altmount",
    "cli_debrid",
}
PLEX_LIBRARY_SETTING_IDS = (
    "autoEmptyTrash",
    "fSEventLibraryUpdatesEnabled",
    "fSEventLibraryPartialScanEnabled",
    "scheduledLibraryUpdatesEnabled",
    "scheduledLibraryUpdateInterval",
)
PLEX_ACTIVITY_TIMEOUT_SECONDS = 8
PLEX_LIBRARY_OPERATION_TIMEOUT_SECONDS = 120
PLEX_LIBRARY_VERIFY_ATTEMPTS = 12
PLEX_LIBRARY_VERIFY_DELAY_SECONDS = 5
STATE_PATH = "/config/media-protection/state.json"


def _normalize_name(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _process_stop_error(result: Any) -> str | None:
    if result is False:
        return "The process handler refused to stop the service."
    if isinstance(result, tuple) and result and result[0] is False:
        reason = result[1] if len(result) > 1 else None
        return (
            str(reason)
            if reason
            else "The process handler refused to stop the service."
        )
    return None


def _request_process_stop(process_handler, process_name: str) -> str | None:
    try:
        return _process_stop_error(process_handler.stop_process(process_name))
    except Exception as error:
        return str(error) or "The process handler failed to stop the service."


def _process_config(process_name: str) -> tuple[str | None, dict | None]:
    key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
    if not key:
        return None, None
    return key, CONFIG_MANAGER.get_instance(instance_name, key)


def _media_processes() -> list[tuple[str, str, dict]]:
    result = []
    for key in MEDIA_KEYS:
        config = CONFIG_MANAGER.get(key, {}) or {}
        if not isinstance(config, dict) or not config.get("enabled"):
            continue
        process_name = str(config.get("process_name") or "").strip()
        if process_name:
            result.append((key, process_name, config))
    return result


def _global_config() -> dict:
    dumb = CONFIG_MANAGER.get("dumb", {}) or {}
    root = dumb.get("media_protection")
    if not isinstance(root, dict):
        root = {
            "enabled": True,
            "recovery_stabilization_seconds": 30,
            "recovery_timeout_seconds": 180,
            "monitor_interval_seconds": 5,
            "services": [],
        }
        dumb["media_protection"] = root
    return root


def protection_policy(process_name: str) -> dict:
    root = _global_config()
    policy = {
        "process_name": process_name,
        "enabled": True,
        "api_key": "",
        "stop_when_idle_on_outage": True,
        "protected_mounts": [],
    }
    target = _normalize_name(process_name)
    for entry in root.get("services", []) or []:
        if not isinstance(entry, dict):
            continue
        if _normalize_name(entry.get("process_name")) == target:
            policy.update(entry)
            break
    policy["enabled"] = (
        bool(root.get("enabled", True)) and policy.get("enabled", True) is not False
    )
    policy["api_key_configured"] = bool(str(policy.get("api_key") or "").strip())
    return policy


def public_policy(process_name: str) -> dict:
    policy = copy.deepcopy(protection_policy(process_name))
    policy["api_key"] = ""
    return policy


def save_policy(process_name: str, updates: dict) -> dict:
    root = _global_config()
    services = root.setdefault("services", [])
    target = _normalize_name(process_name)
    current = None
    for entry in services:
        if (
            isinstance(entry, dict)
            and _normalize_name(entry.get("process_name")) == target
        ):
            current = entry
            break
    if current is None:
        current = {"process_name": process_name}
        services.append(current)

    allowed = {
        "enabled",
        "api_key",
        "stop_when_idle_on_outage",
        "protected_mounts",
    }
    for key, value in updates.items():
        if key not in allowed:
            continue
        if key == "api_key":
            value = str(value or "").strip()
        if key == "protected_mounts":
            value = sorted(
                {
                    str(path).strip()
                    for path in (value or [])
                    if str(path).strip().startswith("/")
                }
            )
        current[key] = value
    CONFIG_MANAGER.save_config()
    return public_policy(process_name)


def save_global_settings(updates: dict) -> dict:
    root = _global_config()
    bounds = {
        "recovery_stabilization_seconds": (5, 600),
        "recovery_timeout_seconds": (30, 3600),
        "monitor_interval_seconds": (2, 60),
    }
    if "enabled" in updates:
        root["enabled"] = bool(updates["enabled"])
    for key, (minimum, maximum) in bounds.items():
        if key in updates and updates[key] is not None:
            root[key] = max(minimum, min(maximum, int(updates[key])))
    CONFIG_MANAGER.save_config()
    return {
        "enabled": bool(root.get("enabled", True)),
        **{key: int(root.get(key, minimum)) for key, (minimum, _) in bounds.items()},
    }


class MediaServerAdapter:
    def __init__(self, key: str, process_name: str, config: dict, policy: dict, logger):
        self.key = key
        self.process_name = process_name
        self.config = config
        self.policy = policy
        self.logger = logger

    def activity(self) -> dict:
        raise NotImplementedError

    def enter_scan_guard(self) -> dict:
        raise NotImplementedError

    def restore_scan_guard(self, snapshot: dict) -> list[str]:
        raise NotImplementedError

    def library_paths(self) -> list[dict]:
        """Return stable library identifiers and their configured source paths."""
        raise NotImplementedError

    def replace_library_paths(self, libraries: list[dict]) -> list[dict]:
        """Replace library source paths with an exact previously inventoried set."""
        raise NotImplementedError

    def server_identity(self) -> dict:
        """Return stable server identity when the vendor API exposes one."""
        return {}


class PlexAdapter(MediaServerAdapter):
    def _connect(self, timeout: int = PLEX_ACTIVITY_TIMEOUT_SECONDS):
        from utils.plex_dbrepair import _plex_token, _plex_url
        from plexapi.server import PlexServer

        dumb = CONFIG_MANAGER.get("dumb", {}) or {}
        token = _plex_token(self.config, dumb)
        if not token:
            raise RuntimeError("Plex token is not configured")
        return PlexServer(_plex_url(self.config, dumb), token, timeout=timeout)

    def _connect_for_library_operation(self):
        return self._connect(timeout=PLEX_LIBRARY_OPERATION_TIMEOUT_SECONDS)

    def activity(self) -> dict:
        try:
            from utils.plex_dbrepair import _has_scheduled_recordings

            plex = self._connect()
            sessions = plex.sessions()
            recording = _has_scheduled_recordings(plex)
            if recording is None:
                raise RuntimeError("Plex DVR activity could not be determined")
            return {
                "state": "busy" if sessions or recording else "idle",
                "active_sessions": len(sessions),
                "recording": bool(recording),
                "reason": (
                    "Active playback or DVR recording"
                    if sessions or recording
                    else None
                ),
            }
        except Exception as error:
            return {
                "state": "unknown",
                "active_sessions": None,
                "recording": None,
                "reason": str(error),
            }

    def server_identity(self) -> dict:
        plex = self._connect_for_library_operation()
        return {
            "name": str(getattr(plex, "friendlyName", "") or "Plex"),
            "machine_identifier": str(getattr(plex, "machineIdentifier", "") or ""),
            "version": str(getattr(plex, "version", "") or ""),
        }

    def library_settings(self) -> dict:
        plex = self._connect()
        values = {}
        for setting_id in PLEX_LIBRARY_SETTING_IDS:
            setting = plex.settings.get(setting_id)
            values[setting_id] = {
                "value": setting.value,
                "label": setting.label,
                "summary": setting.summary,
                "type": setting.type,
                "choices": setting.enumValues,
            }
        return values

    def update_library_settings(self, updates: dict) -> dict:
        plex = self._connect()
        changed = False
        for setting_id, value in updates.items():
            if setting_id not in PLEX_LIBRARY_SETTING_IDS:
                continue
            setting = plex.settings.get(setting_id)
            if setting.value != value:
                setting.set(value)
                changed = True
        if changed:
            plex.settings.save()
        return self.library_settings()

    def enter_scan_guard(self) -> dict:
        plex = self._connect_for_library_operation()
        snapshot = {"settings": {}, "changed": []}
        for setting_id in (
            "autoEmptyTrash",
            "fSEventLibraryUpdatesEnabled",
            "scheduledLibraryUpdatesEnabled",
        ):
            setting = plex.settings.get(setting_id)
            snapshot["settings"][setting_id] = setting.value
            if setting.value is not False:
                setting.set(False)
                snapshot["changed"].append(setting_id)
        if snapshot["changed"]:
            plex.settings.save()
        try:
            plex.library.cancelUpdate()
        except Exception as error:
            self.logger.warning("Could not cancel Plex library scan: %s", error)
        return snapshot

    def restore_scan_guard(self, snapshot: dict) -> list[str]:
        plex = self._connect_for_library_operation()
        restored = []
        for setting_id in snapshot.get("changed", []):
            original = (snapshot.get("settings") or {}).get(setting_id)
            setting = plex.settings.get(setting_id)
            if setting.value is False and original is not False:
                setting.set(original)
                restored.append(setting_id)
        if restored:
            plex.settings.save()
        return restored

    def library_paths(self) -> list[dict]:
        plex = self._connect_for_library_operation()
        return [
            {
                "id": str(section.key),
                "name": str(section.title),
                "paths": [str(path) for path in section.locations],
            }
            for section in plex.library.sections()
        ]

    def replace_library_paths(self, libraries: list[dict]) -> list[dict]:
        plex = self._connect_for_library_operation()
        sections = {str(section.key): section for section in plex.library.sections()}
        changed = []
        for desired in libraries or []:
            section_id = str(desired.get("id") or "")
            section = sections.get(section_id)
            if section is None:
                raise RuntimeError(
                    f"Plex library section {section_id or desired.get('name')} no longer exists"
                )
            paths = [str(path) for path in desired.get("paths") or []]
            if not paths:
                raise RuntimeError(
                    f"Refusing to remove every path from Plex library {section.title}"
                )
            if list(section.locations) != paths:
                try:
                    section.edit(location=paths)
                except requests.exceptions.Timeout as error:
                    self.logger.warning(
                        "Plex library %s update timed out; verifying whether Plex committed the requested paths",
                        section.title,
                    )
                    if not self._wait_for_library_paths(section_id, paths):
                        raise RuntimeError(
                            f"Plex library {section.title} update timed out and the requested paths could not be verified"
                        ) from error
                changed.append(
                    {"id": section_id, "name": str(section.title), "paths": paths}
                )
        return changed

    def _wait_for_library_paths(self, section_id: str, paths: list[str]) -> bool:
        """Confirm a timed-out Plex mutation without blindly submitting it again."""
        for attempt in range(PLEX_LIBRARY_VERIFY_ATTEMPTS):
            try:
                plex = self._connect_for_library_operation()
                section = next(
                    (
                        candidate
                        for candidate in plex.library.sections()
                        if str(candidate.key) == str(section_id)
                    ),
                    None,
                )
                if section is not None and list(section.locations) == paths:
                    return True
            except Exception as error:
                self.logger.debug(
                    "Plex library %s verification attempt %s failed: %s",
                    section_id,
                    attempt + 1,
                    error,
                )
            if attempt + 1 < PLEX_LIBRARY_VERIFY_ATTEMPTS:
                time.sleep(PLEX_LIBRARY_VERIFY_DELAY_SECONDS)
        return False


class MediaBrowserAdapter(MediaServerAdapter):
    @staticmethod
    def _normalise_jellyfin_dto(value):
        """Support Jellyfin 12 camelCase without treating playback as idle.

        Only fields consumed by this adapter are normalized; unknown library
        options and user settings retain their names and values for round trips.
        Contradictory aliases fail closed rather than choosing an idle value.
        """
        names = {
            "NowPlayingItem",
            "Id",
            "ItemId",
            "Name",
            "Key",
            "Description",
            "Category",
            "State",
            "Triggers",
            "LibraryOptions",
            "EnableRealtimeMonitor",
            "Locations",
            "Items",
        }
        if isinstance(value, list):
            return [MediaBrowserAdapter._normalise_jellyfin_dto(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {
            key: MediaBrowserAdapter._normalise_jellyfin_dto(item)
            for key, item in value.items()
        }
        for canonical in names:
            alias = canonical[0].lower() + canonical[1:]
            if alias not in result:
                continue
            if canonical in result and (
                type(result[canonical]) is not type(result[alias])
                or result[canonical] != result[alias]
            ):
                raise RuntimeError(
                    "The media server returned conflicting activity/configuration fields"
                )
            result[canonical] = result.pop(alias)
        return result

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        host = str(self.config.get("host") or "127.0.0.1")
        port = int(self.config.get("port") or 8096)
        self.base_url = f"http://{host}:{port}"
        self.api_key = str(self.policy.get("api_key") or "").strip()

    def _request(self, method: str, path: str, **kwargs):
        if not self.api_key:
            raise RuntimeError(f"{self.key.title()} API key is not configured")
        if any(
            ord(character) < 32 or ord(character) >= 127 for character in self.api_key
        ):
            raise RuntimeError(
                "The media server API key contains invalid header characters"
            )
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["X-Emby-Token"] = self.api_key
        if self.key == "jellyfin":
            headers["Authorization"] = f"MediaBrowser Token={json.dumps(self.api_key)}"
        response = requests.request(
            method,
            f"{self.base_url}{path}",
            headers=headers,
            timeout=8,
            **kwargs,
        )
        response.raise_for_status()
        if not response.content:
            return None
        value = response.json()
        return self._normalise_jellyfin_dto(value) if self.key == "jellyfin" else value

    @staticmethod
    def _scan_tasks(tasks: list[dict]) -> list[dict]:
        matches = []
        for task in tasks:
            label = " ".join(
                str(task.get(field) or "")
                for field in ("Key", "Name", "Description", "Category")
            ).lower()
            if "scan media library" in label or "refreshlibrary" in label:
                matches.append(task)
        return matches

    def activity(self) -> dict:
        try:
            sessions = self._request("GET", "/Sessions") or []
            active = [session for session in sessions if session.get("NowPlayingItem")]
            tasks = self._request("GET", "/ScheduledTasks") or []
            scan_tasks = self._scan_tasks(tasks)
            if any(
                not isinstance(task.get("State"), str)
                or task["State"].lower() not in {"idle", "running", "cancelling"}
                for task in scan_tasks
            ):
                raise RuntimeError(
                    "The media server returned an unsupported library-scan activity state"
                )
            running = [
                task
                for task in scan_tasks
                if str(task.get("State") or "").lower() in {"running", "cancelling"}
            ]
            busy = bool(active or running)
            return {
                "state": "busy" if busy else "idle",
                "active_sessions": len(active),
                "active_scans": len(running),
                "reason": "Active playback or library scan" if busy else None,
            }
        except Exception as error:
            return {
                "state": "unknown",
                "active_sessions": None,
                "active_scans": None,
                "reason": str(error),
            }

    def _virtual_folders(self) -> list[dict]:
        try:
            result = self._request("GET", "/Library/VirtualFolders")
        except Exception:
            result = self._request("GET", "/Library/VirtualFolders/Query")
        if isinstance(result, dict):
            return result.get("Items") or result.get("items") or []
        return result or []

    def _update_library_options(self, folder: dict, options: dict) -> None:
        item_id = folder.get("ItemId") or folder.get("Id")
        if not item_id:
            return
        self._request(
            "POST",
            "/Library/VirtualFolders/LibraryOptions",
            json={"Id": item_id, "LibraryOptions": options},
        )

    def enter_scan_guard(self) -> dict:
        tasks = self._request("GET", "/ScheduledTasks") or []
        snapshot = {"tasks": [], "libraries": []}
        for task in self._scan_tasks(tasks):
            task_id = task.get("Id") or task.get("Key")
            if not task_id:
                continue
            triggers = copy.deepcopy(task.get("Triggers") or [])
            snapshot["tasks"].append({"id": task_id, "triggers": triggers})
            if str(task.get("State") or "").lower() in {"running", "cancelling"}:
                try:
                    self._request("DELETE", f"/ScheduledTasks/Running/{task_id}")
                except Exception as error:
                    self.logger.warning(
                        "Could not stop %s library scan: %s", self.key, error
                    )
            if triggers:
                self._request("POST", f"/ScheduledTasks/{task_id}/Triggers", json=[])

        for folder in self._virtual_folders():
            options = copy.deepcopy(folder.get("LibraryOptions") or {})
            if options.get("EnableRealtimeMonitor") is not True:
                continue
            snapshot["libraries"].append(
                {
                    "id": folder.get("ItemId") or folder.get("Id"),
                    "options": options,
                }
            )
            guarded = copy.deepcopy(options)
            guarded["EnableRealtimeMonitor"] = False
            self._update_library_options(folder, guarded)
        return snapshot

    def restore_scan_guard(self, snapshot: dict) -> list[str]:
        restored = []
        current_tasks = self._request("GET", "/ScheduledTasks") or []
        current_by_id = {
            str(task.get("Id") or task.get("Key")): task for task in current_tasks
        }
        for task in snapshot.get("tasks", []):
            task_id = str(task.get("id") or "")
            current = current_by_id.get(task_id) or {}
            if not (current.get("Triggers") or []) and task.get("triggers"):
                self._request(
                    "POST",
                    f"/ScheduledTasks/{task_id}/Triggers",
                    json=task["triggers"],
                )
                restored.append(f"task:{task_id}")
        current_folders = {
            str(folder.get("ItemId") or folder.get("Id")): folder
            for folder in self._virtual_folders()
        }
        for library in snapshot.get("libraries", []):
            item_id = str(library.get("id") or "")
            current = current_folders.get(item_id) or {}
            options = copy.deepcopy(current.get("LibraryOptions") or {})
            if options.get("EnableRealtimeMonitor") is False:
                self._update_library_options(current, library.get("options") or options)
                restored.append(f"library:{item_id}")
        return restored

    def library_paths(self) -> list[dict]:
        return [
            {
                "id": str(folder.get("ItemId") or folder.get("Id") or ""),
                "name": str(folder.get("Name") or ""),
                "paths": [str(path) for path in folder.get("Locations") or []],
            }
            for folder in self._virtual_folders()
        ]

    def replace_library_paths(self, libraries: list[dict]) -> list[dict]:
        current = self.library_paths()
        by_id = {str(item.get("id") or ""): item for item in current if item.get("id")}
        by_name = {str(item.get("name") or ""): item for item in current}
        changed = []
        for desired in libraries or []:
            name = str(desired.get("name") or "")
            existing = by_id.get(str(desired.get("id") or "")) or by_name.get(name)
            if existing is None:
                raise RuntimeError(
                    f"{self.key.title()} library {name or desired.get('id')} no longer exists"
                )
            desired_paths = [str(path) for path in desired.get("paths") or []]
            if not desired_paths:
                raise RuntimeError(
                    f"Refusing to remove every path from {self.key.title()} library {name}"
                )
            current_paths = [str(path) for path in existing.get("paths") or []]
            if current_paths == desired_paths:
                continue
            for path in desired_paths:
                if path not in current_paths:
                    self._request(
                        "POST",
                        "/Library/VirtualFolders/Paths",
                        params={"name": name, "path": path, "refreshLibrary": "false"},
                    )
            for path in current_paths:
                if path not in desired_paths:
                    self._request(
                        "DELETE",
                        "/Library/VirtualFolders/Paths",
                        params={"name": name, "path": path, "refreshLibrary": "false"},
                    )
            changed.append(
                {"id": desired.get("id"), "name": name, "paths": desired_paths}
            )
        return changed


def build_adapter(key: str, process_name: str, logger) -> MediaServerAdapter:
    config = CONFIG_MANAGER.get(key, {}) or {}
    policy = protection_policy(process_name)
    if key == "plex":
        return PlexAdapter(key, process_name, config, policy, logger)
    if key == "silo":
        from utils.silo_media import SiloAdapter

        return SiloAdapter(key, process_name, config, policy, logger)
    return MediaBrowserAdapter(key, process_name, config, policy, logger)


class MediaProtectionManager:
    def __init__(self, process_handler, logger, state_path: str = STATE_PATH):
        self.process_handler = process_handler
        self.logger = logger
        self.state_path = Path(state_path)
        self.lock = threading.RLock()
        self.incidents: dict[str, dict] = {}
        self._stop_event = threading.Event()
        self._monitor_thread = None
        self._load()

    def start(self):
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._stop_event.clear()
        self._monitor_thread = threading.Thread(
            target=self._monitor,
            daemon=True,
            name="media-protection-monitor",
        )
        self._monitor_thread.start()

    def shutdown(self):
        self._stop_event.set()
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=3)

    def _load(self):
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            incidents = payload.get("incidents") if isinstance(payload, dict) else None
            if isinstance(incidents, dict):
                self.incidents = incidents
                for incident in self.incidents.values():
                    if incident.get("status") in {"recovering", "recovery_failed"}:
                        incident["status"] = "waiting_for_recovery"
                    if incident.get("awaiting_operation_completion"):
                        # A persisted planned operation cannot still be running
                        # after the DUMB controller has restarted. Release its
                        # operation hold so normal dependency stabilization can
                        # safely recover media servers after startup.
                        incident["awaiting_operation_completion"] = False
                        incident["operation_success"] = False
                        incident["operation_interrupted_at"] = time.time()
                        incident["operation_completed_at"] = time.time()
                        incident["status"] = "waiting_for_recovery"
        except FileNotFoundError:
            return
        except Exception as error:
            self.logger.warning("Failed to load media protection state: %s", error)

    def _save(self):
        payload = {"version": 1, "incidents": self.incidents}
        atomic_write_private_text(
            self.state_path,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
        )

    def has_blocking_incident(self) -> bool:
        """Return whether a retained incident can still mutate media lifecycle state."""

        with self.lock:
            return any(
                incident.get("status") != "recovered"
                for incident in self.incidents.values()
            )

    def _is_running(self, process_name: str) -> bool:
        target = _normalize_name(process_name)
        for info in list(self.process_handler.processes.values()):
            if _normalize_name(info.get("name")) != target:
                continue
            process = info.get("process_obj")
            return bool(process and process.poll() is None)
        return False

    @staticmethod
    def _mounts_for_target(key: str, config: dict) -> set[str]:
        mounts: set[str] = set()
        if key == "rclone":
            mount_dir = config.get("mount_dir")
            mount_name = config.get("mount_name")
            if mount_dir and mount_name:
                mounts.add(os.path.normpath(os.path.join(mount_dir, mount_name)))
        elif key == "decypharr":
            if config.get("mount_path"):
                mounts.add(os.path.normpath(config["mount_path"]))
        elif key == "altmount":
            for field in ("mount_path", "mount_dir"):
                if config.get(field):
                    mounts.add(os.path.normpath(config[field]))
        elif key in {"infinidysk", "zurg"}:
            if key == "infinidysk":
                from utils.infinidysk_v2_topology import is_v2, selected_topology

                if is_v2(config):
                    instances = (CONFIG_MANAGER.get("rclone") or {}).get(
                        "instances", {}
                    )
                    return {
                        item["path"] for item in selected_topology(config, instances)
                    } or {
                        os.path.normpath(
                            config.get("mount_path") or "/mnt/debrid/infinidysk"
                        )
                    }
            rclone_instances = (CONFIG_MANAGER.get("rclone", {}) or {}).get(
                "instances", {}
            ) or {}
            for instance in rclone_instances.values():
                if not isinstance(instance, dict) or not instance.get("enabled"):
                    continue
                matches = key == "infinidysk" and (
                    str(instance.get("key_type") or "").lower() == "infinidysk"
                    or str(instance.get("core_service") or "").lower() == "infinidysk"
                )
                matches = matches or (key == "zurg" and instance.get("zurg_enabled"))
                if matches and instance.get("mount_dir") and instance.get("mount_name"):
                    mounts.add(
                        os.path.normpath(
                            os.path.join(instance["mount_dir"], instance["mount_name"])
                        )
                    )
        return mounts

    def affected_media_servers(self, process_name: str) -> list[dict]:
        key, config = _process_config(process_name)
        if (
            key not in STORAGE_KEYS
            or not config
            or not config.get("enabled")
            or not _global_config().get("enabled", True)
        ):
            return []
        target_mounts = self._mounts_for_target(key, config)
        affected = []
        for media_key, media_name, media_config in _media_processes():
            policy = protection_policy(media_name)
            if not policy.get("enabled"):
                continue
            # A media server that was already stopped has no active playback
            # or scan behavior to guard, and DUMB must not create a protection
            # incident that implies it changed or will recover that server.
            if not self._is_running(media_name):
                continue
            configured_mounts = {
                os.path.normpath(path)
                for path in (policy.get("protected_mounts") or [])
                if str(path).startswith("/")
            }
            media_mounts = configured_mounts or {
                os.path.normpath(path)
                for path in (media_config.get("wait_for_mounts") or [])
                if str(path).startswith("/")
            }
            if (
                target_mounts
                and media_mounts
                and target_mounts.isdisjoint(media_mounts)
            ):
                continue
            affected.append(
                {
                    "key": media_key,
                    "process_name": media_name,
                    "running": True,
                    "protected_mounts": sorted(media_mounts),
                    "target_mounts": sorted(target_mounts),
                    "policy": public_policy(media_name),
                }
            )
        return affected

    def preflight(self, process_name: str, action: str) -> dict:
        media = self.affected_media_servers(process_name)
        busy = False
        unknown = False
        for entry in media:
            if not entry["running"]:
                activity = {"state": "stopped", "active_sessions": 0}
            else:
                activity = build_adapter(
                    entry["key"], entry["process_name"], self.logger
                ).activity()
            entry["activity"] = activity
            busy = busy or activity.get("state") == "busy"
            unknown = unknown or activity.get("state") == "unknown"
        return {
            "protected": bool(media),
            "process_name": process_name,
            "action": action,
            "blocked": bool(media) and (busy or unknown),
            "busy": busy,
            "unknown": unknown,
            "media_servers": media,
        }

    def begin_planned(
        self,
        process_name: str,
        action: str,
        override: str | None = None,
        *,
        validate_preflight=None,
    ) -> dict:
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if infinidysk_namespace_migration_active():
                return {
                    "status": "deferred",
                    "token": None,
                    "preflight": {
                        "protected": False,
                        "process_name": process_name,
                        "action": action,
                        "blocked": True,
                        "busy": False,
                        "unknown": False,
                        "media_servers": [],
                        "migration_blocked": True,
                        "blocker": ACTIVE_NAMESPACE_MIGRATION_BLOCKER,
                    },
                }
            return self._begin_planned_admitted(
                process_name, action, override, validate_preflight=validate_preflight
            )

    def _begin_planned_admitted(
        self,
        process_name: str,
        action: str,
        override: str | None = None,
        *,
        validate_preflight=None,
    ) -> dict:
        override = str(override or "safe").strip().lower()
        if override not in {"safe", "keep_running", "stop_now"}:
            override = "safe"
        if action == "native_postgres" and override != "safe":
            if override != "stop_now" or validate_preflight is None:
                raise ValueError("Review library protection before PostgreSQL cutover.")
        preflight = self.preflight(process_name, action)
        if validate_preflight is not None:
            # Check the exact observation used for the stops under the same
            # admission lock, before creating an incident or touching a server.
            validate_preflight(preflight)
        if not preflight["protected"]:
            return {"status": "not_applicable", "token": None, "preflight": preflight}
        if preflight["blocked"] and override == "safe":
            return {"status": "deferred", "token": None, "preflight": preflight}

        token = uuid.uuid4().hex
        incident = {
            "id": token,
            "kind": "planned",
            "target_process": process_name,
            "action": action,
            "status": "active",
            "started_at": time.time(),
            "hold_until_recovery": action == "stop",
            # Planned targets are often still healthy while DUMB prepares or
            # executes the action. The recovery monitor must not mistake that
            # pre-stop health for a completed operation.
            "awaiting_operation_completion": True,
            "media_servers": [],
        }
        with self.lock:
            self.incidents[token] = incident
            self._save()
        for entry in preflight["media_servers"]:
            state = {
                "key": entry["key"],
                "process_name": entry["process_name"],
                "was_running": entry["running"],
                "stopped_by_dumb": False,
                "guard_snapshot": None,
                "guard_error": None,
            }
            if entry["running"]:
                adapter = build_adapter(
                    entry["key"], entry["process_name"], self.logger
                )
                try:
                    state["guard_snapshot"] = adapter.enter_scan_guard()
                except Exception as error:
                    state["guard_snapshot"] = getattr(error, "snapshot", None)
                    state["guard_error"] = str(error)
                    retry_after = getattr(error, "retry_after_seconds", None)
                    if (
                        isinstance(retry_after, (int, float))
                        and not isinstance(retry_after, bool)
                        and retry_after > 0
                    ):
                        state["guard_retry_after_at"] = time.time() + retry_after
                    self.logger.warning(
                        "Could not fully guard %s scans: %s",
                        entry["process_name"],
                        error,
                    )
            incident["media_servers"].append(state)
            with self.lock:
                self._save()
            if entry["running"] and override != "keep_running":
                stop_error = _request_process_stop(
                    self.process_handler, entry["process_name"]
                )
                if stop_error:
                    state["stop_error"] = stop_error
                    preflight_entry = next(
                        (
                            candidate
                            for candidate in preflight["media_servers"]
                            if candidate.get("process_name") == entry["process_name"]
                        ),
                        None,
                    )
                    if preflight_entry is not None:
                        preflight_entry["stop_error"] = stop_error
                    preflight["blocked"] = True
                    preflight["stop_failed"] = entry["process_name"]
                    preflight["stop_error"] = stop_error
                    self.logger.warning(
                        "Planned %s was deferred because %s could not be stopped: %s",
                        action,
                        entry["process_name"],
                        stop_error,
                    )
                    self.complete_planned(token, success=False)
                    return {"status": "deferred", "token": None, "preflight": preflight}
                state["stopped_by_dumb"] = True
                state.pop("stop_error", None)
                with self.lock:
                    self._save()
        notify_event(
            "media.protection.activated",
            "warning",
            f"Media protection active for {process_name}",
            f"DUMB protected {len(incident['media_servers'])} downstream media server(s) before {action}.",
            service_name=process_name,
        )
        return {"status": "protected", "token": token, "preflight": preflight}

    def begin_unplanned(self, process_name: str, reason: str):
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if infinidysk_namespace_migration_active():
                return None
            return self._begin_unplanned_admitted(process_name, reason)

    def _begin_unplanned_admitted(self, process_name: str, reason: str):
        target = _normalize_name(process_name)
        with self.lock:
            for token, incident in self.incidents.items():
                if _normalize_name(
                    incident.get("target_process")
                ) == target and incident.get("status") in {
                    "active",
                    "waiting_for_recovery",
                }:
                    return token
        preflight = self.preflight(process_name, "unexpected_outage")
        if not preflight["protected"]:
            return None
        token = uuid.uuid4().hex
        incident = {
            "id": token,
            "kind": "unexpected",
            "target_process": process_name,
            "action": "unexpected_outage",
            "status": "active",
            "reason": reason,
            "started_at": time.time(),
            "hold_until_recovery": True,
            "media_servers": [],
        }
        with self.lock:
            self.incidents[token] = incident
            self._save()
        for entry in preflight["media_servers"]:
            state = {
                "key": entry["key"],
                "process_name": entry["process_name"],
                "was_running": entry["running"],
                "stopped_by_dumb": False,
                "guard_snapshot": None,
                "guard_error": None,
            }
            if entry["running"]:
                adapter = build_adapter(
                    entry["key"], entry["process_name"], self.logger
                )
                try:
                    state["guard_snapshot"] = adapter.enter_scan_guard()
                except Exception as error:
                    state["guard_snapshot"] = getattr(error, "snapshot", None)
                    state["guard_error"] = str(error)
                    retry_after = getattr(error, "retry_after_seconds", None)
                    if (
                        isinstance(retry_after, (int, float))
                        and not isinstance(retry_after, bool)
                        and retry_after > 0
                    ):
                        state["guard_retry_after_at"] = time.time() + retry_after
                activity = entry.get("activity") or {}
                should_stop = (
                    entry["policy"].get("stop_when_idle_on_outage", True)
                    and activity.get("state") == "idle"
                )
            incident["media_servers"].append(state)
            with self.lock:
                self._save()
            if should_stop:
                stop_error = _request_process_stop(
                    self.process_handler, entry["process_name"]
                )
                if stop_error:
                    state["stop_error"] = stop_error
                    self.logger.warning(
                        "Could not stop idle media server %s during storage outage protection: %s",
                        entry["process_name"],
                        stop_error,
                    )
                else:
                    state["stopped_by_dumb"] = True
                    state.pop("stop_error", None)
                with self.lock:
                    self._save()
        notify_event(
            "media.protection.outage",
            "critical",
            f"Storage outage protection active for {process_name}",
            "DUMB inhibited downstream library scans and preserved active playback where possible.",
            service_name=process_name,
            metadata={"reason": reason},
        )
        return token

    def handle_unexpected_exit(self, process_name: str, reason: str):
        if self.process_handler.startup_phase not in {"ready", "degraded"}:
            return
        if not self.affected_media_servers(process_name):
            return
        threading.Thread(
            target=self.begin_unplanned,
            args=(process_name, reason),
            daemon=True,
            name=f"media-protection-{_normalize_name(process_name)}",
        ).start()

    def complete_planned(self, token: str | None, success: bool = True):
        if not token:
            return
        with self.lock:
            incident = self.incidents.get(token)
            if not incident:
                return
            incident["operation_success"] = bool(success)
            incident["operation_completed_at"] = time.time()
            incident["awaiting_operation_completion"] = False
            incident["status"] = "waiting_for_recovery"
            self._save()

    def _ready_for_recovery(self, incident: dict) -> bool:
        if incident.get("awaiting_operation_completion"):
            return False
        if any(
            time.time() < float(state.get("guard_retry_after_at") or 0)
            for state in incident.get("media_servers", [])
        ):
            return False
        return self._dependency_ready(incident)

    def _dependency_ready(self, incident: dict) -> bool:
        process_name = incident.get("target_process")
        if not self._is_running(process_name):
            return False
        try:
            pid, _ = self.process_handler._find_process_entry(process_name)
            health = self.process_handler.get_process_health(process_name, pid)
            if health.get("status") in {"unhealthy", "starting"}:
                return False
        except Exception:
            return False
        key, config = _process_config(process_name)
        if key == "infinidysk":
            from utils.infinidysk_v2_topology import is_v2, delivery_mount_ready

            if is_v2(config) and not delivery_mount_ready(
                config, (CONFIG_MANAGER.get("rclone") or {}).get("instances", {})
            ):
                return False
        for mount_path in self._mounts_for_target(key, config or {}):
            if not os.path.ismount(mount_path):
                return False
            try:
                with os.scandir(mount_path) as entries:
                    next(entries, None)
            except OSError:
                return False
        return True

    def _recover(self, token: str):
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if infinidysk_namespace_migration_active():
                return False
            self._recover_admitted(token)
            return True

    def _recover_admitted(self, token: str):
        with self.lock:
            incident = self.incidents.get(token)
            if not incident:
                return
            first_failure = not incident.get("recovery_failure_notified")
            incident["status"] = "recovering"
            self._save()
        errors = []
        retry_delay = 60
        for state in incident.get("media_servers", []):
            process_name = state.get("process_name")
            if (
                state.get("stopped_by_dumb")
                and state.get("was_running")
                and not self._is_running(process_name)
            ):
                success, error = self.process_handler.start_process(process_name)
                if not success:
                    errors.append(f"{process_name} start: {error}")
                    continue
            snapshot = state.get("guard_snapshot")
            if snapshot:
                try:
                    build_adapter(
                        state["key"], process_name, self.logger
                    ).restore_scan_guard(snapshot)
                except Exception as error:
                    errors.append(f"{process_name} scan settings: {error}")
                    retry_after = getattr(error, "retry_after_seconds", None)
                    if (
                        isinstance(retry_after, (int, float))
                        and not isinstance(retry_after, bool)
                        and retry_after > retry_delay
                    ):
                        retry_delay = retry_after
        with self.lock:
            incident["status"] = "recovery_failed" if errors else "recovered"
            incident["recovered_at"] = time.time()
            incident["errors"] = errors
            if errors:
                incident["recovery_failure_notified"] = True
                incident["next_recovery_attempt_at"] = time.time() + retry_delay
            else:
                incident.pop("next_recovery_attempt_at", None)
            self._save()
        if not errors or first_failure:
            severity = "critical" if errors else "success"
            notify_event(
                (
                    "media.protection.recovery_failed"
                    if errors
                    else "media.protection.recovered"
                ),
                severity,
                f"Media protection recovery {'needs attention' if errors else 'completed'}",
                (
                    "; ".join(errors)
                    if errors
                    else "Scan settings and DUMB-stopped media servers were restored."
                ),
                service_name=incident.get("target_process"),
            )

    def _stop_idle_media_if_admitted(self, token: str, state: dict) -> bool:
        """Stop one idle guarded server without racing namespace ownership."""

        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if infinidysk_namespace_migration_active():
                return False
            process_name = state.get("process_name")
            with self.lock:
                current = self.incidents.get(token)
                current_state = next(
                    (
                        item
                        for item in (current or {}).get("media_servers", [])
                        if item.get("process_name") == process_name
                    ),
                    None,
                )
                if not current_state or current_state.get("stopped_by_dumb"):
                    return False
                _, target_config = _process_config(current.get("target_process"))
                if not target_config or not target_config.get("enabled"):
                    return False
            if not self._is_running(process_name):
                return False
            policy = protection_policy(process_name)
            if not policy.get("enabled") or not policy.get(
                "stop_when_idle_on_outage", True
            ):
                return False
            activity = build_adapter(
                state.get("key"), process_name, self.logger
            ).activity()
            if activity.get("state") != "idle":
                return False
            stop_error = _request_process_stop(self.process_handler, process_name)
            if stop_error:
                with self.lock:
                    current = self.incidents.get(token)
                    for current_state in (current or {}).get("media_servers", []):
                        if current_state.get("process_name") == process_name:
                            current_state["stop_error"] = stop_error
                    self._save()
                self.logger.warning(
                    "Could not stop idle media server %s during storage outage protection: %s",
                    process_name,
                    stop_error,
                )
                return False
            with self.lock:
                current = self.incidents.get(token)
                if not current:
                    return False
                for current_state in current.get("media_servers", []):
                    if current_state.get("process_name") == process_name:
                        current_state["stopped_by_dumb"] = True
                        current_state.pop("stop_error", None)
                self._save()
            return True

    def _monitor(self):
        stable_since: dict[str, float] = {}
        while not self._stop_event.is_set():
            root = _global_config()
            interval = max(1.0, float(root.get("monitor_interval_seconds", 5) or 5))
            stabilization = max(
                0.0, float(root.get("recovery_stabilization_seconds", 30) or 30)
            )
            recovery_timeout = max(
                30.0, float(root.get("recovery_timeout_seconds", 180) or 180)
            )
            with self.lock:
                active = [
                    (token, copy.deepcopy(incident))
                    for token, incident in self.incidents.items()
                    if incident.get("status")
                    in {"active", "waiting_for_recovery", "recovery_failed"}
                ]
            for token, incident in active:
                if self._retire_unused_incident(token):
                    stable_since.pop(token, None)
                    continue
                if incident.get("status") == "recovery_failed" and time.time() < float(
                    incident.get("next_recovery_attempt_at") or 0
                ):
                    continue
                if incident.get("awaiting_operation_completion"):
                    stable_since.pop(token, None)
                    continue
                recovery_started_at = float(
                    incident.get("operation_completed_at")
                    or incident.get("started_at")
                    or time.time()
                )
                timed_out = (
                    incident.get("action") != "stop"
                    and time.time() - recovery_started_at >= recovery_timeout
                    and not incident.get("recovery_timeout_notified")
                )
                if timed_out:
                    with self.lock:
                        current = self.incidents.get(token)
                        if current and not current.get("recovery_timeout_notified"):
                            current["recovery_timeout_notified"] = time.time()
                            self._save()
                    notify_event(
                        "media.protection.recovery_failed",
                        "critical",
                        "Media protection recovery is delayed",
                        "The storage dependency has not remained healthy long enough to restore its media servers.",
                        service_name=incident.get("target_process"),
                    )
                # During an unexpected outage, stop a guarded server once its
                # users have naturally finished, if that policy remains enabled.
                if incident.get("kind") == "unexpected":
                    for state in incident.get("media_servers", []):
                        self._stop_idle_media_if_admitted(token, state)

                if self._ready_for_recovery(incident):
                    stable_since[token] = stable_since.get(token) or time.monotonic()
                    if time.monotonic() - stable_since[token] >= stabilization:
                        self._recover(token)
                        stable_since.pop(token, None)
                else:
                    stable_since.pop(token, None)
            self._stop_event.wait(interval)

    def _retire_unused_incident(self, token: str) -> bool:
        """Retain recovery evidence unless an inactive target had no side effects."""
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if infinidysk_namespace_migration_active():
                return False
            with self.lock:
                incident = self.incidents.get(token)
                if (
                    not incident
                    or incident.get("status") != "waiting_for_recovery"
                    or incident.get("awaiting_operation_completion")
                    or incident.get("operation_interrupted_at")
                ):
                    return False
                _, config = _process_config(incident.get("target_process"))
                if config and config.get("enabled"):
                    return False
                if any(
                    entry.get("stopped_by_dumb")
                    or entry.get("guard_snapshot")
                    or entry.get("guard_error")
                    for entry in incident.get("media_servers", [])
                ):
                    return False
                incident["status"] = "recovered"
                incident["recovered_at"] = time.time()
                incident["resolution"] = "inactive_target_without_side_effects"
                self._save()
                return True

    def status(self, process_name: str | None = None) -> dict:
        root = _global_config()
        with self.lock:
            incidents = list(copy.deepcopy(self.incidents).values())
        if process_name:
            target = _normalize_name(process_name)
            incidents = [
                incident
                for incident in incidents
                if _normalize_name(incident.get("target_process")) == target
                or any(
                    _normalize_name(entry.get("process_name")) == target
                    for entry in incident.get("media_servers", [])
                )
            ]
        for incident in incidents:
            for entry in incident.get("media_servers", []):
                entry.pop("guard_snapshot", None)
        return {
            "enabled": bool(root.get("enabled", True)),
            "recovery_stabilization_seconds": int(
                root.get("recovery_stabilization_seconds", 30)
            ),
            "recovery_timeout_seconds": int(root.get("recovery_timeout_seconds", 180)),
            "monitor_interval_seconds": int(root.get("monitor_interval_seconds", 5)),
            "active": [
                incident
                for incident in incidents
                if incident.get("status") not in {"recovered"}
            ],
            "recent": sorted(
                incidents, key=lambda item: item.get("started_at", 0), reverse=True
            )[:20],
        }


def plex_library_settings(logger) -> dict:
    config = CONFIG_MANAGER.get("plex", {}) or {}
    process_name = config.get("process_name", "Plex Media Server")
    adapter = build_adapter("plex", process_name, logger)
    return adapter.library_settings()


def update_plex_library_settings(updates: dict, logger) -> dict:
    config = CONFIG_MANAGER.get("plex", {}) or {}
    process_name = config.get("process_name", "Plex Media Server")
    adapter = build_adapter("plex", process_name, logger)
    return adapter.update_library_settings(updates)
