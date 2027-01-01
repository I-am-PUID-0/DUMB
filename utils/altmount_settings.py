from __future__ import annotations

import os
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from utils.altmount_yaml import load_altmount_yaml, repair_provider_times
from utils.config_loader import CONFIG_MANAGER
from utils.integration_result import (
    ActionResult,
    BoundedIntegrationRetry,
    arr_action_result,
    arr_target_allowed,
    emit_action,
    capture_integration_results,
    reset_retry_after_success,
    request_failure,
)
from utils.core_services import has_core_service
from utils.decypharr_settings import (
    _arr_host,
    _parse_arr_api_key,
    _wait_for_arr,
    _with_retries,
    ensure_decypharr_sabnzbd_client,
)
from utils.download import Downloader
from utils.global_logger import logger
from utils.private_files import atomic_write_private_text
from utils.integration_ownership import fingerprint, read_ownership, write_ownership
from utils.url_security import safe_request, safe_urlopen
from utils.versions import Versions
from utils.standalone_runtime import (
    NativeReleaseUnavailable,
    StandaloneRuntimeError,
    _identity,
    install_native_release,
    read_native_marker,
    write_native_marker,
)

ALTMOUNT_MOUNT_TYPES = {"dfs", "rclone", "external_rclone", "none"}

_ALT_RETRY = BoundedIntegrationRetry()
downloader = Downloader()
versions = Versions()


_CATEGORY_DEFAULTS = {
    "radarr": "movies",
    "sonarr": "tv",
    "lidarr": "music",
    "whisparr": "adult",
}


def _shutdown_requested() -> bool:
    try:
        from utils.dependencies import get_process_handler

        handler = get_process_handler()
    except Exception:
        return False
    return bool(getattr(handler, "shutting_down", False))


def _wait_for_altmount(port: int, timeout_s: int = 20, interval_s: float = 1.0) -> bool:
    deadline = time.time() + max(1, timeout_s)
    url = f"http://127.0.0.1:{int(port)}/live"
    while time.time() < deadline:
        if _shutdown_requested():
            return False
        try:
            req = safe_request(url, method="GET")
            with safe_urlopen(req, timeout=5) as resp:
                resp.read(1)
            return True
        except Exception:
            time.sleep(interval_s)
    return False


def _collect_arr_entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for svc_name in ("sonarr", "radarr", "lidarr", "sportarr", "whisparr"):
        svc_cfg = CONFIG_MANAGER.get(svc_name) or {}
        instances = (svc_cfg.get("instances") or {}) or {}
        for inst_key, inst in instances.items():
            if not isinstance(inst, dict) or not inst.get("enabled"):
                continue
            if not has_core_service(inst, "altmount"):
                continue

            port = inst.get("port") or inst.get("host_port")
            try:
                port = str(int(port)) if port is not None else None
            except Exception:
                port = None
            if not port:
                continue

            cfg_path = (inst.get("config_file") or "").strip()
            token = _parse_arr_api_key(cfg_path)
            inst_name = (
                inst.get("instance_name") or inst.get("name") or inst_key or ""
            ).strip()
            label = f"{svc_name}:{inst_name}" if inst_name else svc_name
            entries.append(
                {
                    "service": svc_name,
                    "name": label,
                    "host": _arr_host(port, cfg_path),
                    "token": token,
                }
            )
    return entries


def expected_arr_category(config, service, instance_key):
    """Exact AltMount category used by its per-instance Arr integration."""
    instance = ((config.get(service) or {}).get("instances") or {}).get(
        instance_key
    ) or {}
    label = (
        instance.get("instance_name") or instance.get("name") or instance_key or ""
    ).strip()
    return f"{service}:{label}" if label else service


def _load_yaml(path: str) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        loaded = load_altmount_yaml(handle) or {}
    return loaded if isinstance(loaded, dict) else {}


