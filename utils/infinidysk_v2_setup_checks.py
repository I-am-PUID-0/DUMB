"""Operator-requested compatibility checks against the running native service."""

import copy
import hashlib
import json
from pathlib import Path
import re
import uuid

import psutil

from utils.infinidysk_v2_listener import owns_listener
from utils.infinidysk_v2_topology import (
    delivery_mount_ready,
    is_v2,
    selected_topology,
    validate_rclone_topology,
)

_UNAVAILABLE = "InfiniDysk setup could not be verified. Check service readiness and run the checks again."
_CHANGED = (
    "The reviewed setup changed or cannot be updated. Run the setup checks again."
)


class SetupCheckError(ValueError):
    """Only static explanations may cross the controller API."""


def sab_categories(body):
    """get_config includes the manual category and trims entries. Preserve raw order on writes."""
    settings = body.get("settings")
    sab = settings.get("sab") if isinstance(settings, dict) else None
    values = sab.get("categories") if isinstance(sab, dict) else None
    if not isinstance(values, list) or not all(
        isinstance(item, str) for item in values
    ):
        raise ValueError("Missing category list")
    manual = sab.get("manual_category", "")
    if not isinstance(manual, str):
        raise ValueError("Invalid manual category")
    return values, {item.strip() for item in [*values, manual] if item.strip()}


def setting_status(body, path):
    locks = body.get("locked")
    if isinstance(locks, list) and all(isinstance(key, str) for key in locks):
        if any(
            path == key or path.startswith(key + ".") or key.startswith(path + ".")
            for key in locks
        ):
            return "locked"
    elif "revision" in body:
        return "unverified"
    if "revision" not in body:
        return "upgrade_required"
    revision = body["revision"]
    if not isinstance(revision, str) or not revision.strip():
        return "unverified"
    return "available"


def _listener(handler, name, port, *, loopback):
    """Prove the registered child owns this listener, not just a plausible config."""
    if not name or type(port) is not int or not 1 <= port <= 65535:
        raise SetupCheckError(_UNAVAILABLE)
    process = handler.process_names.get(handler._prefixed_name(name))
    if process is None or process.poll() is not None:
        raise SetupCheckError(_UNAVAILABLE)
    child = psutil.Process(process.pid)
    if not owns_listener(child, port, loopback) or process.poll() is not None:
        raise SetupCheckError(_UNAVAILABLE)
    return process, child.create_time()


def _managed_endpoint(handler, service, instances):
    valid, _ = validate_rclone_topology(service, instances)
    if not valid or not delivery_mount_ready(service, instances):
        return None
    owner = selected_topology(service, instances)[0]
    instance = instances[owner["instance"]]
    args = instance.get("command")
    if (
        not isinstance(args, list)
        or not all(isinstance(arg, str) for arg in args)
        or args[:4] != ["rclone", "mount", instance["mount_name"] + ":", owner["path"]]
        or str(instance.get("key_type")).lower() != "infinidysk"
        or instance.get("decypharr_enabled")
        or instance.get("zurg_enabled")
        or sorted(arg for arg in args if arg.startswith("--rc"))
        != ["--rc", "--rc-addr", "--rc-no-auth"]
    ):
        return None
    index = args.index("--rc-addr") + 1
    if index >= len(args) or not re.fullmatch(
        r"127\.0\.0\.1:[1-9][0-9]{0,4}", args[index]
    ):
        return None
    port = int(args[index].split(":")[1])
    process, started = _listener(handler, owner["process_name"], port, loopback=True)
    from utils.rclone_command import without_log_file

    def matches(command):
        return process.args == command or (
            bool(instance.get("log_file")) and process.args == without_log_file(command)
        )

    if not matches(args):
        from utils.infinidysk_v2_rclone import prepared_rclone_command

        if not matches(prepared_rclone_command(service, instance)):
            return None
    return "http://" + args[index], (
        owner["instance"],
        owner["path"],
        process.pid,
        started,
    )


def _category_status(config, body):
    from utils.infinidysk_v2_arr_sync import _all_scopes

    try:
        required = {scope["category"] for scope in _all_scopes(config)}
        if not required:
            return "not_applicable", 0
        _, effective = sab_categories(body)
    except ValueError:
        return "unverified", 0
    missing = len(required - effective)
    if not missing:
        return "ready", 0
    status = setting_status(body, "sab.categories")
    return ("missing" if status == "available" else status), missing


def _refresh_status(handler, config, body):
    service = config["infinidysk"]
    if service.get("mount_backend", "rclone") != "rclone":
        return "not_applicable", None
    settings = body["settings"]
    if "rclone_rc" not in settings:
        return "upgrade_required", None
    rc = settings["rclone_rc"]
    if not isinstance(rc, dict) or type(rc.get("enabled")) is not bool:
        return "unverified", None
    status = setting_status(body, "rclone_rc")
    if status != "available":
        return status, None
    # Don’t adopt external endpoints, replay masked credentials or overwrite
    # even a disabled operator configuration. The native default is empty.
    if set(rc) != {"enabled", "url", "fs", "user", "password"} or any(
        rc[key] != "" for key in ("fs", "user", "password")
    ):
        return "custom", None
    try:
        endpoint = _managed_endpoint(
            handler, service, (config.get("rclone") or {}).get("instances") or {}
        )
    except (OSError, ValueError, psutil.Error):
        endpoint = None
    if not endpoint:
        return "unverified", None
    if rc["enabled"] and rc["url"] == endpoint[0]:
        return "configured", endpoint
    if rc["enabled"] or rc["url"] != "":
        return "custom", None
    if body.get("restart_required") is not False:
        return "unverified", None
    return "available", endpoint


