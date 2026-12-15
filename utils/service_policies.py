"""Scoped presentation and compare-and-set edits of existing service policies."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import threading

from jsonschema import ValidationError, validate

from utils.infinidysk_migration_admission import (
    INFINIDYSK_MIGRATION_ADMISSION_LOCK,
    infinidysk_namespace_migration_active,
    infinidysk_postgres_migration_active,
)

_LOCK = threading.RLock()
_GENERATION = secrets.token_hex(32)
CONTEXT_ID = hashlib.sha256(f"service-policies:{_GENERATION}".encode()).hexdigest()
RESTART_DEFAULTS = {
    "enabled": False,
    "restart_on_unhealthy": True,
    "healthcheck_interval": 30,
    "unhealthy_threshold": 3,
    "max_restarts": 3,
    "window_seconds": 300,
    "backoff_seconds": [5, 15, 45, 120],
    "grace_period_seconds": 30,
}
_OVERRIDES = set(RESTART_DEFAULTS) - {"enabled"}
_UPDATE_FIELDS = {
    "enabled": "auto_update",
    "mode": "auto_update_mode",
    "interval_hours": "auto_update_interval",
    "start_time": "auto_update_start_time",
}
_SOURCE_FIELDS = (
    "pinned_version",
    "commit_sha",
    "branch_enabled",
    "branch",
    "release_version_enabled",
    "release_version",
    "repo_owner",
    "repo_name",
    "runtime_generation",
)


class ServicePolicyError(ValueError):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def _revision(value):
    data = json.dumps(
        [_GENERATION, value], sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _schema_at(schema, path):
    for part in path:
        properties = schema.get("properties", {})
        if part in properties:
            schema = properties[part]
            continue
        candidates = [
            value
            for pattern, value in schema.get("patternProperties", {}).items()
            if re.search(pattern, part)
        ]
        if len(candidates) != 1:
            return {}
        schema = candidates[0]
    return schema


def _at(config, path):
    for key in path:
        config = config[key]
    return config


def _identity(path):
    if len(path) == 2 and path[0] == "dumb":
        return f"dumb_{path[1]}", None
    if len(path) == 3 and path[1] == "instances":
        return path[0], path[2]
    return path[0], None


def _normalized_name(value):
    return str(value or "").strip().casefold()


def _boolean(value):
    if type(value) is not bool:
        raise ServicePolicyError("A policy switch must be a boolean.")


def _restart_value(key, value):
    if key in {"enabled", "restart_on_unhealthy"}:
        _boolean(value)
    elif key == "backoff_seconds":
        if not isinstance(value, list) or len(value) > 32:
            raise ServicePolicyError("Backoff accepts at most 32 durations.")
        for duration in value:
            _number(duration, minimum=0)
    elif key in {"max_restarts", "unhealthy_threshold"}:
        if type(value) is not int or value < (1 if key == "unhealthy_threshold" else 0):
            raise ServicePolicyError("Check the restart count or threshold.")
    else:
        _number(value, minimum=0, exclusive=key == "healthcheck_interval")


def _number(value, *, minimum, exclusive=False):
    if (
        type(value) not in {int, float}
        or not math.isfinite(value)
        or value < minimum
        or (exclusive and value == minimum)
    ):
        raise ServicePolicyError("Policy durations must be finite and in range.")


class ServicePolicies:
    def __init__(self, manager, updater):
        self.manager = manager
        self.updater = updater

    def _restart(self, config):
        return config.get("dumb", {}).get("auto_restart", {})

    def _entries(self, config, path=()):
        if not isinstance(config, dict):
            return
        fields = _schema_at(self.manager.schema, path).get("properties", {})
        managed_path = (
            len(path) == 1
            or (len(path) == 2 and path[0] == "dumb")
            or (len(path) == 3 and path[1] == "instances")
        )
        if (
            managed_path
            and "process_name" in config
            and {"process_name", "enabled"} <= fields.keys()
            and ("command" in fields or path == ("dumb", "api_service"))
        ):
            yield path, config
            return
        for key, value in config.items():
            if isinstance(value, dict):
                yield from self._entries(value, (*path, key))

    def _read_disk(self):
        try:
            raw = json.loads(Path(self.manager.file_path).read_text())
            if not isinstance(raw, dict):
                raise ValueError("Invalid configuration")
            # Existing identity compatibility, without copying live configuration
            # or normalizing unrelated temporary settings into durable state.
            raw = self.manager._map_infinidysk_identity(raw, "infinidysk")
            return self.manager._map_infinidysk_tokens(raw, "infinidysk")
        except (OSError, ValueError, TypeError):
            raise ServicePolicyError(
                "Saved configuration is unavailable. Review storage before editing policies.",
                503,
            ) from None

    def _defaults(self, config, disk):
        restart = self._restart(config)
        values = {
            key: copy.deepcopy(restart.get(key, default))
            for key, default in RESTART_DEFAULTS.items()
        }
        return {
            "values": values,
            "revision": _revision(
                [
                    values,
                    {key: self._restart(disk).get(key) for key in RESTART_DEFAULTS},
                ]
            ),
            "support": {"auto_restart": True},
        }

    def _row(self, path, config, defaults, disk, *, ambiguous=False):
        key, instance = _identity(path)
        fields = _schema_at(self.manager.schema, path).get("properties", {})
        process_name = config["process_name"]
        restart = self._restart(self.manager.config)
        entry = next(
            (
                entry
                for entry in restart.get("services", [])
                if isinstance(entry, dict)
                and str(entry.get("process_name", "")).strip().lower()
                == str(process_name).strip().lower()
            ),
            None,
        )
        overrides = {
            name: copy.deepcopy(entry[name])
            for name in _OVERRIDES
            if entry is not None and name in entry
        }
        member_enabled = entry is not None and entry.get("enabled", True)
        effective = {**copy.deepcopy(defaults["values"]), **overrides}
        effective["enabled"] = bool(defaults["values"]["enabled"] and member_enabled)
        if key == "silo" and "grace_period_seconds" not in overrides:
            from utils.silo_lifecycle import silo_startup_budget

            effective["grace_period_seconds"] = silo_startup_budget(config)
        support = {
            "auto_update": "auto_update" in config and "auto_update" in fields,
            "auto_update_mode": "auto_update_mode" in fields,
            "auto_update_start_time": "auto_update_start_time" in fields,
            "auto_restart": key != "dumb_api_service" and "command" in fields,
            "logging": {
                field: field in config and field in fields
                for field in ("log_level", "suppress_logging")
            },
        }
        if not support["auto_restart"]:
            effective["enabled"] = False
        policies = {
            "auto_restart": {
                "enabled": bool(member_enabled),
                "configured": entry is not None,
                "overrides": overrides,
                "effective": effective,
            }
        }
        block_reason = None
        if support["auto_update"]:
            policies["auto_update"] = {
                "enabled": bool(config.get("auto_update", False)),
                "mode": config.get("auto_update_mode", "install"),
                "interval_hours": config.get("auto_update_interval", 24),
                "start_time": config.get("auto_update_start_time", "04:00"),
            }
            try:
                block_reason = self.updater._get_update_block_reason(config, key)
                if block_reason not in {
                    None,
                    "commit",
                    "branch",
                    "release",
                    "pinned_version",
                }:
                    block_reason = "unavailable"
            except (AttributeError, TypeError, ValueError):
                block_reason = "unavailable"
        logging = {
            field: config[field]
            for field, supported in support["logging"].items()
            if supported
        }
        if logging:
            policies["logging"] = logging
        try:
            saved = _at(disk, path)
        except (KeyError, TypeError):
            saved = {}
        saved_restart = next(
            (
                item
                for item in self._restart(disk).get("services", [])
                if isinstance(item, dict)
                and str(item.get("process_name", "")).strip().lower()
                == str(process_name).strip().lower()
            ),
            {},
        )
        constraints = {
            "update_blocked": bool(block_reason),
            "update_block_reason": block_reason,
            "update_effect": "reschedule" if config.get("enabled") else "future_start",
            "auto_restart_effect": "live" if support["auto_restart"] else "unsupported",
            "logging_effect": "service_restart",
            "ambiguous_identity": ambiguous,
            "saved_identity_matches": saved.get("process_name") == process_name,
        }
        return {
            "process_name": process_name,
            "config_key": key,
            "instance_name": instance,
            "label": process_name,
            "enabled": bool(config.get("enabled", False)),
            "revision": _revision(
                {
                    "path": path,
                    "process_name": process_name,
                    "enabled": config.get("enabled", False),
                    "policies": policies,
                    "defaults": defaults["values"],
                    "defaults_revision": defaults["revision"],
                    "support": support,
                    "constraints": constraints,
                    "source": {name: config.get(name) for name in _SOURCE_FIELDS},
                    "saved_policy": {
                        "process_name": saved.get("process_name"),
                        "enabled": saved.get("enabled"),
                        "source": {name: saved.get(name) for name in _SOURCE_FIELDS},
                        "fields": {
                            name: saved.get(name)
                            for name in (
                                *_UPDATE_FIELDS.values(),
                                "log_level",
                                "suppress_logging",
                            )
                        },
                        "restart": {
                            name: saved_restart[name]
                            for name in (*RESTART_DEFAULTS, "process_name")
                            if name in saved_restart
                        },
                    },
                }
            ),
            "policies": policies,
            "support": support,
            "constraints": constraints,
        }

    def _snapshot(self):
        disk = self._read_disk()
        defaults = self._defaults(self.manager.config, disk)
        entries = list(self._entries(self.manager.config))
        names = [
            _normalized_name(config.get("process_name")) for _path, config in entries
        ]
        saved_names = [
            _normalized_name(config.get("process_name"))
            for _path, config in self._entries(disk)
        ]
        return {
            "protocol": 1,
            "context_id": CONTEXT_ID,
            "defaults": defaults,
            "services": [
                self._row(
                    path,
                    config,
                    defaults,
                    disk,
                    ambiguous=(
                        names.count(_normalized_name(config["process_name"])) > 1
                        or saved_names.count(_normalized_name(config["process_name"]))
                        > 1
                    ),
                )
                for path, config in entries
            ],
        }

    def get(self):
        with _LOCK, INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            return self._snapshot()

    def _guard(self, key=None):
        if infinidysk_namespace_migration_active() or (
            key in {"infinidysk", "postgres"} and infinidysk_postgres_migration_active()
        ):
            raise ServicePolicyError(
                "Policy edits are unavailable during this migration or recovery hold.",
                409,
            )

    def _changes(self, candidate, path, row, changes):
        if (
            not isinstance(changes, dict)
            or not changes
            or set(changes) - {"auto_update", "auto_restart", "logging"}
        ):
            raise ServicePolicyError("Supply only supported service policy changes.")
        target = _at(candidate, path)
        for group, delta in changes.items():
            if not isinstance(delta, dict) or not delta:
                raise ServicePolicyError("Each policy change must contain fields.")
            if group == "auto_update":
                if not row["support"][group] or set(delta) - set(_UPDATE_FIELDS):
                    raise ServicePolicyError(
                        "Automatic update policy is unsupported for this service or field."
                    )
                for field, value in delta.items():
                    actual = _UPDATE_FIELDS[field]
                    if actual not in _schema_at(self.manager.schema, path).get(
                        "properties", {}
                    ):
                        raise ServicePolicyError(
                            "This update policy field is unsupported."
                        )
                    if field == "enabled":
                        _boolean(value)
                    elif field == "mode" and (
                        not isinstance(value, str)
                        or value not in {"install", "check_only"}
                    ):
                        raise ServicePolicyError(
                            "Select install or check_only update mode."
                        )
                    elif field == "interval_hours":
                        _number(value, minimum=0, exclusive=True)
                    elif field == "start_time" and (
                        not isinstance(value, str)
                        or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)
                    ):
                        raise ServicePolicyError(
                            "Start time must be controller-local HH:MM."
                        )
                    target[actual] = value
            elif group == "logging":
                if set(delta) - {"log_level", "suppress_logging"}:
                    raise ServicePolicyError("Unsupported logging policy field.")
                for field, value in delta.items():
                    if not row["support"]["logging"].get(field):
                        raise ServicePolicyError("This logging policy is unsupported.")
                    if field == "suppress_logging":
                        _boolean(value)
                    elif not isinstance(value, str) or not re.fullmatch(
                        r"[A-Za-z][A-Za-z0-9_]{0,31}", value
                    ):
                        raise ServicePolicyError("Supply a supported log level name.")
                    target[field] = value
            else:
                if not row["support"]["auto_restart"] or set(delta) - {
                    "enabled",
                    "overrides",
                }:
                    raise ServicePolicyError("This restart policy is unsupported.")
                restart = self._restart(candidate)
                services = restart.setdefault("services", [])
                entry = next(
                    (
                        item
                        for item in services
                        if isinstance(item, dict)
                        and str(item.get("process_name", "")).strip().lower()
                        == row["process_name"].strip().lower()
                    ),
                    None,
                )
                if "enabled" in delta:
                    _boolean(delta["enabled"])
                overrides = delta.get("overrides", {})
                if not isinstance(overrides, dict) or set(overrides) - _OVERRIDES:
                    raise ServicePolicyError("Unsupported restart override.")
                if (
                    entry is None
                    and not delta.get("enabled", False)
                    and not any(value is not None for value in overrides.values())
                ):
                    continue
                if entry is None:
                    entry = {"process_name": row["process_name"], "enabled": False}
                    services.append(entry)
                if "enabled" in delta:
                    entry["enabled"] = delta["enabled"]
                for field, value in overrides.items():
                    if value is None:
                        entry.pop(field, None)
                    else:
                        _restart_value(field, value)
                        entry[field] = copy.deepcopy(value)

    def patch(self, request):
        if not isinstance(request, dict) or request.get("persist") is not True:
            raise ServicePolicyError("Explicit persisted policy edits are required.")
        if set(request) - {
            "persist",
            "process_name",
            "expected_revision",
            "changes",
            "expected_defaults_revision",
            "defaults",
        }:
            raise ServicePolicyError("Unsupported policy request fields.")
        process_name = request.get("process_name")
        update_schedule = False
        with _LOCK, INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            before = self.manager.config
            disk = self._read_disk()
            candidate = copy.deepcopy(before)
            disk_candidate = copy.deepcopy(disk)
            defaults = self._defaults(before, disk)
            if process_name is None:
                self._guard()
                if (
                    request.get("changes") is not None
                    or request.get("expected_revision") is not None
                ):
                    raise ServicePolicyError(
                        "Default and service edits must be separate."
                    )
                delta = request.get("defaults")
                if (
                    not isinstance(delta, dict)
                    or not delta
                    or set(delta) - set(RESTART_DEFAULTS)
                ):
                    raise ServicePolicyError("Supply only changed restart defaults.")
                if request.get("expected_defaults_revision") != defaults["revision"]:
                    raise ServicePolicyError(
                        "Restart defaults changed. Reload before saving.", 409
                    )
                for key, value in delta.items():
                    _restart_value(key, value)
                self._restart(candidate).update(copy.deepcopy(delta))
                self._restart(disk_candidate).update(copy.deepcopy(delta))
                target = self._restart(before)
                proposed = self._restart(candidate)
                changed = {
                    key: proposed[key]
                    for key in delta
                    if target.get(key) != proposed[key]
                }
            else:
                if (
                    request.get("defaults") is not None
                    or request.get("expected_defaults_revision") is not None
                ):
                    raise ServicePolicyError(
                        "Default and service edits must be separate."
                    )
                matches = [
                    (path, node)
                    for path, node in self._entries(before)
                    if node.get("process_name") == process_name
                ]
                if not matches:
                    raise ServicePolicyError("Service policy target not found.", 404)
                target_identity = _normalized_name(process_name)
                if len(matches) != 1 or any(
                    sum(
                        _normalized_name(node.get("process_name")) == target_identity
                        for _path, node in self._entries(config)
                    )
                    > 1
                    for config in (before, disk)
                ):
                    raise ServicePolicyError(
                        "Service identity is ambiguous. Review its configured names.",
                        409,
                    )
                path, node = matches[0]
                row = self._row(path, node, defaults, disk)
                self._guard(row["config_key"])
                if request.get("expected_revision") != row["revision"]:
                    raise ServicePolicyError(
                        "Service policies changed. Reload before saving.", 409
                    )
                if not row["constraints"]["saved_identity_matches"]:
                    raise ServicePolicyError(
                        "The saved service identity differs. Review its configuration first.",
                        409,
                    )
                self._changes(candidate, path, row, request.get("changes"))
                self._changes(disk_candidate, path, row, request.get("changes"))
                target, proposed = node, _at(candidate, path)
                changed = {
                    key: value
                    for key, value in proposed.items()
                    if target.get(key) != value
                }
                update_schedule = "auto_update" in request["changes"]
            try:
                validate(candidate, self.manager.schema)
                validate(disk_candidate, self.manager.schema)
            except ValidationError:
                raise ServicePolicyError(
                    "The policy change does not satisfy the current configuration schema."
                ) from None
            restart = self._restart(before)
            proposed_restart = self._restart(candidate)
            old_services = restart.get("services")
            services_changed = old_services != proposed_restart.get("services")
            disk_changed = disk_candidate != disk
            if disk_changed:
                try:
                    self.manager._atomic_write(disk_candidate)
                except Exception:
                    raise ServicePolicyError(
                        "Policy persistence could not be confirmed. Disk may have changed; reload before retrying.",
                        503,
                    ) from None
            target.update(copy.deepcopy(changed))
            if services_changed:
                restart["services"] = copy.deepcopy(proposed_restart["services"])
        effects = {"persisted": bool(disk_changed or changed or services_changed)}
        if update_schedule:
            try:
                success, _message = self.updater.reschedule_auto_update(process_name)
                effects["update_schedule"] = "applied" if success else "retry_required"
            except Exception:
                effects["update_schedule"] = "retry_required"
        result = self.get()
        result["effects"] = effects
        if effects.get("update_schedule") == "retry_required":
            result["warnings"] = [
                "Policy saved, but scheduled update changes could not be applied. Retry scheduling."
            ]
        return result