def _ensure_category(
    categories: list[Any], name: str, order: int, category_type: str | None = None
) -> bool:
    for item in categories:
        if (
            isinstance(item, dict)
            and str(item.get("name") or "").lower() == name.lower()
        ):
            # Existing categories remain user-owned; fill only a missing type.
            if category_type and not str(item.get("type") or "").strip():
                item["type"] = category_type
                return True
            return False
    item = {"name": name, "order": order, "priority": 0, "dir": name}
    if category_type:
        item["type"] = category_type
    categories.append(item)
    return True


def _sync_arr_instances(instances, service, entries, owned=None):
    owned = owned if owned is not None else {}
    desired = {entry["name"]: entry for entry in entries if entry["service"] == service}
    retained = []
    changed = False
    seen = set()
    for item in instances:
        if not isinstance(item, dict):
            retained.append(item)
            continue
        name = str(item.get("name") or "")
        target = desired.get(name)
        record = owned.get(name)
        snapshot = {key: item.get(key) for key in ("name", "url", "api_key")}
        managed = bool(record and record.get("fingerprint") == fingerprint(snapshot))
        if not target:
            if managed:
                owned.pop(name, None)
                changed = True
            else:
                retained.append(item)
            continue
        seen.add(name)
        if not target.get("token"):
            retained.append(item)
            emit_action(
                arr_action_result(
                    "altmount",
                    "arr_registration",
                    target["host"],
                    CONFIG_MANAGER,
                    execution="waiting_dependency",
                    detail="Waiting for the Arr API key before refreshing its registration.",
                    retryable=True,
                )
            )
            continue
        if not managed:
            retained.append(item)
            emit_action(
                arr_action_result(
                    "altmount",
                    "arr_registration",
                    target["host"],
                    CONFIG_MANAGER,
                    execution="waiting_input",
                    detail="An existing Arr registration is unowned or was edited outside DUMB; it was preserved.",
                )
            )
            continue
        updated = dict(item)
        updated.update(name=name, url=target["host"], api_key=target["token"])
        # Respect deliberate disables. Only brand-new registrations default on.
        retained.append(updated)
        changed |= updated != item
        owned[name] = {
            "fingerprint": fingerprint(
                {key: updated.get(key) for key in ("name", "url", "api_key")}
            )
        }
    for name, target in desired.items():
        if name in seen:
            continue
        if not target.get("token"):
            emit_action(
                arr_action_result(
                    "altmount",
                    "arr_registration",
                    target["host"],
                    CONFIG_MANAGER,
                    execution="waiting_dependency",
                    detail="Waiting for the Arr API key before creating its registration.",
                    retryable=True,
                )
            )
            continue
        # A custom-named connection to the same endpoint is also user-owned.
        if any(
            isinstance(item, dict) and item.get("url") == target["host"]
            for item in retained
        ):
            emit_action(
                arr_action_result(
                    "altmount",
                    "arr_registration",
                    target["host"],
                    CONFIG_MANAGER,
                    execution="waiting_input",
                    detail="A user-managed registration already targets this Arr; it was preserved.",
                )
            )
            continue
        item = {
            "name": name,
            "url": target["host"],
            "api_key": target["token"],
            "enabled": True,
        }
        retained.append(item)
        owned[name] = {
            "fingerprint": fingerprint(
                {key: item.get(key) for key in ("name", "url", "api_key")}
            )
        }
        changed = True
    instances[:] = retained
    return changed


def _normalize_mount_type(config: dict[str, Any]) -> str:
    mount_type = str(config.get("mount_type") or "").strip().lower()
    return mount_type if mount_type in ALTMOUNT_MOUNT_TYPES else "rclone"


def _altmount_mount_filesystem(path: str) -> str | None:
    normalized_path = os.path.normpath(os.path.abspath(path))
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8") as handle:
            for line in handle:
                left, separator, right = line.partition(" - ")
                if not separator:
                    continue
                fields = left.split()
                if len(fields) < 5:
                    continue
                mount_path = (
                    fields[4]
                    .replace("\\040", " ")
                    .replace("\\011", "\t")
                    .replace("\\012", "\n")
                    .replace("\\134", "\\")
                )
                if os.path.normpath(mount_path) == normalized_path:
                    filesystem_fields = right.split()
                    return filesystem_fields[0].lower() if filesystem_fields else None
    except OSError as exc:
        logger.debug("Could not inspect mountinfo for %s: %s", path, exc)
    return None


