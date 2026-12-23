from utils.global_logger import logger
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
from utils.core_services import get_core_services, has_core_service
from utils.private_files import atomic_write_private_text
from utils.integration_ownership import (
    ensure_media_directory,
    arr_ownership_path,
    fingerprint,
    read_ownership,
    write_ownership,
)
from utils.url_security import safe_request, safe_urlopen
from utils.versions import Versions
from collections import OrderedDict
import os, json, re, time, threading
import defusedxml.ElementTree as ET
import urllib.request
import urllib.error
from typing import Optional, Tuple

# ---------------------------------------------------------------------------
# Helpers: provider -> folder mapping
# ---------------------------------------------------------------------------


def _provider_folder(name_lc: str, mount_root: str) -> str:
    """
    Map provider -> expected terminal directory for the consolidated Decypharr
    mount root.
    - realdebrid  -> __all__
    - torbox      -> torrents
    - alldebrid   -> torrents
    - debridlink  -> torrents
    - usenet      -> nzbs
    - default     -> other
    """
    if name_lc == "realdebrid":
        return os.path.join(mount_root, "__all__")
    elif name_lc == "usenet":
        return os.path.join(mount_root, "nzbs")
    elif name_lc in ("torbox", "alldebrid", "debridlink"):
        return os.path.join(mount_root, "torrents")
    else:
        return os.path.join(mount_root, "other")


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


# ---------------------------------------------------------------------------
# Helpers: Arr discovery & API
# ---------------------------------------------------------------------------


def _parse_arr_api_key(config_xml_path: str) -> str:
    """Best-effort extraction of <ApiKey> from a Sonarr/Radarr config.xml."""
    try:
        if not (config_xml_path and os.path.exists(config_xml_path)):
            return ""
        tree = ET.parse(config_xml_path)
        root = tree.getroot()
        node = root.find(".//ApiKey")
        if node is not None and (node.text or "").strip():
            return node.text.strip()
    except Exception as e:
        logger.warning(f"Failed reading ApiKey from {config_xml_path}: {e}")
    return ""


def _arr_host(port, config_file):
    base = ""
    try:
        if config_file and os.path.isfile(config_file):
            base = (ET.parse(config_file).getroot().findtext("UrlBase") or "").strip()
    except (OSError, ET.ParseError):
        pass
    # UrlBase is a path, never an authority or query string.
    if base and (
        not base.startswith("/")
        or base.startswith("//")
        or any(ch in base for ch in ("?", "#", "\\", "\r", "\n"))
    ):
        raise ValueError("Arr UrlBase must be an absolute URL path")
    return f"http://127.0.0.1:{port}{base.rstrip('/')}"


def _collect_arr_entries(
    decypharr_cfg: dict, existing_arrs: Optional[list] = None
) -> list:
    """
    Build the arrs[] list from CONFIG_MANAGER instances of sonarr/radarr/lidarr
    whose core_service list includes "decypharr". Host is always 127.0.0.1 and the
    port is taken from the instance config; token from the instance's config.xml.
    Includes per-instance labeling using instance_name.
    """
    entries = []
    existing_by_name = {
        (entry.get("name") or "").strip().lower(): entry
        for entry in (existing_arrs or [])
        if isinstance(entry, dict)
    }
    has_download_uncached_override = "arrs_download_uncached" in decypharr_cfg
    for svc_name in ("sonarr", "radarr", "lidarr", "sportarr", "whisparr"):
        svc_cfg = CONFIG_MANAGER.get(svc_name) or {}
        instances = (svc_cfg.get("instances") or {}) or {}
        for inst_key, inst in instances.items():
            if not inst.get("enabled"):
                continue
            if not has_core_service(inst, "decypharr"):
                continue

            # Port precedence: instance.port or instance.host_port
            port = inst.get("port") or inst.get("host_port")
            try:
                port = str(int(port)) if port is not None else None
            except Exception:
                port = None

            cfg_path = (inst.get("config_file") or "").strip()
            host = _arr_host(port, cfg_path) if port else ""
            token = _parse_arr_api_key(cfg_path)

            inst_name = (
                inst.get("instance_name") or inst.get("name") or inst_key or ""
            ).strip()
            label = f"{svc_name}:{inst_name}" if inst_name else svc_name
            existing_entry = existing_by_name.get(label.strip().lower()) or {}
            if has_download_uncached_override:
                download_uncached = bool(decypharr_cfg.get("arrs_download_uncached"))
            else:
                download_uncached = bool(existing_entry.get("download_uncached", False))

            entries.append(
                {
                    "name": label,
                    "host": host,
                    "token": token,
                    "download_uncached": download_uncached,
                    "source": "auto",
                }
            )
    return entries


COMBINED_ROOT_COMPANION_SERVICES = {"infinidysk", "altmount"}


def _merge_decypharr_arrs(existing, desired):
    desired_by_name = {entry["name"]: entry for entry in desired}
    retained = []
    consumed = set()
    for entry in existing:
        if not isinstance(entry, dict):
            retained.append(entry)
            continue
        name = entry.get("name")
        target = desired_by_name.get(name)
        if entry.get("source") != "auto":
            retained.append(entry)
            if target and (
                entry.get("host") == target.get("host") or name == target.get("name")
            ):
                consumed.add(name)
                emit_action(
                    arr_action_result(
                        "decypharr",
                        "arr_registration",
                        target.get("host"),
                        CONFIG_MANAGER,
                        execution="waiting_input",
                        detail="An existing Arr registration is user-managed; it was preserved.",
                    )
                )
            continue
        if not target:
            # Only explicitly marked auto entries may retire on opt-out.
            continue
        if not target.get("token"):
            retained.append(entry)
            consumed.add(name)
            emit_action(
                arr_action_result(
                    "decypharr",
                    "arr_registration",
                    target.get("host"),
                    CONFIG_MANAGER,
                    execution="waiting_dependency",
                    detail="Waiting for the Arr API key before refreshing its registration.",
                    retryable=True,
                )
            )
            continue
        merged = dict(entry)
        merged.update(target)
        if entry.get("enabled") is False:
            merged["enabled"] = False
        retained.append(merged)
        consumed.add(name)
    retained.extend(
        entry
        for entry in desired
        if entry["name"] not in consumed and entry.get("token")
    )
    return retained


def _uses_combined_root(core_services: list[str]) -> bool:
    normalized = {str(service or "").strip().lower() for service in core_services}
    return "decypharr" in normalized and bool(
        normalized.intersection(COMBINED_ROOT_COMPANION_SERVICES)
    )


def expected_arr_category(config, service, instance_key):
    """Exact native/client category; deliberately retains the configured label."""
    instance = ((config.get(service) or {}).get("instances") or {}).get(
        instance_key
    ) or {}
    label = (
        instance.get("instance_name") or instance.get("name") or instance_key or ""
    ).strip()
    return f"{service}:{label}" if label else service


