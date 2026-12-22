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
from urllib.parse import urlsplit

from utils.setup_storage import setup_directory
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
from utils.integration_ownership import (
    fingerprint,
    write_ownership as write_native_ownership,
)
from utils.cleanuparr_transition_identity import target_identity_matches
from utils.cleanuparr_transition_io import (
    read_receipt as read_ownership,
    write_receipt as write_ownership,
)
from utils.core_services import get_core_services
from utils.cleanuparr_transition_persistence import (
    capture_configuration,
    validate_configuration,
    validate_changes,
    present,
    configuration_changes,
    saved_effective_configuration,
)
from utils.cleanuparr_transition_target import (
    notice_subject,
    provision_target,
    provisioned_configuration_identities,
    target_proposal,
    provision_status,
    update_provision_receipt,
    mark_rollback_links,
    save_owned_configuration,
    retained_target_guard,
)
from utils.service_lifecycle import service_start_admission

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
    setup_directory(root, create=create)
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


def _source(configuration, source_name, *, manager=None):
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
    views = [configuration] + (
        [saved_effective_configuration(manager)] if manager is not None else []
    )
    for identity, family, name, entry in (
        item for view in views for item in _arr_instances(view)
    ):
        if not entry.get("enabled"):
            continue
        try:
            _app, native = arr_connection(identity, family, name, entry)
        except CleanuparrSetupError:
            continue
        candidates = managed_urls.setdefault(native["url"].rstrip("/"), [])
        if identity not in candidates:
            candidates.append(identity)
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


def transition_options(
    configuration,
    source_instance=None,
    source_process_name=None,
    *,
    directory=None,
    manager=None,
    handler=None,
):
    entries = (configuration.get("neutarr") or {}).get("instances") or {}
    sources = [
        {
            "instance": name,
            "process_name": entry["process_name"],
            "enabled": bool(entry.get("enabled")),
            "core_services": get_core_services(entry),
            "arr_instance_name": entry.get("arr_instance_name") or "",
            "notice_subject": notice_subject(name),
        }
        for name, entry in entries.items()
        if isinstance(entry, dict) and entry.get("process_name")
    ]
    sources.sort(key=lambda item: item["instance"].casefold())
    if source_process_name is not None:
        matches = [
            row["instance"]
            for row in sources
            if row["process_name"] == source_process_name
        ]
        if len(matches) != 1 or (
            source_instance is not None and source_instance != matches[0]
        ):
            raise TransitionConflict(
                "The current service does not identify one exact NeutArr instance. Select its source explicitly."
            )
        source_instance = matches[0]
    if source_instance is None and len(sources) == 1:
        source_instance = sources[0]["instance"]
    if source_instance is not None and source_instance not in {
        row["instance"] for row in sources
    }:
        raise TransitionConflict("The selected NeutArr source instance does not exist.")
    suggested = None
    target_status = {"status": "unselected", "instance": None}
    if source_instance is not None:
        # Source selection is independent of an older target's recovery state.
        # Preview/preparation still enforce every target ownership guard.
        _instance(configuration, "neutarr", source_instance)
        try:
            _name, _settings, suggested, _receipt = target_proposal(
                configuration,
                source_instance,
                source_instance,
                directory or _DIRECTORY,
                manager=manager,
            )
        except (CleanuparrSetupError, OSError, ValueError, TypeError):
            target_status = {
                "status": "blocked",
                "instance": source_instance,
                "reason_code": "target_review_required",
                "message": (
                    "The suggested target could not be validated. Review its retained "
                    "preparation or choose a different target name; NeutArr was retained."
                ),
            }
            target_status["recovery"] = {"eligible": False}
            if handler is not None and manager is not None:
                from utils.cleanuparr_transition_recovery import recovery_proposal

                try:
                    proof, _candidate, _manifest, public_recovery = recovery_proposal(
                        manager,
                        handler,
                        source_instance,
                        source_instance,
                        directory or _DIRECTORY,
                    )
                except (CleanuparrSetupError, OSError, ValueError, TypeError):
                    pass
                else:
                    target_status["recovery"] = {
                        "eligible": True,
                        "kind": "removed_failed_target",
                        "previous_prepared_ids": public_recovery[
                            "previous_prepared_ids"
                        ],
                    }
        else:
            suggested["collision"] = bool(suggested["requires_review"])
            target_status = {"status": "ready", "instance": source_instance}
    return {
        "protocol_version": 2,
        "auto_create_target": True,
        "sources": sources,
        "source_instance": source_instance,
        "suggested_target": suggested,
        "target_status": target_status,
        "existing_targets": [
            {
                "instance": name,
                "process_name": entry.get("process_name"),
                "enabled": bool(entry.get("enabled")),
                "core_services": get_core_services(entry),
                "arr_instance_name": entry.get("arr_instance_name") or "",
            }
            for name, entry in (
                (configuration.get("cleanuparr") or {}).get("instances") or {}
            ).items()
            if isinstance(entry, dict) and entry.get("process_name")
        ],
    }