def _fuse_status(service, body, request):
    if service.get("mount_backend") != "fuse":
        return "not_applicable"
    if "revision" not in body:
        return "upgrade_required"
    if body.get("restart_required") is True:
        return "restart_required"
    try:
        if (
            body.get("restart_required") is not False
            or str(uuid.UUID(str(body["revision"]))) != body["revision"]
        ):
            return "unverified"
        effective = request("GET", "/api/v1/performance")["effective"]
        second = request("GET", "/api/v1/settings")
        if (
            second.get("revision") != body["revision"]
            or second.get("restart_required") is not False
        ):
            return "unverified"
        if not (
            type(effective["fuse_max_readahead_kb"]) is int
            and 128 <= effective["fuse_max_readahead_kb"] <= 65536
            and type(effective["fuse_max_background"]) is int
            and 1 <= effective["fuse_max_background"] <= 1024
        ):
            return "unverified"
    except (ValueError, KeyError, TypeError, OSError):
        return "unverified"
    return "supported"


def _check(handler, manager, review):
    from utils.infinidysk_v2_runtime import native_api_request
    from utils.infinidysk_v2_update import native_update_state

    config = copy.deepcopy(manager.config)
    service = config.get("infinidysk") or {}
    if (
        not is_v2(service)
        or service.get("enabled") is not True
        or handler.shutting_down
    ):
        raise SetupCheckError(_UNAVAILABLE)
    journal = Path(manager.file_path).parent / "updates" / "infinidysk-v2"
    if not journal.is_absolute() or (native_update_state(service, journal) or {}).get(
        "recovery_required"
    ):
        raise SetupCheckError(_UNAVAILABLE)
    name, port = service.get("process_name"), service.get("frontend_port", 3000)
    native = _listener(handler, name, port, loopback=False)

    def request(method, path, payload=None):
        if (
            handler.shutting_down
            or manager.config.get("infinidysk") != service
            or _listener(handler, name, port, loopback=False) != native
        ):
            raise SetupCheckError(_CHANGED)
        response = native_api_request(
            service,
            method,
            path,
            payload,
            timeout=4,
            data_root=config.get("data_root") or "/data",
        )
        if response["status"] != 200 or not isinstance(response["body"], dict):
            raise SetupCheckError(_CHANGED if review else _UNAVAILABLE)
        return response["body"]

    path = "/api/v1/settings"
    body = request("GET", path)
    if not isinstance(body.get("settings"), dict):
        raise SetupCheckError(_UNAVAILABLE)
    refresh, endpoint = _refresh_status(handler, config, body)
    fingerprint = None
    if refresh == "available" and endpoint:
        fingerprint = hashlib.sha256(
            json.dumps(
                [body["revision"], port, native[0].pid, native[1], endpoint]
            ).encode()
        ).hexdigest()
    if review is not None:
        if (
            not endpoint
            or refresh != "available"
            or review != fingerprint
            or _managed_endpoint(handler, service, config["rclone"]["instances"])
            != endpoint
            or manager.config.get("rclone") != config.get("rclone")
        ):
            raise SetupCheckError(_CHANGED)
        changes = {"enabled": True, "url": endpoint[0]}
        request(
            "PATCH",
            path,
            {"revision": body["revision"], "changes": {"rclone_rc": changes}},
        )
        saved = request("GET", path)
        refresh, confirmed = _refresh_status(handler, config, saved)
        if (
            refresh != "configured"
            or confirmed != endpoint
            or manager.config.get("rclone") != config.get("rclone")
            or type(saved.get("restart_required")) is not bool
            or not saved.get("revision")
            or saved["revision"] == body["revision"]
        ):
            raise SetupCheckError(_CHANGED)
        body = saved
        fingerprint = None
    category, count = _category_status(config, body)
    return {
        "protocol": 1,
        "category_status": category,
        "missing_categories": count,
        "fuse_tuning": _fuse_status(service, body, request),
        "rclone_refresh": refresh,
        "restart_required": body.get("restart_required") is True,
        "review": fingerprint,
    }


def setup_checks(handler, manager, *, review=None):
    from utils.infinidysk_migration_admission import (
        INFINIDYSK_NATIVE_SETTINGS_LOCK,
        admit_v2_job,
        InfiniDyskMigrationAdmissionError,
    )

    # This route shares the major wizard's admission boundary. No installation,
    # migration, service restart or settings write may race the reviewed PATCH.
    with admit_v2_job("major"):
        if not INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(blocking=False):
            raise SetupCheckError(_UNAVAILABLE)
        try:
            return _check(handler, manager, review)
        except (SetupCheckError, InfiniDyskMigrationAdmissionError):
            raise
        except (ValueError, OSError, TypeError, KeyError, AttributeError, psutil.Error):
            raise SetupCheckError(_UNAVAILABLE) from None
        finally:
            INFINIDYSK_NATIVE_SETTINGS_LOCK.release()