def prepare_altmount_mount_path(
    mount_path: str,
    mount_type: str,
    *,
    cleanup_internal_mount: bool = False,
) -> tuple[bool, str | None]:
    normalized_mount_type = str(mount_type or "").strip().lower()
    internal_mount = normalized_mount_type in {"dfs", "rclone"}
    mounted_filesystem = _altmount_mount_filesystem(mount_path)
    fuse_mount = mounted_filesystem == "fuse" or str(mounted_filesystem).startswith(
        "fuse."
    )

    if cleanup_internal_mount and internal_mount and fuse_mount:
        logger.info(
            "Unmounting existing AltMount %s mount at %s before setup.",
            normalized_mount_type,
            mount_path,
        )
        try:
            result = subprocess.run(
                ["umount", mount_path],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"Failed to unmount existing AltMount mount: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "unknown error").strip()
            return (
                False,
                "AltMount mount path {} is already mounted and could not be "
                "unmounted before setup: {}. Stop processes using the path and "
                "unmount it on the Docker host before retrying.".format(
                    mount_path, detail
                ),
            )

    if (
        cleanup_internal_mount
        and internal_mount
        and mounted_filesystem
        and not fuse_mount
    ):
        logger.debug(
            "Preserving non-FUSE mount at AltMount path %s (filesystem=%s).",
            mount_path,
            mounted_filesystem,
        )

    if os.path.lexists(mount_path):
        if os.path.isdir(mount_path):
            return True, None
        if os.path.islink(mount_path):
            try:
                target = os.readlink(mount_path)
            except OSError:
                target = "unknown"
            return (
                False,
                "AltMount mount path {} is a dangling symbolic link to {}. "
                "Correct or remove the host entry before retrying.".format(
                    mount_path, target
                ),
            )
        return (
            False,
            "AltMount mount path {} exists but is not a directory. Correct or "
            "remove the host entry before retrying.".format(mount_path),
        )

    try:
        os.makedirs(mount_path, exist_ok=True)
    except OSError as exc:
        return (
            False,
            "Failed to create AltMount mount path {}: {}. Check for a stale or "
            "unreachable host mount before retrying.".format(mount_path, exc),
        )
    return True, None


def _altmount_config_mount_type(config: dict[str, Any]) -> str:
    mount_type = _normalize_mount_type(config)
    return {
        "dfs": "fuse",
        "rclone": "rclone",
        "external_rclone": "rclone_external",
        "none": "none",
    }[mount_type]


def _desired_rclone_config(config: dict[str, Any]) -> dict[str, Any]:
    config_dir = config.get("config_dir") or "/altmount"
    mount_type = _normalize_mount_type(config)
    return {
        "path": os.path.join(config_dir, "rclone"),
        "mount_enabled": mount_type == "rclone",
        "rc_enabled": mount_type in {"rclone", "external_rclone"},
        "rc_port": int(config.get("rclone_rc_port") or 5573),
        "rc_user": str(config.get("rclone_rc_user") or "admin"),
        "rc_pass": str(config.get("rclone_rc_pass") or "admin"),
    }


def download_altmount_binary(
    config: dict,
    target_bin: str,
    *,
    force=False,
    resolved_release=None,
    install_state=None,
    cache=None,
    compatibility=None,
) -> tuple[bool, str | None]:
    requested = versions.normalize_release_version(
        resolved_release or config.get("pinned_version")
    )
    owner, repository = config.get("repo_owner", "javi11"), config.get(
        "repo_name", "altmount"
    )
    architecture = downloader.get_architecture()
    captured = (
        versions.normalize_release_version(config.get("pinned_version")),
        config.get("release_version_enabled"),
        config.get("release_version"),
        owner,
        repository,
        os.path.realpath(config.get("config_dir") or os.path.dirname(target_bin)),
    )
    source_selector = json.dumps(
        {"version": requested, "repo_owner": owner, "repo_name": repository},
        sort_keys=True,
        separators=(",", ":"),
    )

    def guard():
        current = (
            versions.normalize_release_version(config.get("pinned_version")),
            config.get("release_version_enabled"),
            config.get("release_version"),
            config.get("repo_owner", "javi11"),
            config.get("repo_name", "altmount"),
            os.path.realpath(config.get("config_dir") or os.path.dirname(target_bin)),
        )
        if current != captured:
            raise StandaloneRuntimeError(
                "AltMount source or runtime path changed during preparation."
            )

    def package_url(tag):
        return f"https://github.com/{owner}/{repository}/releases/download/{tag}/altmount-cli_{tag}_{architecture.replace('-', '_')}.tar.gz"

    def resolve():
        tag = requested
        if tag == "latest":
            tag, error = downloader.get_latest_release(owner, repository, nightly=False)
            if not tag:
                raise NativeReleaseUnavailable(
                    error or "Failed to resolve latest AltMount release."
                )
        release, error = downloader.fetch_github_release_info(owner, repository, tag)
        if error or not release:
            raise NativeReleaseUnavailable(
                error or "Failed to fetch AltMount release information."
            )
        tag = release.get("tag_name") or tag
        token = architecture.replace("-", "_")
        assets = [
            asset
            for asset in release.get("assets", [])
            if str(asset.get("name") or "").lower().startswith("altmount-cli_")
            and token in str(asset.get("name") or "").lower()
            and str(asset.get("name") or "").lower().endswith((".tar.gz", ".zip"))
        ]
        if len(assets) != 1:
            raise StandaloneRuntimeError(
                f"No unambiguous AltMount archive asset found for {architecture}."
            )
        url = assets[0].get("browser_download_url")
        logger.info("Downloading AltMount %s from %s", tag, url)
        return _identity(
            "altmount",
            tag,
            architecture,
            url,
            owner=owner,
            repository=repository,
            release=release,
        )

    def legacy(binary):
        return read_native_marker(
            target_bin,
            service="altmount",
            selector=requested,
            architecture=architecture,
            owner=owner,
            repository=repository,
            package_url=package_url,
        )

    try:
        record = install_native_release(
            "altmount",
            target_bin,
            process_name=config.get("process_name") or "AltMount",
            selector=source_selector,
            resolve=resolve,
            filename="altmount",
            allowed_names=lambda name: name.lower() in {"altmount", "altmount-cli"}
            or name.lower().startswith("altmount-cli-"),
            arguments=("--help",),
            probe_tokens=("AltMount", "serve"),
            legacy_identity=legacy,
            configuration_guard=guard,
            force=force,
            install_state=install_state,
            cache=cache,
            compatibility=compatibility,
            downloader=downloader,
        )
        if record.get("identity"):
            write_native_marker(
                versions.version_marker_path(os.path.dirname(target_bin)),
                record["identity"]["version"],
            )
        return True, None
    except (RuntimeError, OSError, ValueError) as error:
        return False, str(error)


def write_altmount_default_config(config: dict) -> None:
    config_file = config.get("config_file") or os.path.join(
        config.get("config_dir", "/altmount"), "config.yaml"
    )
    if os.path.isfile(config_file):
        return

    config_dir = config.get("config_dir") or "/altmount"
    metadata_dir = config.get("metadata_dir") or os.path.join(config_dir, "metadata")
    mount_path = config.get("mount_path") or "/mnt/debrid/altmount"
    log_file = config.get("log_file") or os.path.join(
        config_dir, "logs", "altmount.log"
    )
    port = int(config.get("port") or 8088)
    log_level = str(config.get("log_level") or "info").lower()
    mount_type = _altmount_config_mount_type(config)
    rclone_cfg = _desired_rclone_config(config)
    os.makedirs(os.path.dirname(config_file), exist_ok=True)
    rendered = f"""# Generated by DUMB. Edit this file or use the AltMount UI for provider and workflow settings.
webdav:
  port: {port}
  user: usenet
  password: usenet
  host: ''
api:
  prefix: /api
  key_override: {str((config.get('env') or {}).get('ALTMOUNT_API_KEY') or '')}
auth:
  login_required: true
database:
  path: {os.path.join(config_dir, 'altmount.db')}
metadata:
  root_path: {metadata_dir}
  delete_source_nzb_on_removal: false
  delete_completed_nzb: false
mount_path: {mount_path}
mount_type: {mount_type}
rclone:
  path: {rclone_cfg['path']}
  mount_enabled: {str(rclone_cfg['mount_enabled']).lower()}
  rc_enabled: {str(rclone_cfg['rc_enabled']).lower()}
  rc_port: {rclone_cfg['rc_port']}
  rc_user: {rclone_cfg['rc_user']}
  rc_pass: {rclone_cfg['rc_pass']}
sabnzbd:
  enabled: true
  complete_dir: /
  categories:
    - name: Default
      order: 0
      priority: 0
      dir: complete
    - name: movies
      order: 1
      priority: 0
      dir: movies
    - name: tv
      order: 2
      priority: 0
      dir: tv
    - name: music
      order: 3
      priority: 0
      dir: music
    - name: adult
      order: 4
      priority: 0
      dir: adult
arrs:
  enabled: true
  radarr_instances: []
  sonarr_instances: []
  lidarr_instances: []
  whisparr_instances: []
  queue_cleanup_enabled: true
  queue_cleanup_interval_seconds: 300
log:
  file: {log_file}
  level: {log_level}
  max_size: 100
  max_age: 30
  max_backups: 10
  compress: true
log_level: {log_level}
providers: []
"""
    atomic_write_private_text(config_file, rendered)


def sync_altmount_managed_config(config: dict) -> None:
    config_file = config.get("config_file") or os.path.join(
        config.get("config_dir", "/altmount"), "config.yaml"
    )
    if not os.path.isfile(config_file):
        return

    try:
        data = _load_yaml(config_file)
    except Exception as exc:
        logger.warning("Could not read AltMount config for managed sync: %s", exc)
        return

    changed = repair_provider_times(data)
    mount_path = config.get("mount_path") or "/mnt/debrid/altmount"
    if data.get("mount_path") != mount_path:
        data["mount_path"] = mount_path
        changed = True

    mount_type = _altmount_config_mount_type(config)
    if data.get("mount_type") != mount_type:
        data["mount_type"] = mount_type
        changed = True

    rclone_cfg = data.setdefault("rclone", {})
    if not isinstance(rclone_cfg, dict):
        rclone_cfg = {}
        data["rclone"] = rclone_cfg
    for key, value in _desired_rclone_config(config).items():
        if rclone_cfg.get(key) != value:
            rclone_cfg[key] = value
            changed = True

    api_key = str((config.get("env") or {}).get("ALTMOUNT_API_KEY") or "").strip()
    api_cfg = data.setdefault("api", {})
    if not isinstance(api_cfg, dict):
        api_cfg = {}
        data["api"] = api_cfg
    if api_cfg.get("prefix") != "/api":
        api_cfg["prefix"] = "/api"
        changed = True
    if api_key and api_cfg.get("key_override") != api_key:
        api_cfg["key_override"] = api_key
        changed = True

    sab_cfg = data.setdefault("sabnzbd", {})
    if not isinstance(sab_cfg, dict):
        sab_cfg = {}
        data["sabnzbd"] = sab_cfg
    if sab_cfg.get("enabled") is not True:
        sab_cfg["enabled"] = True
        changed = True
    sab_cfg.setdefault("complete_dir", "/")
    categories = sab_cfg.setdefault("categories", [])
    if not isinstance(categories, list):
        categories = []
        sab_cfg["categories"] = categories
        changed = True
    existing = {
        str(item.get("name") or "").lower()
        for item in categories
        if isinstance(item, dict)
    }
    for order, name in enumerate(("Default", "movies", "tv", "music", "adult")):
        if name.lower() not in existing:
            categories.append(
                {
                    "name": name,
                    "order": order,
                    "priority": 0,
                    "dir": "complete" if name == "Default" else name,
                }
            )
            changed = True

    arrs_cfg = data.setdefault("arrs", {})
    if not isinstance(arrs_cfg, dict):
        arrs_cfg = {}
        data["arrs"] = arrs_cfg
    if arrs_cfg.get("enabled") is not True:
        arrs_cfg["enabled"] = True
        changed = True
    for field in (
        "radarr_instances",
        "sonarr_instances",
        "lidarr_instances",
        "whisparr_instances",
    ):
        if not isinstance(arrs_cfg.get(field), list):
            arrs_cfg[field] = []
            changed = True
    arrs_cfg.setdefault("queue_cleanup_enabled", True)
    arrs_cfg.setdefault("queue_cleanup_interval_seconds", 300)

    if changed:
        atomic_write_private_text(
            config_file,
            yaml.safe_dump(data, sort_keys=False),
        )


def _sync_altmount_config(
    config: dict[str, Any], arr_entries: list[dict[str, Any]]
) -> None:
    config_file = config.get("config_file") or os.path.join(
        config.get("config_dir", "/altmount"), "config.yaml"
    )
    api_key = str((config.get("env") or {}).get("ALTMOUNT_API_KEY") or "").strip()
    if not api_key:
        logger.warning("AltMount API key missing; skipping AltMount config sync.")
        return

    data = _load_yaml(config_file)
    ledger_file = config_file + ".dumb-arr-links.json"
    ownership = read_ownership(ledger_file)
    changed = False

    api_cfg = data.setdefault("api", {})
    if not isinstance(api_cfg, dict):
        api_cfg = {}
        data["api"] = api_cfg
    if api_cfg.get("prefix") != "/api":
        api_cfg["prefix"] = "/api"
        changed = True
    if api_cfg.get("key_override") != api_key:
        api_cfg["key_override"] = api_key
        changed = True

    sab_cfg = data.setdefault("sabnzbd", {})
    if not isinstance(sab_cfg, dict):
        sab_cfg = {}
        data["sabnzbd"] = sab_cfg
    if sab_cfg.get("enabled") is not True:
        sab_cfg["enabled"] = True
        changed = True
    sab_cfg.setdefault("complete_dir", "/")
    categories = sab_cfg.setdefault("categories", [])
    if not isinstance(categories, list):
        categories = []
        sab_cfg["categories"] = categories
        changed = True
    changed |= _ensure_category(categories, "Default", 0)
    for idx, (service, name) in enumerate(_CATEGORY_DEFAULTS.items(), start=1):
        changed |= _ensure_category(categories, name, idx, service)

    category_orders = []
    for item in categories:
        if isinstance(item, dict):
            try:
                category_orders.append(int(item.get("order") or 0))
            except (TypeError, ValueError):
                continue
    next_order = max(category_orders, default=0) + 1
    for entry in arr_entries:
        service = str(entry.get("service") or "").lower()
        name = str(entry.get("name") or "").strip()
        if (service in _CATEGORY_DEFAULTS or service == "sportarr") and name:
            if _ensure_category(categories, name, next_order, service):
                changed = True
                next_order += 1

    arrs_cfg = data.setdefault("arrs", {})
    if not isinstance(arrs_cfg, dict):
        arrs_cfg = {}
        data["arrs"] = arrs_cfg
    if arrs_cfg.get("enabled") is not True:
        arrs_cfg["enabled"] = True
        changed = True
    for field in (
        "radarr_instances",
        "sonarr_instances",
        "lidarr_instances",
        "whisparr_instances",
    ):
        if not isinstance(arrs_cfg.get(field), list):
            arrs_cfg[field] = []
            changed = True
    for service in _CATEGORY_DEFAULTS:
        field = f"{service}_instances"
        if _sync_arr_instances(
            arrs_cfg[field], service, arr_entries, ownership.setdefault(service, {})
        ):
            changed = True

    if changed:
        os.makedirs(os.path.dirname(config_file), exist_ok=True)
        atomic_write_private_text(
            config_file,
            yaml.safe_dump(data, sort_keys=False),
        )
        write_ownership(ledger_file, ownership)
        logger.info("Updated AltMount Arr integration config at %s", config_file)


def _schedule_altmount_retry(delay_s: int = 15) -> bool:
    emit_action(
        ActionResult(
            action_id="altmount.readiness",
            service_key="altmount",
            action="readiness",
            execution="waiting_dependency",
            detail="Setup is waiting for application readiness; automatic retries are bounded.",
            retryable=True,
        )
    )
    return _ALT_RETRY.schedule(
        patch_altmount_arr_integration, _shutdown_requested, delay_s=delay_s
    )


def patch_altmount_arr_integration(*, result_collector=None):
    with capture_integration_results(result_collector) as outcomes:
        result = _patch_altmount_arr_integration()
    reset_retry_after_success(_ALT_RETRY, result, outcomes)
    return result


def _patch_altmount_arr_integration() -> tuple[bool, str | None]:
    if _shutdown_requested():
        return False, "Shutdown requested"

    config = CONFIG_MANAGER.get("altmount") or {}
    if not config.get("enabled"):
        return True, None

    arr_entries = _collect_arr_entries()
    _sync_altmount_config(config, arr_entries)
    if not arr_entries:
        logger.debug("No Arr instances linked to AltMount; skipping Arr automation.")
        return True, None

    api_key = str((config.get("env") or {}).get("ALTMOUNT_API_KEY") or "").strip()
    if not api_key:
        _schedule_altmount_retry()
        return False, "AltMount API key missing"

    port = int(config.get("port") or 8088)
    if not _wait_for_altmount(port, timeout_s=20, interval_s=1.0):
        logger.warning(
            "AltMount backend not reachable on 127.0.0.1:%s; scheduling Arr setup retry.",
            port,
        )
        _schedule_altmount_retry()
        return False, "AltMount backend not reachable"

    for entry in arr_entries:
        host = entry.get("host") or ""
        if not arr_target_allowed(host, CONFIG_MANAGER):
            continue
        token = entry.get("token") or ""
        service = entry.get("service") or ""
        api_version = "v1" if service == "lidarr" else "v3"
        if not token:
            emit_action(
                arr_action_result(
                    "altmount",
                    "readiness",
                    host,
                    CONFIG_MANAGER,
                    execution="waiting_dependency",
                    detail="Waiting for the Arr API key.",
                    retryable=True,
                )
            )
            _schedule_altmount_retry()
            continue
        if not _wait_for_arr(
            host,
            token,
            timeout_s=60,
            interval_s=2.0,
            api_version=api_version,
            provider="altmount",
        ):
            logger.warning(
                "Arr not up yet, skipping AltMount download client ensure for %s", host
            )
            _schedule_altmount_retry()
            continue
        if service == "sportarr":
            from utils.sportarr_settings import provision

            outcome = emit_action(
                provision(
                    CONFIG_MANAGER,
                    host,
                    token,
                    "altmount",
                    port=port,
                    category=entry["name"],
                    api_key=api_key,
                )
            )
            if outcome.retryable:
                _schedule_altmount_retry()
            continue
        _with_retries(
            ensure_decypharr_sabnzbd_client,
            arr_host=host,
            arr_api_key=token,
            decypharr_port=port,
            api_token=api_key,
            service=service,
            name="altmount",
            url_base="/sabnzbd",
            category=entry.get("name"),
            category_map=_CATEGORY_DEFAULTS,
            test_before_save=False,
            api_version=api_version,
            attempts=3,
        )
    return True, None