def preview_transition(
    configuration,
    source_instance,
    target_instance=None,
    *,
    target_mode=None,
    directory=None,
    manager=None,
    handler=None,
    recover_removed_target=False,
    current_attempt=None,
):
    source, _documents, _connections, mappings, identity = _source(
        configuration, source_instance, manager=manager
    )
    recovery = None
    if recover_removed_target:
        if target_mode != "create" or manager is None or handler is None:
            raise TransitionConflict(
                "Removed-target recovery requires explicit creation and a reviewed managed source."
            )
        from utils.cleanuparr_transition_recovery import recovery_proposal

        target_instance = target_instance or source_instance
        _proof, target, creation, recovery = recovery_proposal(
            manager,
            handler,
            source_instance,
            target_instance,
            directory or _DIRECTORY,
            current_attempt=current_attempt,
        )
    else:
        target_instance, target, creation, _receipt = target_proposal(
            configuration,
            source_instance,
            target_instance,
            directory or _DIRECTORY,
            manager=manager,
            target_mode=target_mode,
        )
    if source.get("process_name") == target.get("process_name"):
        raise TransitionConflict(
            "Source and target process identities must be different."
        )
    return {
        **({"recovery": recovery, "recover_removed_target": True} if recovery else {}),
        "protocol_version": 1,
        "status": "preview",
        "source_instance": source_instance,
        "target_instance": target_instance,
        "target_process_name": target["process_name"],
        "target_creation": creation,
        "target_fingerprint": creation["fingerprint"],
        "target_mode": target_mode,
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
            "target_creation",
            "target_fingerprint",
            "target_mode",
            "source_fingerprint",
            "source_preserved",
            "policy_review_required",
            "warnings",
            "mappings",
            "checks",
            "prepared_id",
            "updated_at",
            "phase",
            "background_job",
            "retry_of",
            "error",
            "retryable",
            "can_retry",
            "fresh_preview_required",
            "retry_payload",
            "reason_code",
            "failed_phase",
            "source_stopped",
            "source_stop_attempted",
            "recovery",
            "recover_removed_target",
        )
        if key in record
    }


def _running(handler, name):
    process = _managed_process(handler, name)
    return process is not None and process.poll() is None


def _managed_process(handler, name):
    values = getattr(handler, "process_names", {})
    process = values.get(name)
    if process is None and hasattr(handler, "_prefixed_name"):
        process = values.get(handler._prefixed_name(name))
    return process


def _source_group_id(process):
    try:
        group = os.getpgid(process.pid)
    except ProcessLookupError:
        if process.poll() is None:
            raise TransitionConflict(
                "The managed source process identity could not be verified before shutdown."
            ) from None
        group = process.pid
    except (OSError, AttributeError, TypeError):
        raise TransitionConflict(
            "The managed source process group could not be verified before shutdown."
        ) from None
    if (
        not isinstance(group, int)
        or group <= 0
        or group != process.pid
        or group == os.getpgrp()
    ):
        raise TransitionConflict(
            "The source does not have a verified isolated managed process group; target automation remains paused."
        )
    return group


