"""Explicit, reversible NeutArr-to-Cleanuparr handover through native APIs.

Preview never mutates either service. Original NeutArr files/history are never
rewritten or deleted. Cleanup policies are deliberately not translated as equals.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import threading
import time
import uuid

from utils.cleanuparr_settings import (
    CleanuparrSetupError,
    NATIVE_SECRET_PLACEHOLDER,
    _arr_instances,
    _connection_public,
    _credential_digests,
    _object,
    _request,
    _rows,
    authenticated_client,
    arr_connection,
    initialize_safe_policy,
    reconcile_connection,
)
from utils.integration_ownership import fingerprint, read_ownership, write_ownership

_DIRECTORY = "/config/.dumb-setup/transitions/cleanuparr"
_LOCK = threading.RLock()
_APPS = {
    "sonarr": ("sonarr", 3),
    "radarr": ("radarr", 3),
    "lidarr": ("lidarr", 1),
    "readarr": ("readarr", 1),
    "whisparr": ("whisparr", 2),
    "eros": ("whisparr", 3),
}
_POLICIES = (
    "general",
    "queue_cleaner",
    "download_cleaner",
    "malware_blocker",
    "seeker",
)
_WARNINGS = [
    "NeutArr history, processed IDs, strikes, schedules and source configuration are retained in place; they are not imported into Cleanuparr's unrelated databases.",
    "Search counts, hourly caps and independent missing/upgrade intervals have no exact Cleanuparr equivalent. Review the proposed native Seeker policy before cutover.",
    "Cleanup rules are not translated. Preparation uses global dry-run; cutover enables only reviewed searches with Queue Cleaner, Download Cleaner and Malware Blocker still disabled.",
    "Rollback stops target searches and restores source enablement. It cannot undo searches, downloads, imports or file operations already accepted by other applications.",
]


class TransitionConflict(CleanuparrSetupError):
    pass


def _instance(configuration, family, name):
    value = ((configuration.get(family) or {}).get("instances") or {}).get(name)
    if not isinstance(value, dict) or not value.get("process_name"):
        raise TransitionConflict(
            "Choose an exact configured source and target instance."
        )
    return value


def _path(identifier, *, directory=None, create=False):
    if not re.fullmatch(r"[a-f0-9]{32}", identifier or ""):
        raise TransitionConflict("The transition identity is invalid.")
    root = Path(directory or _DIRECTORY)
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.exists():
        info = root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or any(parent.is_symlink() for parent in root.parents)
        ):
            raise TransitionConflict(
                "Transition records must be private and controller-owned."
            )
    elif root.is_symlink():
        raise TransitionConflict("Transition storage cannot be a symbolic link.")
    return root / (identifier + ".json")


def _read_document(path):
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    )
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 2 * 1024 * 1024:
            raise TransitionConflict(
                "A native source configuration file is unsafe or too large."
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read(2 * 1024 * 1024 + 1)
            after = os.fstat(handle.fileno())
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise TransitionConflict(
                "NeutArr configuration changed while it was read; preview again."
            )
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise TransitionConflict(
                "NeutArr's native configuration has an unsupported shape."
            )
        return document, hashlib.sha256(raw).hexdigest()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _source(configuration, source_name):
    settings = _instance(configuration, "neutarr", source_name)
    root = Path(
        (settings.get("env") or {}).get("NEUTARR_CONFIG_DIR")
        or str(Path(settings.get("config_dir") or "/neutarr/default") / "config")
    )
    documents, hashes = {}, {}
    for app in (*_APPS, "general", "swaparr", "scheduler"):
        path = root / (app + ".json")
        if path.exists() or path.is_symlink():
            documents[app], hashes[app] = _read_document(path)
    connections = []
    mappings = []
    managed_urls = {}
    for identity, family, name, entry in _arr_instances(configuration):
        if not entry.get("enabled"):
            continue
        try:
            _app, native = arr_connection(identity, family, name, entry)
        except CleanuparrSetupError:
            continue
        managed_urls.setdefault(native["url"].rstrip("/"), []).append(identity)
    for app, (target_app, version) in _APPS.items():
        document = documents.get(app) or {}
        rows = document.get("instances") or []
        if not isinstance(rows, list) or len(rows) > 50:
            raise TransitionConflict("NeutArr has an unsupported connection list.")
        for index, entry in enumerate(rows):
            if not isinstance(entry, dict):
                raise TransitionConflict("NeutArr has an invalid connection entry.")
            url = entry.get("api_url") or entry.get("address") or ""
            key = entry.get("api_key") or ""
            if not url and not key and not entry.get("enabled"):
                continue
            if not isinstance(url, str) or not isinstance(key, str) or not key:
                raise TransitionConflict(
                    "A NeutArr connection is incomplete; repair or explicitly remove it from the migration source."
                )
            from utils.arrangement_http import validate_endpoint

            validate_endpoint(url, allow_private=True)
            name = str(entry.get("name") or f"Instance {index + 1}")
            missing = max(
                0,
                int(
                    document.get(
                        "hunt_missing_movies", document.get("hunt_missing_items", 0)
                    )
                ),
            )
            upgrade = max(
                0,
                int(
                    document.get(
                        "hunt_upgrade_movies", document.get("hunt_upgrade_items", 0)
                    )
                ),
            )
            enabled = bool(entry.get("enabled", True)) and bool(missing or upgrade)
            policy = {
                "active_download_limit": max(1, min(missing or upgrade or 1, 100)),
                "min_cycle_days": max(
                    1,
                    min(
                        int(
                            (documents.get("general") or {}).get(
                                "stateful_management_hours", 168
                            )
                        )
                        // 24,
                        365,
                    ),
                ),
                "use_cutoff": upgrade > 0,
                "monitored_only": bool(document.get("monitored_only", True)),
            }
            mapping = {
                "source_app": app,
                "source_name": name,
                "target_app": target_app,
                "enabled": enabled,
                "source_policy": {
                    "missing_count": missing,
                    "upgrade_count": upgrade,
                    "sleep_seconds": document.get("sleep_duration", 900),
                    "hourly_cap": document.get("hourly_cap"),
                    "state_reset_hours": (documents.get("general") or {}).get(
                        "stateful_management_hours", 168
                    ),
                    "missing_search_interval": document.get("missing_search_interval"),
                    "upgrade_search_interval": document.get("upgrade_search_interval"),
                    "missing_mode": document.get("hunt_missing_mode"),
                    "upgrade_mode": document.get("upgrade_mode"),
                    "skip_future_releases": document.get(
                        "skip_future_releases", document.get("skip_future_episodes")
                    ),
                    "respect_minimum_availability": document.get(
                        "respect_minimum_availability"
                    ),
                },
                "proposed_policy": policy,
                "unmapped_settings": sorted(
                    key
                    for key in document
                    if key not in {"instances", "monitored_only"}
                ),
            }
            mappings.append(mapping)
            matching = managed_urls.get(url.rstrip("/"), [])
            if len(matching) > 1:
                raise TransitionConflict(
                    "A source connection matches multiple managed Arr identities; resolve its assignment before migration."
                )
            managed_identity = matching[0] if matching else None
            mapping["managed_identity"] = managed_identity
            connections.append(
                {
                    "identity": managed_identity
                    or f"neutarr:{source_name}:{app}:{index}",
                    "app": target_app,
                    "body": {
                        "name": (
                            f"DUMB {managed_identity}"
                            if managed_identity
                            else f"NeutArr {app}: {name}"
                        ),
                        "url": url,
                        "apiKey": key,
                        "enabled": bool(entry.get("enabled", True)),
                        "version": version,
                        "externalUrl": None,
                    },
                    "mapping": mapping,
                }
            )
    if not connections:
        raise TransitionConflict(
            "No initialized NeutArr Arr connections are available to transition."
        )
    return (
        settings,
        documents,
        connections,
        mappings,
        fingerprint({"settings": settings, "files": hashes}),
    )


def preview_transition(configuration, source_instance, target_instance):
    source, _documents, _connections, mappings, identity = _source(
        configuration, source_instance
    )
    target = _instance(configuration, "cleanuparr", target_instance)
    if source.get("process_name") == target.get("process_name"):
        raise TransitionConflict(
            "Source and target process identities must be different."
        )
    return {
        "protocol_version": 1,
        "status": "preview",
        "source_instance": source_instance,
        "target_instance": target_instance,
        "target_process_name": target["process_name"],
        "source_fingerprint": identity,
        "source_preserved": True,
        "policy_review_required": True,
        "warnings": list(_WARNINGS),
        "mappings": mappings,
        "checks": [
            {"key": "source_configuration", "status": "passed"},
            {"key": "target_readiness", "status": "checked_during_prepare"},
        ],
    }


def _native_policies(client):
    return {
        route: _object(_request(client, "GET", f"/api/configuration/{route}"))
        for route in _POLICIES
    }


def _assert_paused(client):
    policies = _native_policies(client)
    if (
        not policies["general"].get("dryRun")
        or any(
            policies[route].get("enabled")
            for route in ("queue_cleaner", "download_cleaner", "malware_blocker")
        )
        or policies["seeker"].get("searchEnabled")
        or policies["seeker"].get("proactiveSearchEnabled")
    ):
        raise TransitionConflict(
            "The target's automation changed; pause it and prepare a new reviewed transition."
        )
    return policies


def _public(record):
    return {
        key: copy.deepcopy(record[key])
        for key in (
            "protocol_version",
            "status",
            "source_instance",
            "target_instance",
            "target_process_name",
            "source_fingerprint",
            "source_preserved",
            "policy_review_required",
            "warnings",
            "mappings",
            "checks",
            "prepared_id",
            "updated_at",
        )
        if key in record
    }


def _running(handler, name):
    values = getattr(handler, "process_names", {})
    process = values.get(name)
    if process is None and hasattr(handler, "_prefixed_name"):
        process = values.get(handler._prefixed_name(name))
    return process is not None and process.poll() is None


def _source_listener_closed(settings):
    port = int(settings.get("port") or 9705)
    if not 0 < port < 65536:
        raise TransitionConflict("The source listener identity is invalid.")
    try:
        connection = socket.create_connection(("127.0.0.1", port), timeout=0.3)
    except (OSError, TimeoutError):
        return True
    connection.close()
    return False


def prepare_transition(
    manager,
    handler,
    source_instance,
    target_instance,
    source_fingerprint,
    *,
    directory=None,
    client_factory=None,
):
    with _LOCK:
        plan = preview_transition(manager.config, source_instance, target_instance)
        if plan["source_fingerprint"] != source_fingerprint:
            raise TransitionConflict(
                "NeutArr changed since preview; review a fresh preview."
            )
        source, documents, connections, _, _ = _source(manager.config, source_instance)
        target = _instance(manager.config, "cleanuparr", target_instance)
        kwargs = {"client_factory": client_factory} if client_factory else {}
        client, ownership_path, ownership = authenticated_client(
            target_instance, target, bootstrap=True, **kwargs
        )
        policies = _native_policies(client)
        # Do not interrupt another operator's existing target workload.
        if (
            any(
                policies[route].get("enabled")
                for route in ("queue_cleaner", "download_cleaner", "malware_blocker")
            )
            or policies["seeker"].get("searchEnabled")
            or policies["seeker"].get("proactiveSearchEnabled")
        ):
            raise TransitionConflict(
                "The target already runs automation. Choose a separate paused Cleanuparr instance."
            )
        owned_ids = {
            row.get("id") for row in (ownership.get("connections") or {}).values()
        }
        source_urls = {item["body"]["url"].rstrip("/") for item in connections}
        for app in {item[0] for item in _APPS.values()} | {"chaptarr"}:
            rows = _rows(
                _object(_request(client, "GET", f"/api/configuration/{app}")).get(
                    "instances"
                )
            )
            if any(row.get("id") not in owned_ids for row in rows):
                raise TransitionConflict(
                    "The target contains user-managed connections; choose a dedicated migration target."
                )
            if any(
                str(row.get("url") or "").rstrip("/") not in source_urls for row in rows
            ):
                raise TransitionConflict(
                    "The target contains unrelated managed Arr connections; choose a dedicated migration target."
                )
        managed_ids = {
            item["mapping"]["managed_identity"]
            for item in connections
            if item["mapping"]["managed_identity"]
        }
        identifier = uuid.uuid4().hex
        record = {
            **plan,
            "prepared_id": identifier,
            "status": "preparing",
            "updated_at": time.time(),
            "native_before": policies,
            "source_documents": documents,
            "source_enabled": bool(source.get("enabled")),
            "source_settings": copy.deepcopy(source),
            "source_running": _running(handler, source["process_name"]),
            "target_identity": fingerprint(target),
            "target_settings": copy.deepcopy(target),
            "source_attachments": {
                identity: {
                    key: entry.get(key) for key in ("use_neutarr", "use_cleanuparr")
                }
                for identity, _family, _name, entry in _arr_instances(manager.config)
                if identity in managed_ids
            },
            "native_connections": [],
            "ownership_before": copy.deepcopy(ownership),
        }
        record_path = _path(identifier, directory=directory, create=True)
        write_ownership(record_path, record)
        try:
            initialize_safe_policy(client)
            for item in connections:
                native, _changed = reconcile_connection(
                    client, ownership, item["identity"], item["app"], item["body"]
                )
                write_ownership(ownership_path, ownership)
                _request(
                    client,
                    "POST",
                    f"/api/configuration/{item['app']}/instances/test",
                    {**item["body"], "instanceId": native["id"]},
                )
                record["native_connections"].append(
                    {
                        "id": native["id"],
                        "app": item["app"],
                        "body": item["body"],
                        "mapping": item["mapping"],
                    }
                )
                write_ownership(record_path, record)
            record["native_prepared"] = _assert_paused(client)
            record["status"] = "prepared"
            record["checks"].append(
                {"key": "native_connection_tests", "status": "passed"}
            )
        except Exception:
            record["status"] = "prepare_failed"
            record["updated_at"] = time.time()
            write_ownership(record_path, record)
            raise
        record["updated_at"] = time.time()
        write_ownership(record_path, record)
        return _public(record)


def transition_status(prepared_id=None, *, source_instance=None, directory=None):
    if prepared_id:
        record = read_ownership(_path(prepared_id, directory=directory))
        if not record:
            raise TransitionConflict("The retained transition was not found.")
        return _public(record)
    if not source_instance:
        raise TransitionConflict(
            "Choose a transition identity or exact source instance."
        )
    root = Path(directory or _DIRECTORY)
    records = []
    if root.exists():
        for path in list(root.glob("*.json"))[:1000]:
            record = read_ownership(_path(path.stem, directory=directory))
            if record.get("source_instance") == source_instance:
                records.append(record)
    if not records:
        return {
            "protocol_version": 1,
            "status": "not_started",
            "source_instance": source_instance,
            "source_preserved": True,
        }
    return _public(max(records, key=lambda item: item.get("updated_at", 0)))


def cutover_transition(
    manager,
    handler,
    prepared_id,
    source_fingerprint,
    confirm_policy_review,
    *,
    directory=None,
    client_factory=None,
):
    with _LOCK:
        path = _path(prepared_id, directory=directory)
        record = read_ownership(path)
        if record.get("status") == "cutover_complete":
            return _public(record)
        if record.get("status") != "prepared" or confirm_policy_review is not True:
            raise TransitionConflict(
                "Prepare the target and explicitly acknowledge the reviewed policy differences before cutover."
            )
        source, _, _, _, identity = _source(manager.config, record["source_instance"])
        if (
            source_fingerprint != record["source_fingerprint"]
            or identity != source_fingerprint
        ):
            raise TransitionConflict(
                "The source changed after preparation; prepare a fresh transition."
            )
        target = _instance(manager.config, "cleanuparr", record["target_instance"])
        if fingerprint(target) != record["target_identity"]:
            raise TransitionConflict("The target identity changed after preparation.")
        kwargs = {"client_factory": client_factory} if client_factory else {}
        client, _, _ownership = authenticated_client(
            record["target_instance"], target, **kwargs
        )
        current = _assert_paused(client)
        if fingerprint(current) != fingerprint(record["native_prepared"]):
            raise TransitionConflict(
                "The prepared target policy changed; prepare again."
            )
        for item in record["native_connections"]:
            rows = _rows(
                _object(
                    _request(client, "GET", f"/api/configuration/{item['app']}")
                ).get("instances")
            )
            native = next((row for row in rows if row.get("id") == item["id"]), None)
            if (
                not native
                or native.get("enabled") != item["body"]["enabled"]
                or _connection_public(
                    native, credential_digests=_credential_digests(item["body"])
                )
                != _connection_public(item["body"])
            ):
                raise TransitionConflict(
                    "A prepared target connection changed; prepare again."
                )
            _request(
                client,
                "POST",
                f"/api/configuration/{item['app']}/instances/test",
                {
                    **item["body"],
                    "apiKey": NATIVE_SECRET_PLACEHOLDER,
                    "instanceId": item["id"],
                },
            )
        record["status"] = "cutting_over"
        write_ownership(path, record)
        stopped = False
        try:
            if _running(handler, source["process_name"]):
                ok, _error = handler.stop_process(source["process_name"])
                if not ok or _running(handler, source["process_name"]):
                    raise TransitionConflict(
                        "NeutArr did not stop cleanly; target searches remain paused."
                    )
                stopped = True
            if (
                _source(manager.config, record["source_instance"])[4]
                != source_fingerprint
            ):
                raise TransitionConflict(
                    "The source configuration changed while stopping; target searches remain paused. Use retained rollback before preparing again."
                )
            # Persistence precedes activation: restart cannot resurrect both helpers.
            if not _source_listener_closed(source):
                raise TransitionConflict(
                    "The source listener is still active; target searches remain paused until source shutdown is verified."
                )
            source["enabled"] = False
            for identity, _family, _name, entry in _arr_instances(manager.config):
                if identity in record["source_attachments"]:
                    entry.update(use_neutarr=False, use_cleanuparr=True)
            target["arr_instances"] = list(
                dict.fromkeys(
                    [
                        *(target.get("arr_instances") or []),
                        *record["source_attachments"],
                    ]
                )
            )
            record["target_cutover_identity"] = fingerprint(target)
            write_ownership(path, record)
            manager.save_config()
            seeker = copy.deepcopy(current["seeker"])
            by_id = {
                item["arrInstanceId"]: item for item in seeker.get("instances", [])
            }
            for item in record["native_connections"]:
                mapping = item["mapping"]
                policy = mapping["proposed_policy"]
                native = by_id.get(item["id"], {"arrInstanceId": item["id"]})
                native.update(
                    enabled=mapping["enabled"],
                    activeDownloadLimit=policy["active_download_limit"],
                    minCycleTimeDays=policy["min_cycle_days"],
                    monitoredOnly=policy["monitored_only"],
                    useCutoff=policy["use_cutoff"],
                    useCustomFormatScore=False,
                )
                by_id[item["id"]] = native
            seeker.update(
                instances=list(by_id.values()),
                searchEnabled=True,
                proactiveSearchEnabled=any(
                    item["mapping"]["enabled"] for item in record["native_connections"]
                ),
            )
            # Global dry-run also intercepts Seeker. Clear it only after the
            # source is stopped; destructive jobs remain independently off.
            general = copy.deepcopy(current["general"])
            general["dryRun"] = False
            _request(client, "PUT", "/api/configuration/general", general)
            _request(client, "PUT", "/api/configuration/seeker", seeker)
            actual = _object(_request(client, "GET", "/api/configuration/seeker"))
            if (
                not actual.get("searchEnabled")
                or actual.get("proactiveSearchEnabled")
                != seeker["proactiveSearchEnabled"]
            ):
                raise TransitionConflict(
                    "Target activation could not be verified. Use retained rollback; NeutArr stays stopped to prevent duplicate searches."
                )
            record["status"] = "cutover_complete"
            actual_rows = {
                item.get("arrInstanceId"): item for item in actual.get("instances", [])
            }
            for item in record["native_connections"]:
                expected = by_id[item["id"]]
                if item["id"] not in actual_rows or any(
                    actual_rows[item["id"]].get(key) != expected.get(key)
                    for key in (
                        "enabled",
                        "activeDownloadLimit",
                        "minCycleTimeDays",
                        "useCutoff",
                        "monitoredOnly",
                    )
                ):
                    raise TransitionConflict(
                        "Native per-instance search activation drifted; source stays stopped until explicit rollback."
                    )
        except Exception:
            # Once activation was attempted, a network error does not prove it
            # failed. Keep source stopped until explicit rollback pauses target.
            record["status"] = "cutover_failed"
            record["source_stopped"] = stopped
            record["updated_at"] = time.time()
            write_ownership(path, record)
            raise
        record["updated_at"] = time.time()
        write_ownership(path, record)
        return _public(record)


def rollback_transition(
    manager, handler, prepared_id, *, directory=None, client_factory=None
):
    with _LOCK:
        path = _path(prepared_id, directory=directory)
        record = read_ownership(path)
        if record.get("status") == "rolled_back":
            return _public(record)
        if record.get("status") not in {
            "prepared",
            "prepare_failed",
            "cutover_complete",
            "cutover_failed",
            "cutting_over",
            "preparing",
        }:
            raise TransitionConflict("No retained transition can be rolled back.")
        source = _instance(manager.config, "neutarr", record["source_instance"])
        target = _instance(manager.config, "cleanuparr", record["target_instance"])
        if fingerprint(target) not in {
            record["target_identity"],
            record.get("target_cutover_identity"),
        } or fingerprint(
            {key: value for key, value in source.items() if key != "enabled"}
        ) != fingerprint(
            {
                key: value
                for key, value in record["source_settings"].items()
                if key != "enabled"
            }
        ):
            raise TransitionConflict(
                "Source or target identity changed; automatic rollback was refused without stopping unrelated processes."
            )
        kwargs = {"client_factory": client_factory} if client_factory else {}
        client, _, _state = authenticated_client(
            record["target_instance"], target, **kwargs
        )
        # Explicit native pause and readback must succeed before source restart.
        initialize_safe_policy(client)
        _assert_paused(client)
        source["enabled"] = record["source_enabled"]
        for identity, _family, _name, entry in _arr_instances(manager.config):
            if identity in record["source_attachments"]:
                for key, value in record["source_attachments"][identity].items():
                    if value is None:
                        entry.pop(key, None)
                    else:
                        entry[key] = value
        if "arr_instances" in record["target_settings"]:
            target["arr_instances"] = record["target_settings"]["arr_instances"]
        else:
            target.pop("arr_instances", None)
        manager.save_config()
        if record["source_running"] and not _running(handler, source["process_name"]):
            ok, _error = handler.start_process(source["process_name"])
            if not ok:
                raise TransitionConflict(
                    "Target is paused and source enablement is restored, but NeutArr restart needs operator attention."
                )
        record["status"] = "rolled_back"
        record["updated_at"] = time.time()
        write_ownership(path, record)
        return _public(record)
