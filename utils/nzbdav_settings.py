from utils.global_logger import logger
from utils.config_loader import CONFIG_MANAGER
from utils.decypharr_settings import _arr_host, _upsert_managed_download_client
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
from utils.core_services import get_core_services, has_core_service
from utils import nzbdav_db
from utils.integration_ownership import (
    ensure_media_directory,
    fingerprint,
    read_ownership,
    write_ownership,
)
from utils.url_security import safe_request, safe_urlopen
from contextlib import contextmanager
from typing import Optional, Tuple
import defusedxml.ElementTree as ET
import json, os, time, urllib.request, urllib.error, urllib.parse
import threading

_NZBDAV_PATCH_CONTEXT = threading.local()
_NZBDAV_PATCH_LOCK = threading.Lock()


@contextmanager
def defer_nzbdav_runtime_integrations():
    """Skip live Arr calls while a guarded migration has the Arrs stopped."""

    previous = bool(getattr(_NZBDAV_PATCH_CONTEXT, "defer_runtime_integrations", False))
    _NZBDAV_PATCH_CONTEXT.defer_runtime_integrations = True
    try:
        yield
    finally:
        _NZBDAV_PATCH_CONTEXT.defer_runtime_integrations = previous


def _uses_legacy_namespace(config: Optional[dict] = None) -> bool:
    """Keep existing NzbDAV paths stable until a full migration is approved."""
    config = (
        config if isinstance(config, dict) else (CONFIG_MANAGER.get("infinidysk") or {})
    )
    env = config.get("env") or {}
    values = [
        config.get("config_dir"),
        config.get("log_file"),
        config.get("symlink_backup_path"),
        env.get("CONFIG_PATH"),
        *(config.get("symlink_backup_roots") or []),
    ]
    return any(
        "/nzbdav" in str(value).lower() or "nzbdav-symlinks" in str(value).lower()
        for value in values
        if value
    )


def _infinidysk_symlink_root(config: Optional[dict] = None) -> str:
    return (
        "/mnt/debrid/nzbdav-symlinks"
        if _uses_legacy_namespace(config)
        else "/mnt/debrid/infinidysk-symlinks"
    )


def _infinidysk_mount_root(config: Optional[dict] = None) -> str:
    return (
        "/mnt/debrid/nzbdav"
        if _uses_legacy_namespace(config)
        else "/mnt/debrid/infinidysk"
    )


def _parse_arr_api_key(config_xml_path: str) -> str:
    try:
        if not (config_xml_path and os.path.exists(config_xml_path)):
            return ""
        tree = ET.parse(config_xml_path)
        root = tree.getroot()
        node = root.find(".//ApiKey")
        if node is not None and (node.text or "").strip():
            return node.text.strip()
    except Exception as e:
        logger.warning("Failed reading ApiKey from %s: %s", config_xml_path, e)
    return ""


def _slugify_category(value: str) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    safe = []
    for ch in text:
        if ch.isalnum():
            safe.append(ch)
        elif ch in ("-", "_"):
            safe.append(ch)
        else:
            safe.append("-")
    result = "".join(safe).strip("-")
    while "--" in result:
        result = result.replace("--", "-")
    return result


def _collect_arr_entries() -> Tuple[list[dict], list[dict], list[dict], list[dict]]:
    radarr_entries = []
    sonarr_entries = []
    lidarr_entries = []
    whisparr_entries = []
    for svc_name, bucket in (
        ("radarr", radarr_entries),
        ("sonarr", sonarr_entries),
        ("lidarr", lidarr_entries),
        ("whisparr", whisparr_entries),
    ):
        bucket.extend(_collect_family(svc_name))
    return radarr_entries, sonarr_entries, lidarr_entries, whisparr_entries


def _collect_family(svc_name):
    bucket = []
    svc_cfg = CONFIG_MANAGER.get(svc_name) or {}
    instances = (svc_cfg.get("instances") or {}) or {}
    for inst_key, inst in instances.items():
        if not inst.get("enabled"):
            continue
        if not has_core_service(inst, "infinidysk"):
            continue
        port = inst.get("port") or inst.get("host_port")
        try:
            port = str(int(port)) if port is not None else None
        except Exception:
            port = None
        if not port:
            logger.warning("Skipping %s instance %s: missing port", svc_name, inst_key)
            continue
        cfg_path = (inst.get("config_file") or "").strip()
        host = _arr_host(port, cfg_path)
        token = _parse_arr_api_key(cfg_path)
        if not token:
            emit_action(
                ActionResult(
                    action_id=f"infinidysk.arr.{svc_name}.{inst_key}.readiness",
                    service_key="infinidysk",
                    instance_key=f"{svc_name}.{inst_key}",
                    action="readiness",
                    execution="waiting_dependency",
                    detail="Waiting for the Arr API key.",
                    retryable=True,
                )
            )
            _schedule_nzbdav_retry()
            continue
        inst_name = (
            inst.get("instance_name") or inst.get("name") or inst_key or ""
        ).strip()
        category = _slugify_category(f"{svc_name}-{inst_name}") or _slugify_category(
            svc_name
        )
        bucket.append(
            {
                "Host": host,
                "ApiKey": token,
                "Instance": inst_name,
                "Category": category,
            }
        )
    return bucket


def get_nzbdav_arr_categories() -> list[dict]:
    """Return non-secret category metadata for DUMB-managed InfiniDysk Arr links."""
    buckets = (*_collect_arr_entries(), _collect_family("sportarr"))
    result = []
    seen = set()
    for service, entries in zip(
        ("radarr", "sonarr", "lidarr", "whisparr", "sportarr"), buckets
    ):
        for entry in entries:
            if not arr_target_allowed(entry.get("Host"), CONFIG_MANAGER):
                continue
            category = (entry.get("Category") or "").strip().lower()
            if not category or category in seen:
                continue
            seen.add(category)
            result.append(
                {
                    "service": service,
                    "instance_name": (entry.get("Instance") or "").strip(),
                    "category": category,
                }
            )
    return result