def _source_group_closed(handler, group):
    if not isinstance(group, int) or group <= 0 or group == os.getpgrp():
        return False
    try:
        probe = getattr(handler, "_process_group_alive", None)
        if callable(probe):
            return probe(group) is False
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
    except Exception:
        pass
    return False


def _observe_source_stop(handler, process, group, source):
    evidence = {
        "pid": getattr(process, "pid", None),
        "process_group": group,
        "leader_exited": False,
        "group_closed": _source_group_closed(handler, group),
        "listener_closed": False,
    }
    try:
        evidence["leader_exited"] = process.poll() is not None
    except Exception:
        pass
    try:
        evidence["listener_closed"] = _source_listener_closed(source)
    except (OSError, ValueError, TypeError):
        pass
    current = _managed_process(handler, source["process_name"])
    evidence["registry_replaced"] = current is not None and current is not process
    evidence["stopped"] = (
        all(
            evidence[key] is True
            for key in ("leader_exited", "group_closed", "listener_closed")
        )
        and not evidence["registry_replaced"]
    )
    return evidence


def _accepted_stop(result):
    # The real ProcessHandler is void on success; explicit refusals are tuples.
    return (
        result is None
        or result is True
        or (
            isinstance(result, tuple)
            and len(result) == 2
            and result[0] is True
            and not result[1]
        )
    )


def _rollback_restart_needed(record, handler, source):
    current = _managed_process(handler, source["process_name"])
    previous = record.get("source_stop_identity") or {}
    previous_group = previous.get("process_group")
    if current is not None and current.poll() is None:
        current_group = _source_group_id(current)
        if (
            previous_group is not None
            and previous_group != current_group
            and not _source_group_closed(handler, previous_group)
        ):
            raise TransitionConflict(
                "An earlier source process group remains active. The replacement is paused; source recovery needs review before restoring automation."
            )
        return False
    if not record.get("source_running"):
        return False
    group = previous_group
    if current is not None:
        current_group = _source_group_id(current)
        if not _source_group_closed(handler, current_group):
            raise TransitionConflict(
                "The current source process group remains active. Source restart was withheld."
            )
        group = group or current_group
    if not _source_group_closed(handler, group) or not _source_listener_closed(source):
        raise TransitionConflict(
            "Source process-group or listener closure cannot be verified. The replacement is paused; source restart was withheld to avoid duplicate automation."
        )
    return True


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


def _persistence_paths(record):
    paths = [
        ("neutarr", "instances", record["source_instance"], "enabled"),
        ("cleanuparr", "instances", record["target_instance"], "arr_instances"),
    ]
    if record.get("target_provision_receipt"):
        paths.append(
            ("cleanuparr", "instances", record["target_instance"], "auto_setup")
        )
    for identity in record.get("source_attachments", {}):
        family, separator, name = identity.partition(".")
        base = (family, "instances", name) if separator else (family,)
        paths.extend([(*base, "use_neutarr"), (*base, "use_cleanuparr")])
    return paths


def _configuration_identities(source_instance, target_instance, mappings=()):
    identities = [
        ("neutarr", "instances", source_instance),
        ("cleanuparr", "instances", target_instance),
    ]
    for mapping in mappings:
        identity = mapping.get("managed_identity")
        if not identity:
            continue
        family, separator, name = identity.partition(".")
        identities.append((family, "instances", name) if separator else (family,))
    return list(dict.fromkeys(identities))


def _configuration_guard(manager, record):
    guard = record.get("configuration_guard")
    if guard is None:
        guard = capture_configuration(
            manager,
            _persistence_paths(record),
            identities=_configuration_identities(
                record["source_instance"],
                record["target_instance"],
                record.get("mappings", []),
            ),
        )
        record["configuration_guard"] = guard
    try:
        validate_configuration(manager, guard)
    except CleanuparrSetupError:
        if not guard.get("pending") or record.get("status") not in {
            "cutover_failed",
            "cutting_over",
        }:
            raise
        validate_configuration(manager, guard, owned_ram_changes=True)
    return guard