def expected_arr_root(config, service, instance_key):
    """Pure expected-root recipe shared with read-only arrangement verification."""
    instance = ((config.get(service) or {}).get("instances") or {}).get(
        instance_key
    ) or {}
    label = (
        instance.get("instance_name") or instance.get("name") or instance_key or ""
    ).strip()
    links = get_core_services(instance)
    base = (
        "/mnt/debrid/combined_symlinks"
        if _uses_combined_root(links)
        else "/mnt/debrid/decypharr_symlinks"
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


# --- HTTP helpers for Arr ----------------------------------------------------


def _join(host: str, path: str) -> str:
    return f"{host.rstrip('/')}/{path.lstrip('/')}"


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
        # Upstream response bodies can echo API keys and passwords.
        logger.warning("Arr API request failed; response details are omitted.")
        raise


def _arr_test_passed(result) -> bool:
    """Accept Arr's empty JSON success bodies, including JSON encoded as text."""
    if result in (None, [], {}):
        return True
    if not isinstance(result, str):
        return False
    body = result.strip()
    if not body:
        return True
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return False
    return parsed in (None, [], {})


def _normalize_path(p: str) -> str:
    return os.path.normpath((p or "").rstrip("/"))


def _debrid_key(entry: dict) -> str:
    if not isinstance(entry, dict):
        return ""
    return (entry.get("provider") or entry.get("name") or "").strip().lower()


def _debrid_api_defaults(provider: str, *, current_schema: bool) -> dict[str, str]:
    """API controls for a new or untuned provider, preserving schema recipes."""
    if str(provider or "").strip().lower() == "torbox":
        return {
            "rate_limit": "2/second",
            "torrents_refresh_interval": "30m",
        }
    return {
        "rate_limit": "250/minute",
        "torrents_refresh_interval": "10m" if current_schema else "15s",
    }


def _backfill_debrid_api_defaults(
    entry: dict, provider: str, *, current_schema: bool
) -> bool:
    changed = False
    torbox = str(provider or "").strip().lower() == "torbox"
    for key, value in _debrid_api_defaults(
        provider, current_schema=current_schema
    ).items():
        if torbox:
            missing = key not in entry or entry[key] is None or entry[key] == ""
        else:
            # Retain the existing backfill behavior for other providers.
            missing = not entry.get(key)
        if missing:
            entry[key] = value
            changed = True
    return changed


def _has_usenet_providers(config_data: dict) -> bool:
    try:
        providers = (config_data.get("usenet") or {}).get("providers") or []
        return bool([p for p in providers if isinstance(p, dict) and p.get("host")])
    except Exception:
        return False


def _read_decypharr_api_token(config_dir: str) -> str:
    auth_path = os.path.join(config_dir or "/decypharr", "auth.json")
    try:
        if not os.path.exists(auth_path):
            return ""
        with open(auth_path, "r") as handle:
            data = json.load(handle)
        return (data.get("api_token") or "").strip()
    except Exception:
        return ""


def _arr_url(host: str, api_version: str, path: str) -> str:
    return _join(host, f"/api/{api_version}/{path.lstrip('/')}")


def _get_lidarr_rootfolder_payload(host: str, token: str, path: str) -> Optional[dict]:
    quality_profiles = (
        _arr_req(_arr_url(host, "v1", "qualityprofile"), token, "GET") or []
    )
    meta_profiles = (
        _arr_req(_arr_url(host, "v1", "metadataprofile"), token, "GET") or []
    )
    if not meta_profiles:
        meta_profiles = (
            _arr_req(_arr_url(host, "v1", "metadata/profile"), token, "GET") or []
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
    host: str, token: str, path: str, api_version: str = "v3"
) -> ActionResult:
    def outcome(**kwargs):
        return arr_action_result(
            "decypharr", "root_folder", host, CONFIG_MANAGER, **kwargs
        )

    if not arr_target_allowed(host, CONFIG_MANAGER):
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
            "decypharr", "permissions", host, CONFIG_MANAGER, **kwargs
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


def _get_qbt_schema(host: str, key: str, api_version: str = "v3"):
    schemas = (
        _arr_req(_arr_url(host, api_version, "downloadclient/schema"), key, "GET") or []
    )
    for item in schemas:
        impl = (item.get("implementation") or "").lower()
        name = (item.get("implementationName") or "").lower()
        if "qbit" in impl or "qbit" in name:
            return item
    return schemas[0] if schemas else None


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


def ensure_decypharr_download_client(
    arr_host: str,
    arr_api_key: str,
    decypharr_port: int,
    service: str,
    name: str = "decypharr",
    category_map: Optional[dict] = None,
    category: Optional[str] = None,
    test_before_save: bool = False,
    api_version: str = "v3",
) -> Tuple[bool, Optional[int]]:
    """Create or update a qBittorrent client named `decypharr` that points to Decypharr.

    Username = Arr host (e.g. http://127.0.0.1:7878)
    Password = Arr ApiKey
    Host = 127.0.0.1
    Port = decypharr_port
    Category = category_map.get(service) or service

    Returns (changed, client_id).
    """

    def _set_field(fields_list, field_name: str, value) -> bool:
        # Set a schema-built field value by case-insensitive name match.
        for f in fields_list or []:
            if (f.get("name") or "").lower() == field_name.lower():
                f["value"] = value
                return True
        return False

    service = (service or "").lower()

    # Fall back to category_map[service] or service if needed.
    effective_category = (category or "").strip() or (category_map or {}).get(
        service, service
    )
    logger.info(
        "Categorizing Decypharr download client for %s as '%s'",
        service,
        effective_category,
    )

    schema = _get_qbt_schema(arr_host, arr_api_key, api_version=api_version)
    if not schema:
        raise RuntimeError("Could not fetch download client schema from Arr")

    # Log schema field names to remove ambiguity about what Arr expects
    fields_schema = schema.get("fields") or []
    field_names_raw = [f.get("name") for f in fields_schema]
    logger.debug("Download client schema fields for %s: %s", arr_host, field_names_raw)

    impl = schema.get("implementation")
    impl_name = schema.get("implementationName")
    contract = schema.get("configContract")
    info_link = schema.get("infoLink")

    overrides = {
        "host": "127.0.0.1",
        "port": int(decypharr_port),
        "useSsl": False,
        "urlBase": "",
        "username": arr_host,
        "password": arr_api_key,
    }

    # Attempt to inject category via schema name(s) if present.
    schema_names = {str(f.get("name") or "").lower() for f in fields_schema}

    category_aliases = [
        "category",
        "torrentcategory",
        "moviecategory",
        "tvcategory",
    ]

    # Prefer setting the canonical field name that actually exists in the schema
    for key in category_aliases:
        if key in schema_names:
            overrides[key] = effective_category

    # Some implementations gate category/tags behind a toggle
    for toggle in ["usecategory", "usetags"]:
        if toggle in schema_names:
            overrides[toggle] = True

    # Build fields using the schema + overrides
    fields = _build_fields_from_schema(schema, overrides)

    # Final guarantee: force-set category/toggles by walking the built fields
    # (covers schema case differences like 'Category' vs 'category').
    _set_field(fields, "useCategory", True)
    _set_field(fields, "useTags", True)

    # Try common category field names
    if not _set_field(fields, "category", effective_category):
        _set_field(fields, "torrentCategory", effective_category)
        _set_field(fields, "movieCategory", effective_category)
        _set_field(fields, "tvCategory", effective_category)

    desired = {
        "name": name,
        "enable": True,
        "protocol": "torrent",
        "priority": 1,
        "removeCompletedDownloads": True,
        "removeFailedDownloads": True,
        "implementation": impl,
        "implementationName": impl_name,
        "configContract": contract,
        "infoLink": info_link,
        "tags": [],
        "fields": fields,
    }

    return _upsert_managed_download_client(
        arr_host,
        arr_api_key,
        desired,
        provider="decypharr",
        managed_fields=set(overrides)
        | set(category_aliases)
        | {"useCategory", "useTags"},
        api_version=api_version,
        test_connection=test_before_save,
    )


def ensure_decypharr_sabnzbd_client(
    arr_host: str,
    arr_api_key: str,
    decypharr_port: int,
    api_token: str,
    service: str,
    name: str = "decypharr-usenet",
    category_map: Optional[dict] = None,
    category: Optional[str] = None,
    test_before_save: bool = False,
    api_version: str = "v3",
    url_base: str = "/sabnzbd",
) -> Tuple[bool, Optional[int]]:
    """Create or update a Sabnzbd client named `decypharr-usenet` that points to Decypharr."""

    def _set_field(fields_list, field_name: str, value) -> bool:
        for f in fields_list or []:
            if (f.get("name") or "").lower() == field_name.lower():
                f["value"] = value
                return True
        return False

    service = (service or "").lower()
    effective_category = (category or "").strip() or (category_map or {}).get(
        service, service
    )

    schema = _get_sab_schema(arr_host, arr_api_key, api_version=api_version)
    if not schema:
        raise RuntimeError("Could not fetch Sabnzbd schema from Arr")

    fields_schema = schema.get("fields") or []
    schema_names = {str(f.get("name") or "").lower() for f in fields_schema}

    overrides = {
        "host": "127.0.0.1",
        "port": int(decypharr_port),
        "useSsl": False,
        "urlBase": url_base,
        "apiKey": api_token,
    }

    for key, value in overrides.items():
        if key.lower() in schema_names:
            overrides[key] = value

    # Arr exposes SABnzbd categories through service-specific field names.
    # Keep the canonical spelling from the selected schema so the value is
    # included in both the request body and the ownership projection.
    category_aliases = ["category", "nzbCategory"]
    service_category = {
        "radarr": "movieCategory",
        "sonarr": "tvCategory",
        "lidarr": "musicCategory",
        "whisparr": "tvCategory",
    }.get(service)
    if service_category:
        category_aliases.append(service_category)
    for key in category_aliases:
        if key.lower() in schema_names:
            overrides[key] = effective_category

    fields = _build_fields_from_schema(schema, overrides)
    _set_field(fields, "category", effective_category)
    _set_field(fields, "nzbCategory", effective_category)

    desired = {
        "name": name,
        "enable": True,
        "protocol": "usenet",
        "priority": 1,
        "removeCompletedDownloads": True,
        "removeFailedDownloads": True,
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
        provider="altmount" if name == "altmount" else "decypharr",
        # Keep the complete historical alias projection even when the current
        # Arr schema advertises only one category field. Existing ownership
        # ledger records may contain the other aliases, and dropping them would
        # make an otherwise unchanged managed client fail ownership proof.
        managed_fields=set(overrides) | set(category_aliases),
        api_version=api_version,
        test_connection=test_before_save,
    )


class ManagedIntegrationConflict(RuntimeError):
    """A connection needs an explicit ownership/policy decision."""

    retryable = False


class ManagedIntegrationReadbackError(ManagedIntegrationConflict):
    """A saved client could not yet be verified."""

    retryable = True


_ARR_MASKED_SECRET = "********"
_ARR_SECRET_FIELDS = frozenset({"password", "apikey"})


def _download_client_fields(client):
    return {
        str(field.get("name") or "").lower(): field.get("value")
        for field in client.get("fields") or []
        if isinstance(field, dict)
    }


def _download_client_secret_names(managed_fields):
    return {str(name).lower() for name in managed_fields} & _ARR_SECRET_FIELDS


def download_client_owned_snapshot(client, managed_fields, *, masked=True):
    """The existing managed projection; opaque values never prove a credential."""
    values = _download_client_fields(client)
    secrets = _download_client_secret_names(managed_fields)
    return {
        "name": client.get("name"),
        "implementation": client.get("implementation"),
        "fields": {
            str(name).lower(): (
                _ARR_MASKED_SECRET
                if masked
                and str(name).lower() in secrets
                and values.get(str(name).lower())
                else values.get(str(name).lower())
            )
            for name in managed_fields
        },
    }


def _download_client_secret_fingerprints(values, names):
    return {name: fingerprint({name: values.get(name)}) for name in names}


def _download_client_ownership_proof(record, client, managed_fields, desired=None):
    if (
        not isinstance(record, dict)
        or not isinstance(client, dict)
        or client.get("id") is None
        or isinstance(client.get("id"), bool)
        or type(record.get("id")) is not type(client.get("id"))
        or record.get("id") != client.get("id")
    ):
        return None
    names = _download_client_secret_names(managed_fields)
    values = _download_client_fields(client)
    raw = download_client_owned_snapshot(client, managed_fields, masked=False)
    opaque = download_client_owned_snapshot(client, managed_fields)
    stored = record.get("fingerprint")
    per_field = record.get("secret_fingerprints")
    if per_field is not None:
        if (
            not isinstance(per_field, dict)
            or set(per_field) != names
            or any(
                not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                for value in per_field.values()
            )
            or stored != fingerprint(opaque)
        ):
            return None
        return (
            dict(per_field)
            if all(
                values.get(name) == _ARR_MASKED_SECRET
                or per_field[name] == fingerprint({name: values.get(name)})
                for name in names
            )
            else None
        )
    # An exact old raw snapshot proves visible credentials, including clears.
    if stored == fingerprint(raw) and all(
        values.get(name) != _ARR_MASKED_SECRET for name in names
    ):
        return _download_client_secret_fingerprints(values, names)
    desired_values = (
        _download_client_fields(desired) if isinstance(desired, dict) else {}
    )
    # Recover the original failed masked readback only by reproducing the exact
    # old raw digest. Never substitute a DIFFERENT visible current credential.
    reconstructed = dict(values)
    reconstructable = desired is not None
    if desired is not None:
        for name in names:
            if values.get(name) == _ARR_MASKED_SECRET:
                if (
                    name not in desired_values
                    or desired_values[name] == _ARR_MASKED_SECRET
                ):
                    reconstructable = False
                    break
                reconstructed[name] = desired_values[name]
        rebuilt = {
            **raw,
            "fields": {name: reconstructed.get(name) for name in raw["fields"]},
        }
        if reconstructable and stored == fingerprint(rebuilt):
            return _download_client_secret_fingerprints(reconstructed, names)
    if stored != fingerprint(opaque):
        return None
    aggregate = record.get("secret")
    if not isinstance(aggregate, str) or not re.fullmatch(r"[0-9a-f]{64}", aggregate):
        return None
    active = {name: value for name, value in values.items() if name in names}
    if (
        all(value != _ARR_MASKED_SECRET for value in active.values())
        and fingerprint(active) == aggregate
    ):
        return _download_client_secret_fingerprints(values, names)
    # The PR's single-secret aggregate is already that field's digest.
    if len(active) == 1:
        name = next(iter(active))
        proof = _download_client_secret_fingerprints(values, names)
        proof[name] = aggregate
        return (
            proof
            if values[name] == _ARR_MASKED_SECRET
            or proof[name] == fingerprint({name: values[name]})
            else None
        )
    if (
        reconstructable
        and fingerprint({name: reconstructed.get(name) for name in active}) == aggregate
    ):
        return _download_client_secret_fingerprints(reconstructed, names)
    desired_secrets = {
        name: value for name, value in desired_values.items() if name in names
    }
    if desired is not None and fingerprint(desired_secrets) == aggregate:
        proof = _download_client_secret_fingerprints(desired_values, names)
        return (
            proof
            if all(
                values.get(name) == _ARR_MASKED_SECRET
                or proof[name] == fingerprint({name: values.get(name)})
                for name in names
            )
            else None
        )
    if all(not value or value == _ARR_MASKED_SECRET for value in active.values()):
        return {
            name: (
                None
                if values.get(name) == _ARR_MASKED_SECRET
                else fingerprint({name: values.get(name)})
            )
            for name in names
        }
    return None


def download_client_ownership_matches(record, client, managed_fields, *, desired=None):
    """Read-only proof for generic/native readers; never adopt or write state."""
    return (
        _download_client_ownership_proof(record, client, managed_fields, desired)
        is not None
    )


def _upsert_managed_download_client(
    arr_host,
    arr_api_key,
    desired,
    *,
    provider,
    managed_fields,
    api_version="v3",
    test_connection=False,
    request_fn=None,
    aliases=(),
    config_manager=None,
):
    request = request_fn or _arr_req
    manager = config_manager or CONFIG_MANAGER
    if not arr_target_allowed(arr_host, manager):
        return False, None
    action = (
        "download_client_usenet"
        if desired.get("protocol") == "usenet"
        else "download_client_torrent"
    )

    def outcome(**kwargs):
        return emit_action(
            arr_action_result(provider, action, arr_host, manager, **kwargs)
        )

    fields_map = _download_client_fields
    managed_secrets = _download_client_secret_names(managed_fields)
    desired_secret = fingerprint(
        {
            name: value
            for name, value in fields_map(desired).items()
            if name in managed_secrets
        }
    )

    url = _arr_url(arr_host, api_version, "downloadclient")
    try:
        if any(
            value == _ARR_MASKED_SECRET
            for name, value in fields_map(desired).items()
            if name in managed_secrets
        ):
            outcome(
                execution="waiting_input",
                detail="Replace the Arr masked placeholder with the actual configured credential before retrying.",
            )
            raise ManagedIntegrationConflict(
                "A masked placeholder cannot be used as the desired credential"
            )
        existing = request(url, arr_api_key, "GET")
        if not isinstance(existing, list):
            raise ValueError("Unexpected download client response")
        names = {str(desired["name"]).lower(), *(str(name).lower() for name in aliases)}
        desired_endpoint = fields_map(desired)
        for item in existing:
            current_endpoint = fields_map(item)
            if (
                str(item.get("name") or "").lower() not in names
                and item.get("implementation") == desired.get("implementation")
                and current_endpoint.get("host") == desired_endpoint.get("host")
                and current_endpoint.get("port") == desired_endpoint.get("port")
            ):
                outcome(
                    execution="waiting_input",
                    detail="A user-named download client already uses this endpoint; it was preserved. Choose which connection should be used.",
                )
                raise ManagedIntegrationConflict(
                    "An existing connection already uses this endpoint"
                )
        matches = [
            item for item in existing if str(item.get("name") or "").lower() in names
        ]
        if len(matches) > 1:
            outcome(
                execution="waiting_input",
                detail="Multiple download clients match this connection. Choose which connection DUMB may manage.",
            )
            raise ManagedIntegrationConflict(
                "Download client ownership needs confirmation"
            )
        ledger_path = arr_ownership_path(arr_host, manager)
        records = read_ownership(ledger_path)
        owner_key = f"{provider}.{desired.get('protocol')}"
        owned = records.get(owner_key, {})
        if not isinstance(owned, dict):
            outcome(
                execution="waiting_input",
                detail="Saved download client ownership metadata requires review; existing settings and records were preserved.",
            )
            raise ManagedIntegrationConflict(
                "Download client ownership metadata needs confirmation"
            )
        match = matches[0] if matches else None

        def owned_fields_snapshot(client):
            return download_client_owned_snapshot(client, managed_fields)

        proof = (
            _download_client_ownership_proof(owned, match, managed_fields, desired)
            if match
            else {}
        )
        if match and (proof is None or any(value is None for value in proof.values())):
            outcome(
                execution="waiting_input",
                detail="An existing download client is unowned or was edited outside DUMB. Preserve it or explicitly adopt it before retrying.",
            )
            raise ManagedIntegrationConflict(
                "Existing download client ownership needs confirmation"
            )
        if match and match.get("enable") is False:
            outcome(
                execution="waiting_input",
                detail="The DUMB-managed download client was disabled. Enable it in the Arr application when ready.",
            )
            return False, match.get("id")
        payload = dict(desired) if match is None else dict(match)
        managed = {str(name).lower() for name in managed_fields}
        desired_fields = fields_map(desired)
        secret_changes = {
            name
            for name in managed_secrets & desired_fields.keys()
            if proof.get(name) != fingerprint({name: desired_fields[name]})
        }
        if match:
            fields = [dict(field) for field in match.get("fields") or []]
            found = set()
            for field in fields:
                name = str(field.get("name") or "").lower()
                if name in managed and name in desired_fields:
                    # Preserve Arr's opaque unchanged value on unrelated writes.
                    # Only a proven DUMB credential rotation sends a new secret.
                    if not (
                        name in managed_secrets
                        and field.get("value") == _ARR_MASKED_SECRET
                        and name not in secret_changes
                    ):
                        field["value"] = desired_fields[name]
                    found.add(name)
            fields.extend(
                dict(field)
                for field in desired.get("fields") or []
                if str(field.get("name") or "").lower() in managed - found
            )
            payload["fields"] = fields
        changed = match is None or payload != match or bool(secret_changes)
        secret_fingerprints = {
            name: (
                fingerprint({name: desired_fields[name]})
                if name in desired_fields
                else proof.get(name, fingerprint({name: fields_map(payload).get(name)}))
            )
            for name in managed_secrets
        }
        client_id = match.get("id") if match else None
        if changed:
            saved = request(
                f"{url}/{client_id}" if match else url,
                arr_api_key,
                "PUT" if match else "POST",
                payload,
            )
            if not match:
                client_id = saved.get("id") if isinstance(saved, dict) else None
        if client_id is None:
            raise ValueError("Application did not return a download client ID")
        # Reserve the exact expected state before readback. A temporary GET
        # failure after successful POST/PUT must not orphan our own connection.
        records[owner_key] = {
            **owned,
            "id": client_id,
            "fingerprint": fingerprint(owned_fields_snapshot(payload)),
            "secret": desired_secret,
            "secret_fingerprints": secret_fingerprints,
        }
        write_ownership(ledger_path, records)
        saved = request(f"{url}/{client_id}", arr_api_key, "GET")
        saved_fields = fields_map(saved) if isinstance(saved, dict) else {}
        if not isinstance(saved, dict) or any(
            saved_fields.get(name) != value
            for name, value in desired_fields.items()
            if name in managed
            and not (
                name in managed_secrets
                and value
                and saved_fields.get(name) == _ARR_MASKED_SECRET
            )
        ):
            outcome(
                execution="failed",
                verification="failed",
                detail="Download client configuration did not match its readback.",
                retryable=True,
            )
            raise ManagedIntegrationReadbackError("Download client readback failed")
        records[owner_key] = {
            **owned,
            "id": client_id,
            "fingerprint": fingerprint(owned_fields_snapshot(saved)),
            "secret": desired_secret,
            "secret_fingerprints": secret_fingerprints,
        }
        write_ownership(ledger_path, records)
        outcome(
            execution="applied" if changed else "already_present",
            verification="passed",
            changed=changed,
            detail="Download client settings were read back. End-to-end downloading is not tested.",
        )
        if test_connection:
            result = request(f"{url}/test", arr_api_key, "POST", saved)
            passed = _arr_test_passed(result)
            emit_action(
                arr_action_result(
                    provider,
                    action + "_connection",
                    arr_host,
                    manager,
                    execution="applied" if passed else "failed",
                    verification="passed" if passed else "failed",
                    detail=(
                        "The Arr application accepted the connection test."
                        if passed
                        else "The Arr application rejected the connection test; check the application's connection settings."
                    ),
                    retryable=not passed,
                )
            )
        return changed, client_id
    except ManagedIntegrationConflict:
        raise
    except Exception as exc:
        outcome(**request_failure(exc))
        raise


def _wait_for_arr(
    host: str,
    token: str,
    timeout_s: int = 60,
    interval_s: float = 2.0,
    api_version: str = "v3",
    provider: str = "decypharr",
) -> bool:
    if not arr_target_allowed(host, CONFIG_MANAGER):
        return False
    if not (host and token):
        emit_action(
            arr_action_result(
                provider,
                "readiness",
                host,
                CONFIG_MANAGER,
                execution="waiting_dependency",
                detail="Waiting for the Arr API key.",
                retryable=True,
            )
        )
        if provider == "decypharr":
            _schedule_decypharr_retry()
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
    if provider == "decypharr":
        _schedule_decypharr_retry()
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
                    _schedule_decypharr_retry()
                return result
        except Exception as exc:
            last_err = exc
            if not request_failure(exc)["retryable"] or index == count - 1:
                raise
        time.sleep(delay)
        delay *= backoff
    raise last_err if last_err else RuntimeError("retry failed")


def _wait_for_decypharr(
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
        except Exception:
            time.sleep(interval_s)
    return False


_DECYPHARR_RETRY = BoundedIntegrationRetry()


def _schedule_decypharr_retry(delay_s: int = 15) -> bool:
    emit_action(
        ActionResult(
            action_id="decypharr.readiness",
            service_key="decypharr",
            action="readiness",
            execution="waiting_dependency",
            detail="Setup is waiting for application readiness; automatic retries are bounded.",
            retryable=True,
        )
    )
    return _DECYPHARR_RETRY.schedule(
        patch_decypharr_config, _shutdown_requested, delay_s=delay_s
    )


def _shutdown_requested() -> bool:
    try:
        from utils.dependencies import get_process_handler

        handler = get_process_handler()
    except Exception:
        return False
    return bool(getattr(handler, "shutting_down", False))


_CURRENT_DECYPHARR_CONFIG_MIN_VERSION = (2, 0, 0)


def _decypharr_version_tuple(value: str | None) -> tuple[int, ...] | None:
    text = str(value or "").strip()
    if not text:
        return None
    parts = re.findall(r"\d+", text.lstrip("vV"))
    if not parts:
        return None
    return tuple(int(part) for part in parts)


def _uses_current_decypharr_config_schema(
    config_data: dict, decypharr_config: dict
) -> tuple[bool, str]:
    """Resolve the schema from the installed/configured Decypharr source."""

    if isinstance(config_data.get("mount"), dict):
        return True, "existing mount block"

    if (
        decypharr_config.get("branch_enabled")
        or str(decypharr_config.get("commit_sha") or "").strip()
    ):
        return True, "source build"

    candidates: list[tuple[str, str]] = []
    if decypharr_config.get("release_version_enabled"):
        candidates.append(
            ("configured release", decypharr_config.get("release_version") or "")
        )

    config_dir = decypharr_config.get("config_dir") or "/decypharr"
    marker_path = os.path.join(config_dir, "version.txt")
    try:
        with open(marker_path, "r", encoding="utf-8") as handle:
            candidates.append(("installed version", handle.read().strip()))
    except OSError:
        pass

    for source, candidate in candidates:
        parsed = _decypharr_version_tuple(candidate)
        if parsed is None:
            continue
        return parsed >= _CURRENT_DECYPHARR_CONFIG_MIN_VERSION, f"{source} {candidate}"

    try:
        repo_owner = decypharr_config.get("repo_owner", "sirrobot01")
        repo_name = decypharr_config.get("repo_name", "decypharr")
        supported, latest_release, _ = Versions().is_latest_release_gt(
            repo_owner, repo_name, "v2.0.0"
        )
        if latest_release:
            return supported, f"latest release {latest_release}"
    except Exception as error:
        logger.debug("Decypharr release schema check failed: %s", error)

    # Existing legacy installations without a trustworthy version marker stay
    # on the compatibility layout. Fresh installs write version.txt first.
    return False, "legacy fallback"


# ---------------------------------------------------------------------------
# Main patch entrypoint
# ---------------------------------------------------------------------------


def patch_decypharr_config(
    *, create_if_missing=False, configure_integrations=True, result_collector=None
):
    with capture_integration_results(result_collector) as outcomes:
        result = _patch_decypharr_config(
            create_if_missing=create_if_missing,
            configure_integrations=configure_integrations,
        )
    if configure_integrations:
        reset_retry_after_success(_DECYPHARR_RETRY, result, outcomes)
    return result


def _patch_decypharr_config(
    *, create_if_missing: bool = False, configure_integrations: bool = True
):
    if _shutdown_requested():
        return False, "Shutdown requested"
    config_path = CONFIG_MANAGER.get("decypharr", {}).get(
        "config_file", "/decypharr/config.json"
    )

    if not os.path.exists(config_path):
        if create_if_missing:
            if os.path.lexists(config_path):
                return False, "Config path exists but is not a regular file."
            atomic_write_private_text(config_path, "{}\n")
            logger.info(
                "Created Decypharr config scaffold at %s before first start",
                config_path,
            )
        else:
            logger.warning(f"Decypharr config file not found at {config_path}")
            return False, "Config file not found, skipping patching."

    if not os.path.isfile(config_path) or os.path.islink(config_path):
        logger.warning("Decypharr config path is not a regular file: %s", config_path)
        return False, "Config path must be a regular file."

    try:
        with open(config_path, "r") as file:
            config_data = json.load(file)

        updated = False
        decypharr_config = CONFIG_MANAGER.get("decypharr", {})
        desired_log_level = decypharr_config.get("log_level") or "INFO"
        desired_port = str(decypharr_config.get("port", 8282))
        user_id = CONFIG_MANAGER.get("puid")
        group_id = CONFIG_MANAGER.get("pgid")
        current_schema, schema_source = _uses_current_decypharr_config_schema(
            config_data, decypharr_config
        )
        mount_type = (decypharr_config.get("mount_type") or "").strip().lower()
        if current_schema and not mount_type:
            mount_type = "dfs"
        if not mount_type and not current_schema:
            # Legacy default when mount_type is unset
            mount_type = "rclone"
        mount_path = (
            decypharr_config.get("mount_path") or "/mnt/debrid/decypharr"
        ).strip()
        logger.info(
            "Decypharr config patch: path=%s schema=%s source=%s mount_type=%s mount_path=%s",
            config_path,
            "current" if current_schema else "legacy",
            schema_source,
            mount_type or "(empty)",
            mount_path,
        )

        # Embedded rclone toggle + api_keys map (provider -> api_key)
        use_embedded = mount_type == "rclone"
        api_keys_map = {
            (k or "").strip().lower(): (v or "").strip()
            for k, v in (decypharr_config.get("api_keys") or {}).items()
            if (k or "").strip() and (v or "").strip()
        }

        # Default embedded rclone block (merged with any existing)
        default_embedded_rclone = {
            "enabled": True,
            "mount_path": mount_path,
            "vfs_cache_mode": "off",
            "vfs_cache_max_age": "1h",
            "vfs_cache_poll_interval": "1m",
            "vfs_read_chunk_size": "128M",
            "vfs_read_chunk_size_limit": "off",
            "vfs_read_ahead": "128k",
            "uid": user_id,
            "gid": group_id,
            "attr_timeout": "1s",
            "dir_cache_time": "5m",
        }

        def _merged_embedded_rclone(existing_mount_rclone=None):
            """
            Build embedded rclone defaults with compatibility layering:
            defaults <- legacy top-level rclone <- feature mount.rclone.
            Feature mount.rclone is authoritative so user UI edits persist.
            """
            legacy_rclone = (
                config_data.get("rclone", {})
                if isinstance(config_data.get("rclone"), dict)
                else {}
            )
            mount_rclone = (
                existing_mount_rclone if isinstance(existing_mount_rclone, dict) else {}
            )
            return {**default_embedded_rclone, **legacy_rclone, **mount_rclone}

        def _merged_dfs_settings(existing_mount_dfs=None):
            """
            Preserve Decypharr-managed DFS settings and only backfill the small set
            of fields DUMB must ensure for ownership/basic startup compatibility.
            """
            dfs_defaults = {
                "cache_dir": "/cache",
                "allow_other": True,
                "default_permissions": True,
            }
            if user_id is not None:
                dfs_defaults["uid"] = int(user_id)
            if group_id is not None:
                dfs_defaults["gid"] = int(group_id)

            cfg_dfs = (
                decypharr_config.get("dfs", {})
                if isinstance(decypharr_config.get("dfs"), dict)
                else {}
            )
            mount_dfs = (
                existing_mount_dfs if isinstance(existing_mount_dfs, dict) else {}
            )
            return {**dfs_defaults, **cfg_dfs, **mount_dfs}

        # Discover rclone instances (legacy path for NON-embedded mode)
        rclone_instances = (CONFIG_MANAGER.get("rclone") or {}).get(
            "instances", {}
        ) or {}
        debrid_instances = [
            inst
            for inst in rclone_instances.values()
            if inst.get("enabled") and has_core_service(inst, "decypharr")
        ]
        usenet_instance = next(
            (
                inst
                for inst in rclone_instances.values()
                if (inst.get("key_type") or "").lower() == "usenet"
            ),
            None,
        )

        # Helper: extract RC URL from an rclone instance
        def _safe_extract_rc_url(inst, fallback):
            try:
                return extract_rc_url(inst) or fallback
            except Exception:
                return fallback

        usenet_rc_url = _safe_extract_rc_url(usenet_instance, "http://127.0.0.1:5573")

        # Basic fields
        if (config_data.get("log_level") or "").lower() != desired_log_level.lower():
            config_data["log_level"] = desired_log_level.lower()
            logger.info(f"Decypharr log level set to {desired_log_level}")
            updated = True

        if str(config_data.get("port")) != desired_port:
            config_data["port"] = desired_port
            logger.info(f"Decypharr port set to {desired_port}")
            updated = True

        # Legacy-style top-level rclone block (stable/non-feature configs only).
        # Feature configs should use mount.rclone and avoid rewriting top-level rclone.
        if use_embedded and not current_schema:
            embedded_rc = config_data.get("rclone", {})
            merged_rc = {**default_embedded_rclone, **(embedded_rc or {})}
            if embedded_rc != merged_rc:
                config_data["rclone"] = merged_rc
                logger.info(
                    "Ensured default embedded rclone settings in Decypharr config"
                )
                updated = True

        # Feature mount config (DFS / rclone / external)
        if current_schema:
            if "mount" in config_data:
                logger.info(
                    "Decypharr config patch: mount key present (type=%s keys=%s)",
                    type(config_data.get("mount")).__name__,
                    list((config_data.get("mount") or {}).keys()),
                )
            else:
                logger.info("Decypharr config patch: mount key missing in config")
            mount_block = config_data.get("mount") or {}
            desired_type = mount_type or (mount_block.get("type") or "dfs")
            desired_mount_path = mount_path
            if mount_block.get("type") != desired_type:
                mount_block["type"] = desired_type
                updated = True
            if mount_block.get("mount_path") != desired_mount_path:
                mount_block["mount_path"] = desired_mount_path
                updated = True
            if desired_type == "rclone":
                merged_rc = _merged_embedded_rclone(mount_block.get("rclone"))
                if mount_block.get("rclone") != merged_rc:
                    mount_block["rclone"] = merged_rc
                    updated = True
            elif desired_type == "dfs":
                merged_dfs = _merged_dfs_settings(mount_block.get("dfs"))
                if mount_block.get("dfs") != merged_dfs:
                    mount_block["dfs"] = merged_dfs
                    updated = True
            elif desired_type == "external_rclone":
                rc_inst = debrid_instances[0] if debrid_instances else None
                rc_url = _safe_extract_rc_url(rc_inst, "http://127.0.0.1:5572")
                external_rc = mount_block.get("external_rclone") or {}
                desired_external = {
                    "rc_url": rc_url,
                    "rc_username": external_rc.get("rc_username", ""),
                    "rc_password": external_rc.get("rc_password", ""),
                }
                if external_rc != desired_external:
                    mount_block["external_rclone"] = desired_external
                    updated = True
            config_data["mount"] = mount_block
            if not config_data.get("download_folder"):
                config_data["download_folder"] = "/mnt/debrid/decypharr_downloads"
                updated = True
        elif mount_type == "external_rclone":
            rc_inst = debrid_instances[0] if debrid_instances else None
            rc_url = _safe_extract_rc_url(rc_inst, "http://127.0.0.1:5572")
            mount_block = config_data.get("mount") or {}
            if mount_block.get("type") != "external_rclone":
                mount_block["type"] = "external_rclone"
                updated = True
            if mount_block.get("mount_path") != mount_path:
                mount_block["mount_path"] = mount_path
                updated = True
            external_rc = mount_block.get("external_rclone") or {}
            desired_external = {
                "rc_url": rc_url,
                "rc_username": external_rc.get("rc_username", ""),
                "rc_password": external_rc.get("rc_password", ""),
            }
            if external_rc != desired_external:
                mount_block["external_rclone"] = desired_external
                updated = True
            config_data["mount"] = mount_block
            if config_data.get("download_folder") != "/mnt/debrid/decypharr_downloads":
                config_data["download_folder"] = "/mnt/debrid/decypharr_downloads"
                updated = True
        elif mount_type == "dfs":
            mount_block = config_data.get("mount") or {}
            if mount_block.get("type") != "dfs":
                mount_block["type"] = "dfs"
                updated = True
            if mount_block.get("mount_path") != mount_path:
                mount_block["mount_path"] = mount_path
                updated = True
            merged_dfs = _merged_dfs_settings(mount_block.get("dfs"))
            if mount_block.get("dfs") != merged_dfs:
                mount_block["dfs"] = merged_dfs
                updated = True
            config_data["mount"] = mount_block
            if config_data.get("download_folder") != "/mnt/debrid/decypharr_downloads":
                config_data["download_folder"] = "/mnt/debrid/decypharr_downloads"
                updated = True

        # Bootstrap defaults if config is minimal
        if "debrids" not in config_data and "usenet" not in config_data:
            logger.info(
                "Default Decypharr config detected. Patching extended settings..."
            )

            if current_schema:
                config_data["debrids"] = []
                for name_lc, api_key in api_keys_map.items():
                    config_data["debrids"].append(
                        {
                            "provider": name_lc,
                            "name": name_lc,
                            "api_key": api_key,
                            "download_api_keys": [api_key],
                            **_debrid_api_defaults(
                                name_lc, current_schema=current_schema
                            ),
                            "download_links_refresh_interval": "5m",
                            "workers": 4000,
                            "auto_expire_links_after": "3d",
                        }
                    )

                # The feature mount was already prepared above. Rebuilding it
                # here discards external RC settings and custom mount options
                # before the first serialization.
                config_data["download_folder"] = "/mnt/debrid/decypharr_downloads"
            else:
                # Legacy (non-beta) defaults
                config_data["debrids"] = []

                if use_embedded:
                    for name_lc, api_key in api_keys_map.items():
                        config_data["debrids"].append(
                            {
                                "name": name_lc,
                                "api_key": api_key,
                                "download_api_keys": [api_key],
                                **_debrid_api_defaults(
                                    name_lc, current_schema=current_schema
                                ),
                                "use_webdav": True,
                                "download_links_refresh_interval": "40m",
                                "workers": 50,
                                "auto_expire_links_after": "3d",
                                "folder_naming": "original_no_ext",
                                "rc_url": "",  # embedded rclone -> no external RC needed
                            }
                        )
                else:
                    rc_inst = debrid_instances[0] if debrid_instances else None
                    for name_lc, api_key in api_keys_map.items():
                        config_data["debrids"].append(
                            {
                                "provider": name_lc,
                                "name": name_lc,
                                "api_key": api_key,
                                "download_api_keys": [api_key] if api_key else [],
                                **_debrid_api_defaults(
                                    name_lc, current_schema=current_schema
                                ),
                                "download_links_refresh_interval": "40m",
                                "workers": 50,
                                "auto_expire_links_after": "3d",
                            }
                        )

                config_data["qbittorrent"] = {
                    "download_folder": "/mnt/debrid/decypharr_downloads"
                }
                config_data["sabnzbd"] = {
                    "download_folder": "/mnt/debrid/decypharr_downloads"
                }
            updated = True

        # Feature mode: synchronize/merge debrids[] from api_keys_map (idempotent)
        if current_schema:
            if not isinstance(config_data.get("debrids"), list):
                config_data["debrids"] = []

            existing = {
                _debrid_key(d): d for d in config_data["debrids"] if isinstance(d, dict)
            }

            changed = False
            for name_lc, api_key in api_keys_map.items():
                d = existing.get(name_lc)
                if not d:
                    d = {
                        "provider": name_lc,
                        "name": name_lc,
                        "api_key": api_key,
                        "download_api_keys": [api_key],
                        **_debrid_api_defaults(name_lc, current_schema=current_schema),
                        "download_links_refresh_interval": "5m",
                        "workers": 4000,
                        "auto_expire_links_after": "3d",
                    }
                    config_data["debrids"].append(d)
                    existing[name_lc] = d
                    changed = True
                else:
                    if d.get("provider") != name_lc:
                        d["provider"] = name_lc
                        changed = True
                    if d.get("name") != name_lc:
                        d["name"] = name_lc
                        changed = True
                    if d.get("api_key") != api_key:
                        d["api_key"] = api_key
                        changed = True
                    dl_keys = set(d.get("download_api_keys") or [])
                    if api_key and api_key not in dl_keys:
                        dl_keys.add(api_key)
                        d["download_api_keys"] = list(dl_keys)
                        changed = True
                    if _backfill_debrid_api_defaults(
                        d, name_lc, current_schema=current_schema
                    ):
                        changed = True
                    if not d.get("download_links_refresh_interval"):
                        d["download_links_refresh_interval"] = "5m"
                        changed = True
                    if not d.get("workers"):
                        d["workers"] = 4000
                        changed = True
                    if not d.get("auto_expire_links_after"):
                        d["auto_expire_links_after"] = "3d"
                        changed = True

            if changed:
                logger.info("Synchronized Decypharr debrids from feature api_keys map")
                updated = True

        # Embedded mode: synchronize/merge debrids[] from api_keys_map (idempotent)
        elif use_embedded:
            if not isinstance(config_data.get("debrids"), list):
                config_data["debrids"] = []

            existing = {
                _debrid_key(d): d for d in config_data["debrids"] if isinstance(d, dict)
            }

            changed = False
            for name_lc, api_key in api_keys_map.items():
                d = existing.get(name_lc)
                if not d:
                    d = {
                        "provider": name_lc,
                        "name": name_lc,
                        "api_key": api_key,
                        "download_api_keys": [api_key],
                        **_debrid_api_defaults(name_lc, current_schema=current_schema),
                        "use_webdav": True,
                        "download_links_refresh_interval": "40m",
                        "workers": 50,
                        "auto_expire_links_after": "3d",
                        "folder_naming": "original_no_ext",
                        "rc_url": "",
                    }
                    config_data["debrids"].append(d)
                    existing[name_lc] = d
                    changed = True
                else:
                    if d.get("provider") != name_lc:
                        d["provider"] = name_lc
                        changed = True
                    if d.get("api_key") != api_key:
                        d["api_key"] = api_key
                        changed = True
                    dl_keys = set(d.get("download_api_keys") or [])
                    if api_key not in dl_keys:
                        dl_keys.add(api_key)
                        d["download_api_keys"] = list(dl_keys)
                        changed = True
                    # Existing legacy entries historically rely on upstream
                    # defaults. Only fill TorBox's missing API controls here.
                    if name_lc == "torbox" and _backfill_debrid_api_defaults(
                        d, name_lc, current_schema=False
                    ):
                        changed = True
                    if d.get("use_webdav") is not True:
                        d["use_webdav"] = True
                        changed = True
                    if d.get("rc_url") != "http://127.0.0.1:5572":
                        d["rc_url"] = "http://127.0.0.1:5572"
                        changed = True

            if changed:
                logger.info("Synchronized Decypharr debrids from embedded api_keys map")
                updated = True

        # Legacy external-rclone mode: synchronize/merge debrids[] from api_keys_map
        elif mount_type == "external_rclone":
            if not isinstance(config_data.get("debrids"), list):
                config_data["debrids"] = []

            existing = {
                _debrid_key(d): d for d in config_data["debrids"] if isinstance(d, dict)
            }

            changed = False
            for name_lc, api_key in api_keys_map.items():
                d = existing.get(name_lc)
                if not d:
                    d = {
                        "provider": name_lc,
                        "name": name_lc,
                        "api_key": api_key,
                        "download_api_keys": [api_key] if api_key else [],
                        **_debrid_api_defaults(name_lc, current_schema=current_schema),
                        "download_links_refresh_interval": "40m",
                        "workers": 50,
                        "auto_expire_links_after": "3d",
                    }
                    config_data["debrids"].append(d)
                    existing[name_lc] = d
                    changed = True
                else:
                    if d.get("provider") != name_lc:
                        d["provider"] = name_lc
                        changed = True
                    if d.get("name") != name_lc:
                        d["name"] = name_lc
                        changed = True
                    if d.get("api_key") != api_key:
                        d["api_key"] = api_key
                        changed = True
                    dl_keys = set(d.get("download_api_keys") or [])
                    if api_key and api_key not in dl_keys:
                        dl_keys.add(api_key)
                        d["download_api_keys"] = list(dl_keys)
                        changed = True
                    if _backfill_debrid_api_defaults(
                        d, name_lc, current_schema=current_schema
                    ):
                        changed = True
                    if not d.get("download_links_refresh_interval"):
                        d["download_links_refresh_interval"] = "40m"
                        changed = True
                    if not d.get("workers"):
                        d["workers"] = 50
                        changed = True
                    if not d.get("auto_expire_links_after"):
                        d["auto_expire_links_after"] = "3d"
                        changed = True

            if changed:
                logger.info(
                    "Synchronized Decypharr debrids from external_rclone api_keys map"
                )
                updated = True

            desired_download_folder = "/mnt/debrid/decypharr_downloads"
            if config_data.get("download_folder") != desired_download_folder:
                config_data["download_folder"] = desired_download_folder
                updated = True
            qbittorrent_cfg = config_data.get("qbittorrent")
            if not isinstance(qbittorrent_cfg, dict):
                qbittorrent_cfg = {}
                config_data["qbittorrent"] = qbittorrent_cfg
            if qbittorrent_cfg.get("download_folder") != desired_download_folder:
                qbittorrent_cfg["download_folder"] = desired_download_folder
                updated = True
            sabnzbd_cfg = config_data.get("sabnzbd")
            if not isinstance(sabnzbd_cfg, dict):
                sabnzbd_cfg = {}
                config_data["sabnzbd"] = sabnzbd_cfg
            if sabnzbd_cfg.get("download_folder") != desired_download_folder:
                sabnzbd_cfg["download_folder"] = desired_download_folder
                updated = True

        # ---- Build/Sync arrs from CONFIG_MANAGER (sonarr/radarr) ----
        desired_arrs = []
        try:
            desired_arrs = _collect_arr_entries(
                decypharr_config, config_data.get("arrs") or []
            )
            merged_arrs = _merge_decypharr_arrs(
                config_data.get("arrs") or [], desired_arrs
            )
            if config_data.get("arrs", []) != merged_arrs:
                config_data["arrs"] = merged_arrs
                logger.info("Synchronized DUMB-managed Arr registrations.")
                updated = True
        except Exception as e:
            logger.warning(f"Failed to synchronize arrs: {e}")

        # ---- Ensure Arr root folders (combined symlinks) ----
        root_paths = []
        try:
            arrs = [
                entry
                for entry in (desired_arrs or [])
                if arr_target_allowed(entry.get("host"), CONFIG_MANAGER)
            ]
            if not configure_integrations:
                arrs = []
            for entry in arrs:
                name_label = entry.get("name") or ""
                svc, _, instance_name = name_label.partition(":")
                svc = svc.strip().lower()
                instance_name = instance_name.strip()
                core_services = _instance_core_services(svc, instance_name)
                use_combined = _uses_combined_root(core_services)
                base_root = (
                    "/mnt/debrid/combined_symlinks"
                    if use_combined
                    else "/mnt/debrid/decypharr_symlinks"
                )
                logger.info(
                    "Arr rootfolder base for %s:%s set to %s (combined=%s)",
                    svc,
                    instance_name or "default",
                    base_root,
                    use_combined,
                )
                instance_slug = _slugify_category(
                    f"{svc}-{instance_name}"
                ) or _slugify_category(svc)
                root_path = f"{base_root}/{instance_slug}"
                root_paths.append(root_path)
                try:
                    directory_result = ensure_media_directory(
                        root_path, user_id, group_id
                    )
                    if directory_result["ownership_mismatch"]:
                        emit_action(
                            arr_action_result(
                                "decypharr",
                                "root_directory_ownership",
                                entry.get("host"),
                                CONFIG_MANAGER,
                                execution="waiting_input",
                                detail="An existing media root has different ownership or is a symlink. Review it manually; existing files and permissions were preserved.",
                            )
                        )
                except OSError:
                    emit_action(
                        arr_action_result(
                            "decypharr",
                            "root_directory_ownership",
                            entry.get("host"),
                            CONFIG_MANAGER,
                            execution="failed",
                            detail="The media root could not be created or inspected. Check the configured storage path.",
                            retryable=True,
                        )
                    )
                host = entry.get("host")
                token = entry.get("token")
                api_version = "v1" if svc == "lidarr" else "v3"
                if not _wait_for_arr(
                    host, token, timeout_s=60, interval_s=2.0, api_version=api_version
                ):
                    logger.warning(
                        f"Arr not up yet, skipping rootfolder ensure for {host}"
                    )
                    continue
                try:
                    if svc == "sportarr":
                        from utils.sportarr_settings import provision

                        emit_action(
                            provision(
                                CONFIG_MANAGER, host, token, "decypharr", root=root_path
                            )
                        )
                    elif svc in ("radarr", "sonarr", "lidarr", "whisparr"):
                        _with_retries(
                            _ensure_arr_permissions,
                            host,
                            token,
                            attempts=3,
                            api_version=api_version,
                        )
                        _with_retries(
                            _ensure_arr_rootfolder,
                            host,
                            token,
                            root_path,
                            attempts=3,
                            api_version=api_version,
                        )
                except Exception as e:
                    logger.warning(
                        f"Rootfolder ensure failed after retries for {host}: {e}"
                    )
        except Exception as e:
            logger.warning(f"Failed to ensure Arr root folders: {e}")

        # ---- Ensure download client 'decypharr' on each Arr ----
        try:
            arrs = [
                entry
                for entry in (desired_arrs or [])
                if arr_target_allowed(entry.get("host"), CONFIG_MANAGER)
            ]
            if not configure_integrations:
                arrs = []
            decypharr_port = int(decypharr_config.get("port", 8282))
            usenet_enabled = _has_usenet_providers(config_data)
            api_token = _read_decypharr_api_token(
                decypharr_config.get("config_dir", "/decypharr")
            )
            if arrs and not _wait_for_decypharr(
                "127.0.0.1", decypharr_port, timeout_s=10, interval_s=1.0
            ):
                logger.warning(
                    "Decypharr backend not reachable on %s:%s; skipping download client setup.",
                    "127.0.0.1",
                    decypharr_port,
                )
                _schedule_decypharr_retry()
            else:
                for entry in arrs:
                    svc = (entry.get("name") or "").split(":", 1)[0].lower()
                    host = entry.get("host")
                    token = entry.get("token")
                    api_version = "v1" if svc == "lidarr" else "v3"
                    if not _wait_for_arr(
                        host,
                        token,
                        timeout_s=60,
                        interval_s=2.0,
                        api_version=api_version,
                    ):
                        logger.warning(
                            f"Arr not up yet, skipping download client ensure for {host}"
                        )
                        continue
                    try:
                        if svc == "sportarr":
                            from utils.sportarr_settings import provision

                            outcome = emit_action(
                                provision(
                                    CONFIG_MANAGER,
                                    host,
                                    token,
                                    "decypharr",
                                    port=decypharr_port,
                                    category=entry["name"],
                                    usenet=usenet_enabled,
                                    api_key=api_token,
                                    url_base=str(config_data.get("url_base") or ""),
                                )
                            )
                            if outcome.retryable:
                                _schedule_decypharr_retry()
                            continue
                        _with_retries(
                            ensure_decypharr_download_client,
                            arr_host=host,
                            arr_api_key=token,
                            decypharr_port=decypharr_port,
                            service=svc,
                            name="decypharr",
                            category=entry.get("name"),
                            category_map={
                                "radarr": "radarr",
                                "sonarr": "sonarr",
                                "lidarr": "lidarr",
                                "whisparr": "whisparr",
                            },
                            test_before_save=False,
                            api_version=api_version,
                            attempts=3,
                        )
                        if usenet_enabled:
                            if not api_token:
                                logger.warning(
                                    "Decypharr API token missing; skipping Sabnzbd client for %s",
                                    host,
                                )
                            else:
                                _with_retries(
                                    ensure_decypharr_sabnzbd_client,
                                    arr_host=host,
                                    arr_api_key=token,
                                    decypharr_port=decypharr_port,
                                    api_token=api_token,
                                    service=svc,
                                    name="decypharr-usenet",
                                    url_base=str(
                                        config_data.get("url_base") or ""
                                    ).rstrip("/")
                                    + "/sabnzbd",
                                    category=entry.get("name"),
                                    category_map={
                                        "radarr": "radarr",
                                        "sonarr": "sonarr",
                                        "lidarr": "lidarr",
                                        "whisparr": "whisparr",
                                    },
                                    test_before_save=False,
                                    api_version=api_version,
                                    attempts=3,
                                )
                    except Exception as e:
                        logger.warning(
                            f"Download client ensure failed after retries for {host}: {e}"
                        )
        except Exception as e:
            logger.warning(f"Failed to ensure Decypharr download client on Arr: {e}")

        # ----- Build final_config (ordered) -----
        final_config = OrderedDict()
        final_config["url_base"] = config_data.get("url_base", "/")
        final_config["port"] = config_data.get("port", "8282")
        final_config["log_level"] = config_data.get("log_level", "INFO")

        if current_schema:
            # Ensure a mount block is always present for feature configs
            mount_block = config_data.get("mount") or {}
            if not mount_block:
                mount_block = {
                    "type": mount_type or "dfs",
                    "mount_path": mount_path,
                }
                if mount_block["type"] == "rclone":
                    merged_rc = _merged_embedded_rclone()
                    mount_block["rclone"] = merged_rc
                elif mount_block["type"] == "dfs":
                    mount_block["dfs"] = _merged_dfs_settings()
                elif mount_block["type"] == "external_rclone":
                    rc_inst = debrid_instances[0] if debrid_instances else None
                    rc_url = _safe_extract_rc_url(rc_inst, "http://127.0.0.1:5572")
                    mount_block["external_rclone"] = {
                        "rc_url": rc_url,
                        "rc_username": "",
                        "rc_password": "",
                    }
                config_data["mount"] = mount_block
                updated = True
                logger.info(
                    "Injected missing feature mount block into Decypharr config"
                )

            if config_data.get("download_folder"):
                final_config["download_folder"] = config_data["download_folder"]
            if "debrids" in config_data:
                final_config["debrids"] = config_data.get("debrids", [])
            if config_data.get("mount"):
                final_config["mount"] = config_data.get("mount", {})
            logger.info(
                "Decypharr config patch: final_config mount present=%s",
                "mount" in final_config,
            )
            if config_data.get("arrs"):
                final_config["arrs"] = config_data["arrs"]
            final_config["repair"] = config_data.get("repair", {})
            if config_data.get("usenet"):
                final_config["usenet"] = config_data.get("usenet", {})
            final_config["allowed_file_types"] = config_data.get(
                "allowed_file_types", []
            )
        else:
            # Include debrids when:
            #   - any non-usenet rclone instances exist, OR
            #   - embedded mode is enabled and we have debrids configured
            has_non_usenet_instances = any(
                (inst.get("key_type") or "").lower() != "usenet"
                for inst in rclone_instances.values()
            )
            if has_non_usenet_instances or (
                use_embedded and config_data.get("debrids")
            ):
                final_config["debrids"] = config_data.get("debrids", [])
                final_config["qbittorrent"] = config_data.get("qbittorrent", {})

            if any(
                (inst.get("key_type") or "").lower() == "usenet"
                for inst in rclone_instances.values()
            ):
                final_config["sabnzbd"] = config_data.get("sabnzbd", {})
                final_config["usenet"] = config_data.get("usenet", {})

            if config_data.get("arrs"):
                final_config["arrs"] = config_data["arrs"]
            final_config["repair"] = config_data.get("repair", {})
            final_config["webdav"] = config_data.get("webdav", {})
            if mount_type in {"external_rclone", "dfs"} and config_data.get("mount"):
                final_config["mount"] = config_data.get("mount", {})
            if config_data.get("download_folder"):
                final_config["download_folder"] = config_data.get("download_folder")
            if "rclone" in config_data:
                final_config["rclone"] = config_data["rclone"]
            final_config["allowed_file_types"] = config_data.get(
                "allowed_file_types", []
            )
            # final_config["use_auth"] = config_data.get("use_auth", True)

        # ----- Preserve any extra keys Decypharr/user added -----
        known_keys = set(final_config.keys())
        skip_keys = {"rclone", "qbittorrent", "sabnzbd"} if current_schema else set()
        for k, v in config_data.items():
            if k not in known_keys and k not in skip_keys:
                final_config[k] = v

        # Persist if changed
        if updated or final_config != config_data:
            atomic_write_private_text(
                config_path,
                json.dumps(final_config, indent=4) + "\n",
            )
            logger.info("Decypharr config.json patched with extended settings")
            updated = True
        else:
            logger.info("No changes needed for Decypharr config.json")

        # Ensure directories exist & ownership is correct
        required_dirs = [
            "/mnt/debrid/decypharr_downloads",
            "/mnt/debrid/decypharr_symlinks",
        ]
        required_dirs.extend(root_paths or [])
        if use_embedded:
            required_dirs.append(
                config_data.get("rclone", {}).get(
                    "mount_path", default_embedded_rclone["mount_path"]
                )
            )
        if current_schema:
            mount_cfg = config_data.get("mount") or {}
            if mount_cfg.get("mount_path"):
                required_dirs.append(mount_cfg.get("mount_path"))
            if (mount_cfg.get("type") or "").strip().lower() == "dfs":
                dfs_cfg = mount_cfg.get("dfs") or {}
                cache_dir = (dfs_cfg.get("cache_dir") or "").strip()
                if cache_dir:
                    required_dirs.append(cache_dir)

        for dir_path in required_dirs:
            try:
                directory_result = ensure_media_directory(dir_path, user_id, group_id)
                if directory_result["ownership_mismatch"]:
                    emit_action(
                        ActionResult(
                            action_id="decypharr.media_directory_ownership",
                            service_key="decypharr",
                            action="media_directory_ownership",
                            execution="waiting_input",
                            detail="An existing media directory has different ownership or is a symlink; review it manually.",
                        )
                    )
            except OSError:
                emit_action(
                    ActionResult(
                        action_id="decypharr.media_directory_ownership",
                        service_key="decypharr",
                        action="media_directory_ownership",
                        execution="failed",
                        detail="A required media directory could not be created or inspected.",
                        retryable=True,
                    )
                )

        return (True, None) if updated else (False, None)

    except Exception:
        logger.error("Decypharr configuration reconciliation failed.")
        emit_action(
            ActionResult(
                action_id="decypharr.configuration",
                service_key="decypharr",
                action="configuration",
                execution="failed",
                detail="Provider settings could not be safely reconciled; review readiness and ownership.",
                retryable=True,
            )
        )
        return False, "Decypharr configuration reconciliation failed."


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def extract_rc_url(instance):
    if not instance:
        return None

    command = instance.get("command")
    if not isinstance(command, list):
        return None

    try:
        rc_index = command.index("--rc-addr")
        port_part = command[rc_index + 1]
        if port_part.startswith(":"):
            return f"http://127.0.0.1{port_part}"
    except (ValueError, IndexError):
        pass

    return None