def expected_arr_category(config, service, instance_key):
    """Exact InfiniDysk slug used by its native Arr registration and client."""
    instance = ((config.get(service) or {}).get("instances") or {}).get(
        instance_key
    ) or {}
    label = (
        instance.get("instance_name") or instance.get("name") or instance_key or ""
    ).strip()
    return _slugify_category(f"{service}-{label}") or _slugify_category(service)


def expected_arr_root(config, service, instance_key):
    """Pure expected-root recipe; legacy namespace and shared roots are retained."""
    instance = ((config.get(service) or {}).get("instances") or {}).get(
        instance_key
    ) or {}
    label = (
        instance.get("instance_name") or instance.get("name") or instance_key or ""
    ).strip()
    links = get_core_services(instance)
    combined = "decypharr" in links and "infinidysk" in links
    base = (
        "/mnt/debrid/combined_symlinks"
        if combined
        else _infinidysk_symlink_root(config.get("infinidysk") or {})
    )
    return os.path.join(
        base, _slugify_category(f"{service}-{label}") or _slugify_category(service)
    )


def _instance_core_services(svc_name: str, instance_name: str) -> list[str]:
    svc_cfg = CONFIG_MANAGER.get(svc_name) or {}
    instances = (svc_cfg.get("instances") or {}) or {}
    target = (instance_name or "").strip().lower()
    if not target:
        return []
    for inst_key, inst in instances.items():
        if not isinstance(inst, dict):
            continue
        candidates = [
            inst_key,
            inst.get("instance_name"),
            inst.get("name"),
        ]
        if any((c or "").strip().lower() == target for c in candidates):
            return get_core_services(inst)
    return []


def _join(host: str, path: str) -> str:
    return f"{host.rstrip('/')}/{path.lstrip('/')}"


def _uses_postgres_database(config: Optional[dict] = None) -> bool:
    config = (
        config if isinstance(config, dict) else (CONFIG_MANAGER.get("infinidysk") or {})
    )
    return nzbdav_db.uses_postgres_database(config)


def _infinidysk_config_snapshot(config: dict) -> dict:
    """Keep recovered request credentials separate from persistent process settings."""
    return {**config, "env": (config.get("env") or {}).copy()}


def _infinidysk_api_key(config: dict) -> str:
    env = config.get("env") or {}
    api_key = str(env.get("FRONTEND_BACKEND_API_KEY") or "").strip()
    if api_key:
        return api_key
    return _infinidysk_database_api_key(config)


def _infinidysk_database_api_key(config: dict) -> str:
    try:
        return str(nzbdav_db.get_active_config_value("api.key", config) or "").strip()
    except Exception:
        # Recovery is optional; never expose database connection errors or secrets.
        return ""


def _infinidysk_config_api_request(
    config: dict, endpoint: str, fields: list[tuple[str, str]]
) -> tuple[Optional[dict], Optional[str]]:
    # Callers supply an invocation-local snapshot so a validated recovery key can
    # also be used for subsequent settings and Arr calls without changing DUMB env.
    api_key = _infinidysk_api_key(config)
    if not api_key:
        return None, "InfiniDysk frontend/backend API key is unavailable."
    backend_port = int(config.get("backend_port") or 8080)

    for attempt in range(2):
        request = safe_request(
            f"http://127.0.0.1:{backend_port}/{endpoint.lstrip('/')}",
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "x-api-key": api_key,
            },
            method="POST",
        )
        try:
            with safe_urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
                if 200 <= response.status < 300:
                    if attempt:
                        config["env"]["FRONTEND_BACKEND_API_KEY"] = api_key
                    return payload if isinstance(payload, dict) else {}, None
                return (
                    None,
                    f"InfiniDysk configuration API returned HTTP {response.status}.",
                )
        except urllib.error.HTTPError as error:
            if error.code == 401 and attempt == 0:
                recovered_key = _infinidysk_database_api_key(config)
                if recovered_key and recovered_key != api_key:
                    api_key = recovered_key
                    continue
            return None, f"InfiniDysk configuration API returned HTTP {error.code}."
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError):
            return None, "InfiniDysk configuration API is not available yet."
    return None, "InfiniDysk configuration API returned HTTP 401."


def _read_nzbdav_config_values(
    keys: tuple[str, ...], config: dict
) -> tuple[Optional[dict[str, str]], Optional[str]]:
    if not _uses_postgres_database(config):
        try:
            return {key: nzbdav_db.get_config_value(key) or "" for key in keys}, None
        except FileNotFoundError as error:
            return None, str(error)

    payload, error = _infinidysk_config_api_request(
        config, "/api/get-config", [("config-keys", key) for key in keys]
    )
    if payload is None:
        return None, error
    items = payload.get("configItems") or payload.get("ConfigItems") or []
    values = {key: "" for key in keys}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("configName") or item.get("ConfigName")
        value = item.get("configValue") or item.get("ConfigValue")
        if name in values and value is not None:
            values[name] = str(value)
    return values, None


def _write_nzbdav_config_values(
    updates: dict[str, str], config: dict
) -> tuple[bool, Optional[str]]:
    if not updates:
        return True, None
    if _uses_postgres_database(config):
        payload, error = _infinidysk_config_api_request(
            config, "/api/update-config", list(updates.items())
        )
        return payload is not None, error
    for key, value in updates.items():
        ok, error = nzbdav_db.set_config_value(key, value)
        if not ok:
            return False, error
    return True, None