def _cutover_changes(manager, record):
    changes = configuration_changes(manager, _persistence_paths(record))
    changes[("neutarr", "instances", record["source_instance"], "enabled")] = present(
        False
    )
    target = _instance(manager.config, "cleanuparr", record["target_instance"])
    changes[("cleanuparr", "instances", record["target_instance"], "arr_instances")] = (
        present(
            list(
                dict.fromkeys(
                    [
                        *(target.get("arr_instances") or []),
                        *record.get("source_attachments", {}),
                    ]
                )
            )
        )
    )
    if record.get("target_provision_receipt"):
        changes[
            ("cleanuparr", "instances", record["target_instance"], "auto_setup")
        ] = present(bool(record.get("target_intended_auto_setup", True)))
    for path in list(changes):
        if path[-1] == "use_cleanuparr":
            changes[path] = present(True)
        elif path[-1] == "use_neutarr":
            changes[path] = present(False)
    return changes


def _rollback_changes(manager, record):
    changes = configuration_changes(manager, _persistence_paths(record))
    changes[("neutarr", "instances", record["source_instance"], "enabled")] = present(
        record["source_enabled"]
    )
    target_base = ("cleanuparr", "instances", record["target_instance"])
    original = record["target_settings"]
    changes[(*target_base, "arr_instances")] = (
        present(original["arr_instances"])
        if "arr_instances" in original
        else {"present": False}
    )
    if record.get("target_provision_receipt"):
        changes[(*target_base, "auto_setup")] = present(
            original.get("auto_setup", False)
        )
    for identity, fields in record.get("source_attachments", {}).items():
        family, separator, name = identity.partition(".")
        base = (family, "instances", name) if separator else (family,)
        for field, value in fields.items():
            changes[(*base, field)] = (
                present(value) if value is not None else {"present": False}
            )
    return changes


def prepare_transition(
    manager,
    handler,
    source_instance,
    target_instance,
    source_fingerprint,
    *,
    directory=None,
    client_factory=None,
    updater=None,
    target_fingerprint=None,
    target_mode=None,
    prepared_id=None,
    recover_removed_target=False,
    recovery_fingerprint=None,
    confirm_removed_target_recreation=False,
):
    with service_start_admission(handler, target_instance or "Cleanuparr transition"):
        return _prepare_transition_admitted(
            manager,
            handler,
            source_instance,
            target_instance,
            source_fingerprint,
            directory=directory,
            client_factory=client_factory,
            updater=updater,
            target_fingerprint=target_fingerprint,
            target_mode=target_mode,
            prepared_id=prepared_id,
            recover_removed_target=recover_removed_target,
            recovery_fingerprint=recovery_fingerprint,
            confirm_removed_target_recreation=confirm_removed_target_recreation,
        )


def _prepare_transition_admitted(
    manager,
    handler,
    source_instance,
    target_instance,
    source_fingerprint,
    *,
    directory=None,
    client_factory=None,
    updater=None,
    target_fingerprint=None,
    target_mode=None,
    prepared_id=None,
    recover_removed_target=False,
    recovery_fingerprint=None,
    confirm_removed_target_recreation=False,
):
    with _LOCK:
        if recover_removed_target and (
            confirm_removed_target_recreation is not True or not recovery_fingerprint
        ):
            raise TransitionConflict(
                "Review and explicitly confirm recreation of this removed failed target before preparation."
            )
        if target_mode is not None and not target_fingerprint:
            raise TransitionConflict(
                "Preview and accept the target fingerprint before managed creation or explicit reuse."
            )
        plan = preview_transition(
            manager.config,
            source_instance,
            target_instance,
            target_mode=target_mode,
            directory=directory,
            manager=manager,
            handler=handler,
            recover_removed_target=recover_removed_target,
            current_attempt=prepared_id,
        )
        if plan["source_fingerprint"] != source_fingerprint:
            raise TransitionConflict(
                "NeutArr changed since preview; review a fresh preview."
            )
        source, documents, connections, _, _ = _source(
            manager.config, source_instance, manager=manager
        )
        queued = {}
        if prepared_id is not None:
            queued = read_ownership(_path(prepared_id, directory=directory))
            if (
                queued.get("source_instance") != source_instance
                or queued.get("target_instance") != plan["target_instance"]
                or queued.get("source_fingerprint") != source_fingerprint
            ):
                raise TransitionConflict(
                    "The retained queued preparation does not match this source and target."
                )
            queued["phase"] = "installing_target"
            write_ownership(_path(prepared_id, directory=directory), queued)
        if recover_removed_target:
            from utils.cleanuparr_transition_recovery import reserve_recreation

            reserve_recreation(
                manager,
                handler,
                source_instance,
                plan["target_instance"],
                directory or _DIRECTORY,
                source_fingerprint=source_fingerprint,
                target_fingerprint=target_fingerprint,
                recovery_fingerprint=recovery_fingerprint,
                current_attempt=prepared_id,
            )
        kwargs = {"client_factory": client_factory} if client_factory else {}
        target_instance, target, creation, target_receipt = provision_target(
            manager,
            handler,
            updater,
            source_instance,
            plan["target_instance"],
            target_fingerprint,
            directory or _DIRECTORY,
            target_mode=target_mode,
            configuration_identities=_configuration_identities(
                source_instance,
                plan["target_instance"],
                [item["mapping"] for item in connections],
            ),
            **kwargs,
        )
        plan.update(
            target_instance=target_instance,
            target_process_name=target["process_name"],
            target_creation=creation,
            target_fingerprint=creation["fingerprint"],
        )
        if (
            _source(manager.config, source_instance, manager=manager)[4]
            != source_fingerprint
        ):
            raise TransitionConflict(
                "NeutArr settings changed while the target was installing. The source remains untouched; preview again before configuring its replacement."
            )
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
        retained = transition_status(
            source_instance=source_instance, directory=directory
        )
        if (
            retained.get("status") == "prepared"
            and retained.get("target_instance") == target_instance
            and retained.get("source_fingerprint") == source_fingerprint
        ):
            saved = read_ownership(_path(retained["prepared_id"], directory=directory))
            if target_identity_matches(
                target, saved.get("target_identity")
            ) and fingerprint(policies) == fingerprint(saved.get("native_prepared")):
                return retained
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
        identifier = prepared_id or uuid.uuid4().hex
        record = {
            **plan,
            **{
                key: queued[key]
                for key in ("background_job", "retry_of", "worker_owner", "queued_at")
                if key in queued
            },
            "prepared_id": identifier,
            "status": "preparing",
            "phase": "native_connections",
            "updated_at": time.time(),
            "native_before": policies,
            "source_documents": documents,
            "source_enabled": bool(source.get("enabled")),
            "source_settings": copy.deepcopy(source),
            "source_running": _running(handler, source["process_name"]),
            "target_identity": fingerprint(target),
            "target_settings": copy.deepcopy(target),
            "target_provision_receipt": str(target_receipt) if target_receipt else None,
            "target_intended_auto_setup": (
                read_ownership(target_receipt).get("auto_setup_after_cutover", True)
                if target_receipt
                else None
            ),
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
        record["configuration_guard"] = capture_configuration(
            manager,
            _persistence_paths(record),
            identities=_configuration_identities(
                source_instance, target_instance, record["mappings"]
            ),
            known_identities=provisioned_configuration_identities(
                manager, source_instance, target_instance, target_receipt
            ),
        )
        write_ownership(record_path, record)
        try:
            initialize_safe_policy(client)
            for item in connections:
                native, _changed = reconcile_connection(
                    client, ownership, item["identity"], item["app"], item["body"]
                )
                rollback_disabled = (
                    read_ownership(target_receipt).get("rollback_disabled_ids", [])
                    if target_receipt
                    else []
                )
                if (
                    native.get("id") in rollback_disabled
                    and item["body"].get("enabled")
                    and not native.get("enabled")
                ):
                    native = _object(
                        _request(
                            client,
                            "PUT",
                            f"/api/configuration/{item['app']}/instances/{native['id']}",
                            item["body"],
                        )
                    )
                write_native_ownership(ownership_path, ownership)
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
            record["phase"] = "prepared"
            record["checks"].append(
                {"key": "native_connection_tests", "status": "passed"}
            )
        except Exception:
            record["status"] = "prepare_failed"
            record["phase"] = "native_connections_failed"
            record["updated_at"] = time.time()
            write_ownership(record_path, record)
            raise
        record["updated_at"] = time.time()
        write_ownership(record_path, record)
        if target_receipt:
            update_provision_receipt(
                source_instance,
                target_instance,
                directory or _DIRECTORY,
                target,
                "prepared",
                identifier,
            )
        return _public(record)


def _status_view(record, directory, configuration=None, manager=None):
    if record.get("background_job"):
        from utils.cleanuparr_transition_jobs import status_snapshot

        record = status_snapshot(record, directory=directory or _DIRECTORY)
    if record.get("status") == "preparing":
        provisioning = provision_status(
            record.get("source_instance"),
            directory or _DIRECTORY,
        )
        if provisioning and provisioning.get("target_instance") == record.get(
            "target_instance"
        ):
            record = {
                **record,
                "phase": provisioning["target_creation"].get(
                    "stage", record.get("phase")
                ),
            }
    if record.get("status") in {"prepare_failed", "interrupted"}:
        record = {**record, "can_retry": False, "retryable": False}
        if configuration is not None:
            try:
                if (
                    _source(configuration, record["source_instance"], manager=manager)[
                        4
                    ]
                    != record["source_fingerprint"]
                ):
                    raise TransitionConflict("The source changed after this attempt.")
                _name, _settings, proposal, receipt = target_proposal(
                    configuration,
                    record["source_instance"],
                    record["target_instance"],
                    directory or _DIRECTORY,
                    manager=manager,
                    target_mode=record.get("target_mode"),
                )
                if manager is not None:
                    identities = _configuration_identities(
                        record["source_instance"],
                        record["target_instance"],
                        record.get("mappings", []),
                    )
                    if (
                        retained_target_guard(
                            manager,
                            receipt,
                            record["source_instance"],
                            record["target_instance"],
                            identities,
                        )
                        is None
                    ):
                        capture_configuration(manager, (), identities=identities)
                if proposal["fingerprint"] != record.get("target_fingerprint") and (
                    not receipt
                    or receipt.get("proposal_identity")
                    != record.get("target_fingerprint")
                ):
                    raise TransitionConflict("The accepted target proposal changed.")
                record.update(
                    can_retry=True,
                    retryable=True,
                    fresh_preview_required=False,
                    retry_payload={
                        key: record.get(key)
                        for key in (
                            "source_instance",
                            "target_instance",
                            "target_mode",
                            "source_fingerprint",
                            "target_fingerprint",
                        )
                    },
                )
            except CleanuparrSetupError as error:
                record.update(fresh_preview_required=True, error=str(error))
            except (OSError, ValueError, TypeError, KeyError):
                record.update(
                    fresh_preview_required=True,
                    error="Source or target identity changed after this attempt. Obtain a fresh preview; retained source and target state were not changed.",
                )
    return _public(record)


def transition_status(
    prepared_id=None,
    *,
    source_instance=None,
    directory=None,
    configuration=None,
    manager=None,
):
    if prepared_id:
        record = read_ownership(_path(prepared_id, directory=directory))
        if not record:
            raise TransitionConflict("The retained transition was not found.")
        return _status_view(record, directory, configuration, manager)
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
        provisioning = provision_status(source_instance, directory or _DIRECTORY)
        if provisioning is not None:
            return provisioning
        return {
            "protocol_version": 1,
            "status": "not_started",
            "source_instance": source_instance,
            "source_preserved": True,
        }
    return _status_view(
        max(records, key=lambda item: item.get("updated_at", 0)),
        directory,
        configuration,
        manager,
    )


def _native_root_url_equivalent(actual, expected):
    if not isinstance(actual, str) or not isinstance(expected, str):
        return False
    if actual == expected + "/":
        root, serialized = expected, actual
    elif expected == actual + "/":
        root, serialized = actual, expected
    else:
        return False
    try:
        plain, slash = urlsplit(root), urlsplit(serialized)
        port = plain.port
    except ValueError:
        return False
    return (
        plain.scheme in {"http", "https"}
        and bool(plain.netloc)
        and bool(plain.hostname)
        and plain.username is None
        and plain.password is None
        and (port is None or 1 <= port <= 65535)
        and plain.path == ""
        and slash.path == "/"
        and not plain.query
        and not slash.query
        and not plain.fragment
        and not slash.fragment
    )


def _prepared_connection_matches(native, expected):
    if not native or native.get("enabled") != expected["enabled"]:
        return False
    current = _connection_public(
        native, credential_digests=_credential_digests(expected)
    )
    reviewed = _connection_public(expected)
    if current == reviewed:
        return True
    # Native v2.11.3 creates System.Uri and returns Uri.ToString(): an empty
    # HTTP(S) path becomes '/'. Keep legacy ownership fingerprints untouched;
    # only this already-prepared comparison admits that exact serialization.
    actual_url, expected_url = current.pop("url"), reviewed.pop("url")
    return current == reviewed and _native_root_url_equivalent(actual_url, expected_url)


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
    with service_start_admission(handler, "Cleanuparr transition cutover"):
        return _cutover_transition_admitted(
            manager,
            handler,
            prepared_id,
            source_fingerprint,
            confirm_policy_review,
            directory=directory,
            client_factory=client_factory,
        )


def _cutover_transition_admitted(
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
        source, _, _, _, identity = _source(
            manager.config, record["source_instance"], manager=manager
        )
        if (
            source_fingerprint != record["source_fingerprint"]
            or identity != source_fingerprint
        ):
            raise TransitionConflict(
                "The source changed after preparation; prepare a fresh transition."
            )
        target = _instance(manager.config, "cleanuparr", record["target_instance"])
        if not target_identity_matches(target, record["target_identity"]):
            raise TransitionConflict("The target identity changed after preparation.")
        guard = _configuration_guard(manager, record)
        validate_changes(manager, guard, _cutover_changes(manager, record))
        kwargs = {"client_factory": client_factory} if client_factory else {}
        client, ownership_path, ownership = authenticated_client(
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
            if not _prepared_connection_matches(native, item["body"]):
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
        source_process = _managed_process(handler, source["process_name"])
        if source_process is None:
            raise TransitionConflict(
                "The exact managed NeutArr process is unavailable for physical shutdown verification. Target searches remain paused; review source recovery before cutover."
            )
        source_group = _source_group_id(source_process)
        record["status"] = "cutting_over"
        record["source_stop_identity"] = {
            "pid": source_process.pid,
            "process_group": source_group,
        }
        record["source_stop_attempted"] = False
        write_ownership(path, record)
        stopped = False
        try:
            if _managed_process(handler, source["process_name"]) is not source_process:
                raise TransitionConflict(
                    "The managed NeutArr process changed before shutdown. Target searches remain paused."
                )
            record["source_stop_attempted"] = True
            write_ownership(path, record)
            try:
                result = handler.stop_process(source["process_name"])
            except Exception:
                raise TransitionConflict(
                    "NeutArr shutdown reported an error. Physical shutdown evidence is retained and target searches remain paused; inspect status before explicit recovery."
                ) from None
            proof = _observe_source_stop(handler, source_process, source_group, source)
            stopped = proof["stopped"]
            record["source_stop_evidence"] = proof
            record["source_stopped"] = stopped
            if not _accepted_stop(result) or not stopped:
                raise TransitionConflict(
                    "NeutArr shutdown or complete process-group closure could not be verified; target searches remain paused."
                )
            if (
                _source(manager.config, record["source_instance"], manager=manager)[4]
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
            save_owned_configuration(
                manager,
                _persistence_paths(record),
                guard=guard,
                journal=lambda _guard: write_ownership(path, record),
            )
            if record.get("target_provision_receipt"):
                update_provision_receipt(
                    record["source_instance"],
                    record["target_instance"],
                    directory or _DIRECTORY,
                    target,
                    "cutting_over",
                    prepared_id,
                )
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
            ownership["search_initialized"] = True
            write_native_ownership(ownership_path, ownership)
            if record.get("target_provision_receipt"):
                target["auto_setup"] = bool(
                    record.get("target_intended_auto_setup", True)
                )
                record["target_cutover_identity"] = fingerprint(target)
                write_ownership(path, record)
                save_owned_configuration(
                    manager,
                    _persistence_paths(record),
                    guard=guard,
                    journal=lambda _guard: write_ownership(path, record),
                )
                update_provision_receipt(
                    record["source_instance"],
                    record["target_instance"],
                    directory or _DIRECTORY,
                    target,
                    "cutover_complete",
                    prepared_id,
                )
        except Exception:
            # Once activation was attempted, a network error does not prove it
            # failed. Keep source stopped until explicit rollback pauses target.
            record["status"] = "cutover_failed"
            proof = _observe_source_stop(handler, source_process, source_group, source)
            record["source_stop_evidence"] = proof
            record["source_stopped"] = proof["stopped"]
            record["updated_at"] = time.time()
            write_ownership(path, record)
            raise
        record["updated_at"] = time.time()
        write_ownership(path, record)
        return _public(record)


def rollback_transition(
    manager, handler, prepared_id, *, directory=None, client_factory=None
):
    with service_start_admission(handler, "Cleanuparr transition rollback"):
        return _rollback_transition_admitted(
            manager,
            handler,
            prepared_id,
            directory=directory,
            client_factory=client_factory,
        )


def _rollback_transition_admitted(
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
        if not record.get("target_identity"):
            raise TransitionConflict(
                "Target preparation has not reached a reversible handover yet. NeutArr remains unchanged; inspect preparation status and explicitly retry if needed."
            )
        source = _instance(manager.config, "neutarr", record["source_instance"])
        target = _instance(manager.config, "cleanuparr", record["target_instance"])
        if not any(
            target_identity_matches(target, identity)
            for identity in (
                record["target_identity"],
                record.get("target_cutover_identity"),
            )
        ) or fingerprint(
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
        guard = _configuration_guard(manager, record)
        kwargs = {"client_factory": client_factory} if client_factory else {}
        client, _, _state = authenticated_client(
            record["target_instance"], target, **kwargs
        )
        # Explicit native pause and readback must succeed before source restart.
        initialize_safe_policy(client)
        _assert_paused(client)
        validate_changes(
            manager,
            guard,
            _rollback_changes(manager, record),
            owned_ram_changes=bool(guard.get("pending")),
        )
        disabled = []
        for item in record["native_connections"]:
            route = f"/api/configuration/{item['app']}"
            rows = _rows(_object(_request(client, "GET", route)).get("instances"))
            native = next((row for row in rows if row.get("id") == item["id"]), None)
            if native is not None and native.get("enabled"):
                _request(
                    client,
                    "PUT",
                    f"{route}/instances/{item['id']}",
                    {**native, "enabled": False},
                )
                disabled.append(item["id"])
            readback = _rows(_object(_request(client, "GET", route)).get("instances"))
            if any(
                row.get("id") == item["id"] and row.get("enabled") for row in readback
            ):
                raise TransitionConflict(
                    "A replacement connection remains active; source restart was withheld until rollback can be verified."
                )
        if record.get("target_provision_receipt"):
            mark_rollback_links(
                record["source_instance"],
                record["target_instance"],
                directory or _DIRECTORY,
                disabled,
            )
        restart_needed = _rollback_restart_needed(record, handler, source)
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
        if record.get("target_provision_receipt"):
            target["auto_setup"] = record["target_settings"].get("auto_setup", False)
        save_owned_configuration(
            manager,
            _persistence_paths(record),
            guard=guard,
            journal=lambda _guard: write_ownership(path, record),
        )
        if restart_needed:
            ok, _error = handler.start_process(source["process_name"])
            if not ok:
                raise TransitionConflict(
                    "Target is paused and source enablement is restored, but NeutArr restart needs operator attention."
                )
        record["status"] = "rolled_back"
        if record.get("target_provision_receipt"):
            update_provision_receipt(
                record["source_instance"],
                record["target_instance"],
                directory or _DIRECTORY,
                target,
                "rolled_back",
                prepared_id,
            )
        record["updated_at"] = time.time()
        write_ownership(path, record)
        return _public(record)