def sync_nzbdav_rclone_rc(
    host: str,
    previous_managed_host: Optional[str] = None,
    user: Optional[str] = None,
    password: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    keys = ("rclone.rc-enabled", "rclone.host", "rclone.user", "rclone.pass")
    nzbdav_config = _infinidysk_config_snapshot(CONFIG_MANAGER.get("infinidysk") or {})
    current, error = _read_nzbdav_config_values(keys, nzbdav_config)
    if current is None:
        return False, error

    updates = {}
    if not current["rclone.host"]:
        updates["rclone.host"] = host
        updates["rclone.rc-enabled"] = "true"
    elif (
        previous_managed_host
        and current["rclone.host"].rstrip("/") == previous_managed_host.rstrip("/")
        and current["rclone.host"].rstrip("/") != host.rstrip("/")
    ):
        updates["rclone.host"] = host

    if user and not current["rclone.user"]:
        updates["rclone.user"] = user
    if password and not current["rclone.pass"]:
        updates["rclone.pass"] = password

    if not updates:
        return True, None

    payload, api_error = _infinidysk_config_api_request(
        nzbdav_config, "/api/update-config", list(updates.items())
    )
    if payload is not None:
        logger.info("Configured InfiniDysk to use rclone RC at %s.", host)
        return True, None
    if _uses_postgres_database(nzbdav_config):
        return False, api_error
    logger.debug(
        "InfiniDysk API unavailable in SQLite mode while configuring rclone RC; "
        "updating its SQLite configuration directly."
    )

    ok, error = _write_nzbdav_config_values(updates, nzbdav_config)
    if not ok:
        return False, error
    logger.info("Seeded InfiniDysk rclone RC settings at %s.", host)
    return True, None


def _arr_req(
    url: str,
    key: str,
    method: str = "GET",
    data: Optional[dict] = None,
    timeout: int = 10,
):
    headers = {"X-Api-Key": key, "Accept": "application/json"}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")
    req = safe_request(url, data=body, headers=headers, method=method)
    try:
        with safe_urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return raw.decode("utf-8")
    except urllib.error.HTTPError:
        logger.warning("Arr API request failed; response details are omitted.")
        raise


def _get_sab_schema(host: str, key: str, api_version: str = "v3"):
    schemas = (
        _arr_req(_arr_url(host, api_version, "downloadclient/schema"), key, "GET") or []
    )
    for item in schemas:
        impl = (item.get("implementation") or "").lower()
        name = (item.get("implementationName") or "").lower()
        if "sab" in impl or "sab" in name:
            return item
    return None


def _build_fields_from_schema(schema: dict, overrides: dict) -> list:
    fields = {}
    for f in schema.get("fields") or []:
        n = f.get("name")
        if not n:
            continue
        fields[n] = f.get("value")
    for k, v in (overrides or {}).items():
        if k in fields:
            fields[k] = v
    return [{"name": k, "value": v} for k, v in fields.items()]


def _normalize_path(p: str) -> str:
    return os.path.normpath((p or "").rstrip("/"))


def _arr_url(host: str, api_version: str, path: str) -> str:
    return _join(host, f"/api/{api_version}/{path.lstrip('/')}")


def _get_lidarr_rootfolder_payload(
    host: str, token: str, path: str, timeout: int = 10
) -> Optional[dict]:
    quality_profiles = (
        _arr_req(_arr_url(host, "v1", "qualityprofile"), token, "GET", timeout=timeout)
        or []
    )
    meta_profiles = (
        _arr_req(_arr_url(host, "v1", "metadataprofile"), token, "GET", timeout=timeout)
        or []
    )
    if not meta_profiles:
        meta_profiles = (
            _arr_req(
                _arr_url(host, "v1", "metadata/profile"),
                token,
                "GET",
                timeout=timeout,
            )
            or []
        )
    quality_id = next(
        (p.get("id") for p in quality_profiles if isinstance(p, dict) and p.get("id")),
        None,
    )
    meta_id = next(
        (p.get("id") for p in meta_profiles if isinstance(p, dict) and p.get("id")),
        None,
    )
    if not quality_id or not meta_id:
        logger.warning(
            "Lidarr rootfolder payload missing profiles (quality=%s, metadata=%s)",
            quality_id,
            meta_id,
        )
        return None
    name = os.path.basename(path.rstrip("/")) or path
    return {
        "name": name,
        "path": path,
        "defaultQualityProfileId": quality_id,
        "defaultMetadataProfileId": meta_id,
    }


def _ensure_arr_rootfolder(
    host: str,
    token: str,
    path: str,
    api_version: str = "v3",
    *,
    config_manager=None,
    before_write=None,
) -> ActionResult:
    manager = CONFIG_MANAGER if config_manager is None else config_manager

    def outcome(**kwargs):
        return arr_action_result("infinidysk", "root_folder", host, manager, **kwargs)

    if not arr_target_allowed(host, manager):
        return outcome(
            execution="skipped",
            detail="This Arr is outside the selected reconciliation scope.",
        )
    if not (host and token and path):
        return outcome(
            execution="waiting_dependency",
            detail="Waiting for the Arr API key and root path.",
            retryable=True,
        )
    try:
        url = _arr_url(host, api_version, "rootfolder")
        existing = _arr_req(url, token, "GET")
        if not isinstance(existing, list):
            raise ValueError("Unexpected root folder response")
        if any(
            _normalize_path(x.get("path", "")) == _normalize_path(path)
            for x in existing
            if isinstance(x, dict)
        ):
            return outcome(
                execution="already_present",
                verification="passed",
                detail="The required root folder is present.",
            )
        payload = {"path": path}
        if api_version == "v1":
            payload = _get_lidarr_rootfolder_payload(host, token, path)
            if not payload:
                return outcome(
                    execution="waiting_input",
                    detail="Create a Lidarr quality profile and metadata profile, then retry.",
                )
        if before_write:
            before_write()
        _arr_req(url, token, "POST", payload)
        saved = _arr_req(url, token, "GET")
        if not isinstance(saved, list) or not any(
            _normalize_path(x.get("path", "")) == _normalize_path(path)
            for x in saved
            if isinstance(x, dict)
        ):
            return outcome(
                execution="failed",
                verification="failed",
                detail="The application did not retain the required root folder.",
                retryable=True,
            )
        return outcome(
            execution="applied",
            verification="passed",
            detail="The root folder was created and read back.",
            changed=True,
        )
    except Exception as exc:
        return outcome(**request_failure(exc))


def _coerce_chmod_value(current_value, desired_value: str):
    if isinstance(current_value, int):
        try:
            return int(str(desired_value))
        except ValueError:
            return current_value
    return str(desired_value)


def _ensure_arr_permissions(
    host: str,
    token: str,
    chmod_folder: str = "777",
    set_permissions: bool = True,
    api_version: str = "v3",
    chmod_file: str = "666",
) -> ActionResult:
    def outcome(**kwargs):
        return arr_action_result(
            "infinidysk", "permissions", host, CONFIG_MANAGER, **kwargs
        )

    if not arr_target_allowed(host, CONFIG_MANAGER):
        return outcome(
            execution="skipped",
            detail="This Arr is outside the selected reconciliation scope.",
        )
    if not (host and token):
        return outcome(
            execution="waiting_dependency",
            detail="Waiting for the Arr API key.",
            retryable=True,
        )
    try:
        url = _arr_url(host, api_version, "config/mediamanagement")
        current = _arr_req(url, token, "GET")
        if not isinstance(current, dict):
            raise ValueError("Unexpected media management response")
        desired = current.copy()
        perms_key = (
            "setPermissionsLinux"
            if "setPermissionsLinux" in current and "setPermissions" not in current
            else "setPermissions"
        )
        desired[perms_key] = bool(set_permissions)
        desired["chmodFolder"] = _coerce_chmod_value(
            current.get("chmodFolder"), chmod_folder
        )
        owned_fields = [perms_key, "chmodFolder"]
        if "chmodFile" in current:
            desired["chmodFile"] = _coerce_chmod_value(current["chmodFile"], chmod_file)
            owned_fields.append("chmodFile")
        if all(desired.get(key) == current.get(key) for key in owned_fields):
            return outcome(
                execution="already_present",
                verification="passed",
                detail="The required Arr permission settings are present.",
            )
        _arr_req(url, token, "PUT", desired)
        saved = _arr_req(url, token, "GET")
        if not isinstance(saved, dict) or any(
            saved.get(key) != desired.get(key) for key in owned_fields
        ):
            return outcome(
                execution="failed",
                verification="failed",
                detail="The application did not retain the required permission settings.",
                retryable=True,
            )
        return outcome(
            execution="applied",
            verification="passed",
            detail="The Arr permission settings were applied and read back.",
            changed=True,
        )
    except Exception as exc:
        return outcome(**request_failure(exc))


def _ensure_symlink_roots(paths: list[str]) -> None:
    user_id = CONFIG_MANAGER.get("puid")
    group_id = CONFIG_MANAGER.get("pgid")
    for path in paths:
        result = ensure_media_directory(path, user_id, group_id)
        if result["ownership_mismatch"]:
            emit_action(
                ActionResult(
                    action_id="infinidysk.media_directory_ownership",
                    service_key="infinidysk",
                    action="media_directory_ownership",
                    execution="waiting_input",
                    detail="An existing media root has different ownership or is a symlink. Review it manually; DUMB did not change existing files or permissions.",
                )
            )


def ensure_nzbdav_download_client(
    arr_host: str,
    arr_api_key: str,
    nzbdav_port: int,
    nzbdav_api_key: str,
    service: str,
    name: str = "InfiniDysk",
    category_map: Optional[dict] = None,
    category: Optional[str] = None,
    test_before_save: bool = False,
    api_version: str = "v3",
    config_manager=None,
    request_fn=None,
) -> Tuple[bool, Optional[int]]:
    def _set_field(fields_list, field_name: str, value) -> bool:
        for f in fields_list or []:
            if (f.get("name") or "").lower() == field_name.lower():
                f["value"] = value
                return True
        return False

    def _clear_category_fields(fields_list) -> None:
        for f in fields_list or []:
            name = (f.get("name") or "").lower()
            if name in ("category", "moviecategory", "tvcategory", "musiccategory"):
                f["value"] = ""

    service = (service or "").lower()
    effective_category = (category or "").strip() or (category_map or {}).get(
        service, service
    )

    schema = _get_sab_schema(arr_host, arr_api_key, api_version=api_version)
    if not schema:
        raise RuntimeError("Could not fetch download client schema from Arr")

    fields_schema = schema.get("fields") or []
    field_names_raw = [f.get("name") for f in fields_schema]
    logger.debug("Download client schema fields for %s: %s", arr_host, field_names_raw)

    overrides = {
        "host": "127.0.0.1",
        "port": int(nzbdav_port),
        "apiKey": nzbdav_api_key,
        "useSsl": False,
        "urlBase": "",
    }

    schema_names = {str(f.get("name") or "").lower() for f in fields_schema}
    for key in ("category", "moviecategory", "tvcategory", "musiccategory"):
        if key in schema_names:
            overrides[key] = effective_category

    for toggle in ("usecategory", "usetags"):
        if toggle in schema_names:
            overrides[toggle] = True

    fields = _build_fields_from_schema(schema, overrides)
    _set_field(fields, "useCategory", True)
    _set_field(fields, "useTags", True)

    if not _set_field(fields, "category", effective_category):
        _set_field(fields, "movieCategory", effective_category)
        _set_field(fields, "tvCategory", effective_category)
        _set_field(fields, "musicCategory", effective_category)

    desired = {
        "name": name,
        "enable": True,
        "protocol": "usenet",
        "priority": 1,
        "implementation": schema.get("implementation"),
        "implementationName": schema.get("implementationName"),
        "configContract": schema.get("configContract"),
        "infoLink": schema.get("infoLink"),
        "tags": [],
        "fields": fields,
    }

    return _upsert_managed_download_client(
        arr_host,
        arr_api_key,
        desired,
        provider="infinidysk",
        managed_fields=set(overrides)
        | {
            "category",
            "movieCategory",
            "tvCategory",
            "musicCategory",
            "useCategory",
            "useTags",
        },
        api_version=api_version,
        test_connection=test_before_save,
        request_fn=request_fn or _arr_req,
        aliases=("infinidysk", "nzbdav"),
        config_manager=config_manager or CONFIG_MANAGER,
    )


def _wait_for_arr(
    host: str,
    token: str,
    timeout_s: int = 60,
    interval_s: float = 2.0,
    api_version: str = "v3",
    provider: str = "infinidysk",
) -> bool:
    if not arr_target_allowed(host, CONFIG_MANAGER):
        return False
    deadline = time.monotonic() + max(1, timeout_s)
    url = _arr_url(host, api_version, "system/status")
    while time.monotonic() < deadline:
        if _shutdown_requested():
            return False
        try:
            _arr_req(url, token, "GET", timeout=5)
            emit_action(
                arr_action_result(
                    provider,
                    "readiness",
                    host,
                    CONFIG_MANAGER,
                    execution="already_present",
                    verification="passed",
                    detail="The authenticated Arr API is ready.",
                )
            )
            return True
        except Exception as exc:
            failure = request_failure(exc)
            if not failure["retryable"]:
                emit_action(
                    arr_action_result(
                        provider, "readiness", host, CONFIG_MANAGER, **failure
                    )
                )
                return False
            time.sleep(interval_s)
    emit_action(
        arr_action_result(
            provider,
            "readiness",
            host,
            CONFIG_MANAGER,
            execution="waiting_dependency",
            detail="Waiting for the Arr API to become ready.",
            retryable=True,
        )
    )
    if provider == "infinidysk":
        _schedule_nzbdav_retry()
    return False


def _with_retries(
    fn,
    *args,
    attempts: int = 3,
    base_delay_s: float = 2.0,
    backoff: float = 1.6,
    **kwargs,
):
    last_err = None
    delay = max(0.1, base_delay_s)
    count = max(1, attempts)
    for index in range(count):
        if _shutdown_requested():
            raise RuntimeError("Shutdown requested")
        try:
            result = fn(*args, **kwargs)
            if not isinstance(result, ActionResult):
                return result
            if (
                result.execution not in {"failed", "waiting_dependency"}
                or not result.retryable
                or index == count - 1
            ):
                emit_action(result)
                if result.retryable and result.execution in {
                    "failed",
                    "waiting_dependency",
                }:
                    _schedule_nzbdav_retry()
                return result
        except Exception as exc:
            last_err = exc
            if not request_failure(exc)["retryable"] or index == count - 1:
                raise
        time.sleep(delay)
        delay *= backoff
    raise last_err if last_err else RuntimeError("retry failed")


def _wait_for_nzbdav(
    host: str, port: int, timeout_s: int = 10, interval_s: float = 1.0
) -> bool:
    deadline = time.time() + max(1, timeout_s)
    url = f"http://{host}:{port}/"
    while time.time() < deadline:
        try:
            req = safe_request(url, method="GET")
            with safe_urlopen(req, timeout=3) as resp:
                resp.read(1)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code in (200, 401, 403):
                return True
            time.sleep(interval_s)
        except Exception:
            time.sleep(interval_s)
    return False


_NZBDAV_RETRY = BoundedIntegrationRetry()


def _shutdown_requested():
    try:
        from utils.dependencies import get_process_handler

        return bool(getattr(get_process_handler(), "shutting_down", False))
    except Exception:
        return False


def _schedule_nzbdav_retry(delay_s: int = 15) -> bool:
    emit_action(
        ActionResult(
            action_id="infinidysk.readiness",
            service_key="infinidysk",
            action="readiness",
            execution="waiting_dependency",
            detail="Setup is waiting for application readiness; automatic retries are bounded.",
            retryable=True,
        )
    )
    return _NZBDAV_RETRY.schedule(
        patch_nzbdav_config, _shutdown_requested, delay_s=delay_s
    )


def _merge_instances(existing, auto_list, owned=None, retain_hosts=()):
    owned = owned if owned is not None else {}
    desired = {str(item.get("Host") or "").lower(): item for item in auto_list}
    merged = []
    consumed = set()
    keys = ("Host", "ApiKey", "Category", "Instance")
    for item in existing or []:
        if not isinstance(item, dict):
            merged.append(item)
            continue
        host = str(item.get("Host") or "").lower()
        target = desired.get(host)
        record = owned.get(host)
        managed = bool(
            record
            and record.get("fingerprint")
            == fingerprint({key: item.get(key) for key in keys})
        )
        if not target:
            if managed and host not in retain_hosts:
                owned.pop(host, None)
            else:
                merged.append(item)
            continue
        consumed.add(host)
        if not managed:
            merged.append(item)
            emit_action(
                arr_action_result(
                    "infinidysk",
                    "arr_registration",
                    target.get("Host"),
                    CONFIG_MANAGER,
                    execution="waiting_input",
                    detail="An existing Arr registration is unowned or was edited outside DUMB; it was preserved.",
                )
            )
            continue
        updated = dict(item)
        updated.update(target)
        merged.append(updated)
        owned[host] = {
            "fingerprint": fingerprint({key: updated.get(key) for key in keys})
        }
    for host, target in desired.items():
        if host in consumed:
            continue
        merged.append(target)
        owned[host] = {
            "fingerprint": fingerprint({key: target.get(key) for key in keys})
        }
    return merged


def patch_nzbdav_config(*, result_collector=None):
    with capture_integration_results(result_collector) as outcomes:
        result = _patch_nzbdav_config()
    reset_retry_after_success(_NZBDAV_RETRY, result, outcomes)
    return result


def _patch_nzbdav_config():
    """Synchronize managed settings using the generation-specific contract."""
    from utils.infinidysk_v2_topology import is_v2

    if is_v2(CONFIG_MANAGER.get("infinidysk")):
        from utils.dependencies import get_process_handler
        from utils.infinidysk_v2_arr_sync import synchronize_arr_config

        return synchronize_arr_config(get_process_handler(), CONFIG_MANAGER)
    from utils.infinidysk_migration_admission import (
        INFINIDYSK_MIGRATION_ADMISSION_LOCK,
        infinidysk_namespace_migration_active,
        infinidysk_postgres_migration_active,
        release_infinidysk_external_mutation,
        reserve_infinidysk_external_mutation,
    )
    from utils.service_postgres import infinidysk_postgres_migration_authorized

    if not _NZBDAV_PATCH_LOCK.acquire(blocking=False):
        logger.debug(
            "InfiniDysk configuration synchronization is already running; "
            "skipping duplicate request."
        )
        return False, None

    mutation_token = None
    try:
        migration_owned = bool(
            getattr(_NZBDAV_PATCH_CONTEXT, "defer_runtime_integrations", False)
            or infinidysk_postgres_migration_authorized()
        )
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if not migration_owned and (
                infinidysk_postgres_migration_active()
                or infinidysk_namespace_migration_active()
            ):
                return False, (
                    "InfiniDysk configuration synchronization was deferred because a "
                    "guarded migration job is active."
                )
            if not migration_owned:
                # Keep migration admission atomic with this configuration mutation,
                # but release the shared admission lock before waiting for Arr APIs.
                # A dedicated single-flight lock prevents duplicate startup callers
                # from serializing the same 60-second dependency waits.
                mutation_token = reserve_infinidysk_external_mutation(
                    "InfiniDysk configuration synchronization"
                )
        return _patch_nzbdav_config_admitted()
    finally:
        try:
            release_infinidysk_external_mutation(mutation_token)
        finally:
            _NZBDAV_PATCH_LOCK.release()


def _patch_nzbdav_config_admitted():
    config = _infinidysk_config_snapshot(CONFIG_MANAGER.get("infinidysk") or {})
    download_client_name = (
        "NzbDAV"
        if "nzbdav" in str(config.get("process_name") or "").lower()
        else "InfiniDysk"
    )
    standalone_symlink_root = _infinidysk_symlink_root(config)
    standalone_mount_root = _infinidysk_mount_root(config)
    backend_port = int(config.get("backend_port") or 8080)
    ledger_dir = config.get("config_dir") or (
        os.path.dirname(config["config_file"]) if config.get("config_file") else None
    )
    ledger_file = (
        os.path.join(ledger_dir, ".dumb-arr-links.json") if ledger_dir else None
    )
    ownership = read_ownership(ledger_file) if ledger_file else {}

    radarr_entries, sonarr_entries, lidarr_entries, whisparr_entries = (
        _collect_arr_entries()
    )
    sports = _collect_family("sportarr")
    retain_hosts = set()
    for service in ("radarr", "sonarr", "lidarr", "whisparr"):
        for instance in (
            (CONFIG_MANAGER.get(service) or {}).get("instances") or {}
        ).values():
            if (
                isinstance(instance, dict)
                and instance.get("enabled")
                and has_core_service(instance, "infinidysk")
            ):
                port = instance.get("port") or instance.get("host_port")
                if port:
                    retain_hosts.add(
                        _arr_host(port, instance.get("config_file") or "").lower()
                    )
    if (
        not radarr_entries
        and not sonarr_entries
        and not lidarr_entries
        and not sports
        and not whisparr_entries
        and not ownership
    ):
        logger.info("No Arr instances configured for InfiniDysk.")
        return False, None

    root_paths = []
    base_roots = set()
    for svc_name, entries in (
        ("radarr", radarr_entries),
        ("sonarr", sonarr_entries),
        ("lidarr", lidarr_entries),
        ("whisparr", whisparr_entries),
        ("sportarr", sports),
    ):
        for entry in entries:
            category = (entry.get("Category") or "").strip().lower()
            if not category:
                continue
            core_services = _instance_core_services(svc_name, entry.get("Instance"))
            use_combined = (
                "decypharr" in core_services and "infinidysk" in core_services
            )
            symlink_root = (
                "/mnt/debrid/combined_symlinks"
                if use_combined
                else standalone_symlink_root
            )
            logger.info(
                "InfiniDysk Arr rootfolder base for %s:%s set to %s (combined=%s)",
                svc_name,
                entry.get("Instance") or "default",
                symlink_root,
                use_combined,
            )
            base_roots.add(symlink_root)
            root_paths.append(os.path.join(symlink_root, category))
    root_paths = sorted(set(root_paths))
    if root_paths:
        try:
            _ensure_symlink_roots(sorted(base_roots) + root_paths)
        except Exception:
            logger.warning(
                "Failed to create or inspect required InfiniDysk media roots."
            )
            emit_action(
                ActionResult(
                    action_id="infinidysk.media_directory_ownership",
                    service_key="infinidysk",
                    action="media_directory_ownership",
                    execution="failed",
                    detail="A required media root could not be created or inspected. Review the configured storage path.",
                    retryable=True,
                )
            )

    config_values, config_error = _read_nzbdav_config_values(
        ("arr.instances", "api.categories", "rclone.mount-dir"), config
    )
    if config_values is None:
        if "HTTP 401" in str(config_error) or "HTTP 403" in str(config_error):
            emit_action(
                ActionResult(
                    action_id="infinidysk.configuration",
                    service_key="infinidysk",
                    action="configuration",
                    execution="waiting_input",
                    detail="InfiniDysk rejected its configured API key. Correct the credentials and retry.",
                )
            )
            return False, None
        if _uses_postgres_database(config):
            logger.info(
                "InfiniDysk PostgreSQL configuration API is not ready; deferring managed settings: %s",
                config_error,
            )
            _schedule_nzbdav_retry()
            return False, None
        return False, config_error
    existing = config_values["arr.instances"]
    try:
        existing_obj = json.loads(existing) if existing else {}
    except Exception:
        existing_obj = {}

    merged_radarr = _merge_instances(
        existing_obj.get("RadarrInstances", []),
        radarr_entries,
        ownership.setdefault("radarr", {}),
        retain_hosts=retain_hosts,
    )
    merged_sonarr = _merge_instances(
        existing_obj.get("SonarrInstances", []),
        sonarr_entries,
        ownership.setdefault("sonarr", {}),
        retain_hosts=retain_hosts,
    )
    merged_lidarr = _merge_instances(
        existing_obj.get("LidarrInstances", []),
        lidarr_entries,
        ownership.setdefault("lidarr", {}),
        retain_hosts=retain_hosts,
    )
    merged_whisparr = _merge_instances(
        existing_obj.get("WhisparrInstances", []),
        whisparr_entries,
        ownership.setdefault("whisparr", {}),
        retain_hosts=retain_hosts,
    )
    queue_rules = existing_obj.get("QueueRules", []) or []

    new_obj = {
        **existing_obj,
        "RadarrInstances": merged_radarr,
        "SonarrInstances": merged_sonarr,
        "LidarrInstances": merged_lidarr,
        "WhisparrInstances": merged_whisparr,
        "QueueRules": queue_rules,
    }
    new_value = json.dumps(new_obj, separators=(",", ":"), sort_keys=True)

    updates = {}
    if new_value != (existing or ""):
        updates["arr.instances"] = new_value

    current_categories = config_values["api.categories"]
    category_set = {
        item.strip().lower() for item in current_categories.split(",") if item.strip()
    }
    category_set.update({"movies", "tv", "music", "whisparr"})
    for entry in (
        radarr_entries + sonarr_entries + lidarr_entries + whisparr_entries + sports
    ):
        cat = (entry.get("Category") or "").strip().lower()
        if cat:
            category_set.add(cat)
    desired_categories = ",".join(sorted(category_set))
    if desired_categories and desired_categories != current_categories:
        updates["api.categories"] = desired_categories

    rclone_mount_dir = config_values["rclone.mount-dir"]
    if not rclone_mount_dir:
        updates["rclone.mount-dir"] = standalone_mount_root

    ok, err = _write_nzbdav_config_values(updates, config)
    if not ok:
        return False, err
    if ledger_file:
        write_ownership(ledger_file, ownership)
    updated = bool(updates)
    if "arr.instances" in updates:
        logger.info("Updated InfiniDysk arr.instances configuration.")
    if "api.categories" in updates:
        logger.info("Updated InfiniDysk api.categories to %s", desired_categories)
    if "rclone.mount-dir" in updates:
        logger.info("Set InfiniDysk rclone.mount-dir to %s.", standalone_mount_root)

    if getattr(_NZBDAV_PATCH_CONTEXT, "defer_runtime_integrations", False):
        logger.info(
            "Deferring InfiniDysk Arr root/download-client calls until the guarded migration restarts its consumers."
        )
        return updated, None

    try:
        for entry in radarr_entries:
            host = entry.get("Host")
            if not arr_target_allowed(host, CONFIG_MANAGER):
                continue
            api_key = entry.get("ApiKey")
            root_path = entry.get("Category")
            if root_path:
                core_services = _instance_core_services("radarr", entry.get("Instance"))
                use_combined = (
                    "decypharr" in core_services and "infinidysk" in core_services
                )
                symlink_root = (
                    "/mnt/debrid/combined_symlinks"
                    if use_combined
                    else standalone_symlink_root
                )
                logger.info(
                    "InfiniDysk Arr rootfolder base for radarr:%s set to %s (combined=%s)",
                    entry.get("Instance") or "default",
                    symlink_root,
                    use_combined,
                )
                root_path = os.path.join(symlink_root, root_path)
            else:
                root_path = None
            if not (host and api_key):
                continue
            api_version = "v3"
            if not _wait_for_arr(host, api_key, api_version=api_version):
                logger.warning("Timed out waiting for Radarr at %s", host)
                continue
            _with_retries(
                _ensure_arr_permissions,
                host,
                api_key,
                attempts=3,
                api_version=api_version,
            )
            if root_path:
                _with_retries(
                    _ensure_arr_rootfolder,
                    host,
                    api_key,
                    root_path,
                    attempts=3,
                    api_version=api_version,
                )
        for entry in sonarr_entries:
            host = entry.get("Host")
            if not arr_target_allowed(host, CONFIG_MANAGER):
                continue
            api_key = entry.get("ApiKey")
            root_path = entry.get("Category")
            if root_path:
                core_services = _instance_core_services("sonarr", entry.get("Instance"))
                use_combined = (
                    "decypharr" in core_services and "infinidysk" in core_services
                )
                symlink_root = (
                    "/mnt/debrid/combined_symlinks"
                    if use_combined
                    else standalone_symlink_root
                )
                logger.info(
                    "InfiniDysk Arr rootfolder base for sonarr:%s set to %s (combined=%s)",
                    entry.get("Instance") or "default",
                    symlink_root,
                    use_combined,
                )
                root_path = os.path.join(symlink_root, root_path)
            else:
                root_path = None
            if not (host and api_key):
                continue
            api_version = "v3"
            if not _wait_for_arr(host, api_key, api_version=api_version):
                logger.warning("Timed out waiting for Sonarr at %s", host)
                continue
            _with_retries(
                _ensure_arr_permissions,
                host,
                api_key,
                attempts=3,
                api_version=api_version,
            )
            if root_path:
                _with_retries(
                    _ensure_arr_rootfolder,
                    host,
                    api_key,
                    root_path,
                    attempts=3,
                    api_version=api_version,
                )
        for entry in lidarr_entries:
            host = entry.get("Host")
            if not arr_target_allowed(host, CONFIG_MANAGER):
                continue
            api_key = entry.get("ApiKey")
            root_path = entry.get("Category")
            if root_path:
                core_services = _instance_core_services("lidarr", entry.get("Instance"))
                use_combined = (
                    "decypharr" in core_services and "infinidysk" in core_services
                )
                symlink_root = (
                    "/mnt/debrid/combined_symlinks"
                    if use_combined
                    else standalone_symlink_root
                )
                logger.info(
                    "InfiniDysk Arr rootfolder base for lidarr:%s set to %s (combined=%s)",
                    entry.get("Instance") or "default",
                    symlink_root,
                    use_combined,
                )
                root_path = os.path.join(symlink_root, root_path)
            else:
                root_path = None
            if not (host and api_key):
                continue
            api_version = "v1"
            if not _wait_for_arr(host, api_key, api_version=api_version):
                logger.warning("Timed out waiting for Lidarr at %s", host)
                continue
            _with_retries(
                _ensure_arr_permissions,
                host,
                api_key,
                attempts=3,
                api_version=api_version,
            )
            if root_path:
                _with_retries(
                    _ensure_arr_rootfolder,
                    host,
                    api_key,
                    root_path,
                    attempts=3,
                    api_version=api_version,
                )
        for entry in whisparr_entries:
            host = entry.get("Host")
            if not arr_target_allowed(host, CONFIG_MANAGER):
                continue
            api_key = entry.get("ApiKey")
            root_path = entry.get("Category")
            if root_path:
                core_services = _instance_core_services(
                    "whisparr", entry.get("Instance")
                )
                use_combined = (
                    "decypharr" in core_services and "infinidysk" in core_services
                )
                symlink_root = (
                    "/mnt/debrid/combined_symlinks"
                    if use_combined
                    else standalone_symlink_root
                )
                logger.info(
                    "InfiniDysk Arr rootfolder base for whisparr:%s set to %s (combined=%s)",
                    entry.get("Instance") or "default",
                    symlink_root,
                    use_combined,
                )
                root_path = os.path.join(symlink_root, root_path)
            else:
                root_path = None
            if not (host and api_key):
                continue
            api_version = "v3"
            if not _wait_for_arr(host, api_key, api_version=api_version):
                logger.warning("Timed out waiting for Whisparr at %s", host)
                continue
            _with_retries(
                _ensure_arr_permissions,
                host,
                api_key,
                attempts=3,
                api_version=api_version,
            )
            if root_path:
                _with_retries(
                    _ensure_arr_rootfolder,
                    host,
                    api_key,
                    root_path,
                    attempts=3,
                    api_version=api_version,
                )
    except Exception as e:
        logger.warning("Failed to ensure Arr root folders: %s", e)

    nzbdav_api_key = _infinidysk_api_key(config)
    if not nzbdav_api_key:
        logger.warning(
            "InfiniDysk API key not found; skipping Arr download client setup."
        )
        emit_action(
            ActionResult(
                action_id="infinidysk.configuration",
                service_key="infinidysk",
                action="configuration",
                execution="waiting_dependency",
                detail="Waiting for the provider application API key.",
                retryable=True,
            )
        )
        _schedule_nzbdav_retry()
        return updated, None

    if not _wait_for_nzbdav("127.0.0.1", backend_port, timeout_s=10, interval_s=1.0):
        logger.warning(
            "InfiniDysk backend not reachable on %s:%s; skipping download client setup.",
            "127.0.0.1",
            backend_port,
        )
        _schedule_nzbdav_retry()
        return updated, None

    if not _uses_postgres_database(config):
        _, auth_error = _infinidysk_config_api_request(
            config, "/api/get-config", [("config-keys", "api.categories")]
        )
        if auth_error == "InfiniDysk configuration API returned HTTP 401.":
            logger.warning(
                "InfiniDysk rejected its configured API key; deferring Arr download client setup."
            )
            emit_action(
                ActionResult(
                    action_id="infinidysk.configuration",
                    service_key="infinidysk",
                    action="configuration",
                    execution="waiting_input",
                    detail="InfiniDysk rejected its configured API key. Correct the credentials and retry.",
                )
            )
            return updated, None
        nzbdav_api_key = _infinidysk_api_key(config)

    for entry in sports:
        from utils.sportarr_settings import provision

        host, token = entry["Host"], entry["ApiKey"]
        if not arr_target_allowed(host, CONFIG_MANAGER) or not _wait_for_arr(
            host, token
        ):
            continue
        combined = "decypharr" in _instance_core_services("sportarr", entry["Instance"])
        base = "/mnt/debrid/combined_symlinks" if combined else standalone_symlink_root
        for options in (
            {"root": os.path.join(base, entry["Category"])},
            {
                "port": backend_port,
                "category": entry["Category"],
                "api_key": nzbdav_api_key,
            },
        ):
            outcome = emit_action(
                provision(CONFIG_MANAGER, host, token, "infinidysk", **options)
            )
            if outcome.retryable:
                _schedule_nzbdav_retry()
    category_map = {
        "radarr": "movies",
        "sonarr": "tv",
        "lidarr": "music",
        "whisparr": "whisparr",
    }
    for entry in radarr_entries:
        host = entry.get("Host")
        if not arr_target_allowed(host, CONFIG_MANAGER):
            continue
        api_key = entry.get("ApiKey")
        if not (host and api_key):
            continue
        api_version = "v3"
        if not _wait_for_arr(host, api_key, api_version=api_version):
            logger.warning("Timed out waiting for Radarr at %s", host)
            continue
        try:
            _with_retries(
                ensure_nzbdav_download_client,
                host,
                api_key,
                backend_port,
                nzbdav_api_key,
                "radarr",
                name=download_client_name,
                category=entry.get("Category"),
                category_map=category_map,
                api_version=api_version,
            )
        except Exception as e:
            logger.warning("Failed configuring Radarr download client: %s", e)

    for entry in sonarr_entries:
        host = entry.get("Host")
        if not arr_target_allowed(host, CONFIG_MANAGER):
            continue
        api_key = entry.get("ApiKey")
        if not (host and api_key):
            continue
        api_version = "v3"
        if not _wait_for_arr(host, api_key, api_version=api_version):
            logger.warning("Timed out waiting for Sonarr at %s", host)
            continue
        try:
            _with_retries(
                ensure_nzbdav_download_client,
                host,
                api_key,
                backend_port,
                nzbdav_api_key,
                "sonarr",
                name=download_client_name,
                category=entry.get("Category"),
                category_map=category_map,
                api_version=api_version,
            )
        except Exception as e:
            logger.warning("Failed configuring Sonarr download client: %s", e)

    for entry in lidarr_entries:
        host = entry.get("Host")
        if not arr_target_allowed(host, CONFIG_MANAGER):
            continue
        api_key = entry.get("ApiKey")
        if not (host and api_key):
            continue
        api_version = "v1"
        if not _wait_for_arr(host, api_key, api_version=api_version):
            logger.warning("Timed out waiting for Lidarr at %s", host)
            continue
        try:
            _with_retries(
                ensure_nzbdav_download_client,
                host,
                api_key,
                backend_port,
                nzbdav_api_key,
                "lidarr",
                name=download_client_name,
                category=entry.get("Category"),
                category_map=category_map,
                api_version=api_version,
            )
        except Exception as e:
            logger.warning("Failed configuring Lidarr download client: %s", e)

    for entry in whisparr_entries:
        host = entry.get("Host")
        if not arr_target_allowed(host, CONFIG_MANAGER):
            continue
        api_key = entry.get("ApiKey")
        if not (host and api_key):
            continue
        api_version = "v3"
        if not _wait_for_arr(host, api_key, api_version=api_version):
            logger.warning("Timed out waiting for Whisparr at %s", host)
            continue
        try:
            _with_retries(
                ensure_nzbdav_download_client,
                host,
                api_key,
                backend_port,
                nzbdav_api_key,
                "whisparr",
                name=download_client_name,
                category=entry.get("Category"),
                category_map=category_map,
                api_version=api_version,
            )
        except Exception as e:
            logger.warning("Failed configuring Whisparr download client: %s", e)

    return updated, None
