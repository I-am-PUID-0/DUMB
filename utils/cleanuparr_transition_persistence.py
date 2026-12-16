"""Disk-derived transition deltas, separate from effective runtime configuration."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import threading

from jsonschema import ValidationError, validate

from utils.cleanuparr_settings import CleanuparrSetupError
from utils.integration_ownership import fingerprint
from utils.cleanuparr_transition_identity import (
    configuration_identity_matches,
    target_state_identity_matches,
)
from utils.runtime_paths import default_config_file

_LOCK = threading.RLock()
_ARR_GENERATED_INSTALL_DIR = frozenset(
    {"sonarr", "radarr", "lidarr", "prowlarr", "readarr"}
)


def _read(manager):
    from utils.cleanuparr_transition import _read_document

    path = getattr(manager, "file_path", None)
    if not isinstance(path, (str, Path)):
        raise CleanuparrSetupError(
            "The saved controller configuration is unavailable; no migration change was persisted."
        )
    return _read_document(Path(path))


def _effective(manager, raw):
    value = copy.deepcopy(raw)
    canonicalize = getattr(manager, "_canonicalize_runtime_config", None)
    if callable(canonicalize):
        value = canonicalize(value)
    overlay = getattr(manager, "_merge_with_env", None)
    if callable(overlay):
        value = overlay(value)
    return value


def saved_effective_configuration(manager):
    raw, _digest = _read(manager)
    return _effective(manager, raw)


def _state(document, path):
    current = document
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return {"present": False}
        current = current[key]
    return {"present": True, "value": copy.deepcopy(current)}


def _put(document, path, state):
    current = document
    for key in path[:-1]:
        if key not in current:
            if not state["present"]:
                return
            current[key] = {}
        if not isinstance(current[key], dict):
            raise CleanuparrSetupError(
                "An involved configuration path changed shape; obtain a fresh migration preview."
            )
        current = current[key]
    if state["present"]:
        current[path[-1]] = copy.deepcopy(state["value"])
    else:
        current.pop(path[-1], None)


def _node(path):
    return path[:3] if len(path) >= 3 and path[1] == "instances" else path[:1]


def _masked(state, node, paths):
    value = copy.deepcopy(state)
    for path in paths:
        if tuple(path[: len(node)]) != tuple(node):
            continue
        relative = tuple(path[len(node) :])
        if not relative:
            return {"owned_node": True}
        if value["present"]:
            _put(value["value"], relative, {"present": False})
    return value


def _snapshot(manager, raw, paths, identities):
    effective = _effective(manager, raw)
    return {
        "paths": [{"path": list(path), "state": _state(raw, path)} for path in paths],
        "identities": [
            {
                "path": list(path),
                "fingerprint": fingerprint(_state(effective, path)),
                "masked_fingerprint": fingerprint(
                    _masked(_state(effective, path), path, paths)
                ),
                "ram_fingerprint": fingerprint(_state(manager.config, path)),
                "ram_masked_fingerprint": fingerprint(
                    _masked(_state(manager.config, path), path, paths)
                ),
            }
            for path in identities
        ],
    }


def _generated_arr_cache_matches(manager, path, saved, memory):
    """Admit only the startup-added, undeclared ordinary-Arr install cache.

    The native Arr resolver derives this field and never consumes it as an
    operator selection. Keep both complete preimages in the snapshot below:
    this exception is not a projection for later drift or persistence checks.
    """
    if (
        len(path) != 3
        or path[0] not in _ARR_GENERATED_INSTALL_DIR
        or path[1] != "instances"
        or not saved["present"]
        or not memory["present"]
        or not isinstance(saved["value"], dict)
        or not isinstance(memory["value"], dict)
        or "install_dir" in saved["value"]
        or "install_dir" not in memory["value"]
    ):
        return False
    try:
        defaults = json.loads(
            Path(
                getattr(manager, "default_config_path", None) or default_config_file()
            ).read_text()
        )
        template = defaults[path[0]]["instances"]["Default"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(template, dict) or "install_dir" in template:
        return False
    return saved["value"] == {
        key: value for key, value in memory["value"].items() if key != "install_dir"
    }


def capture_configuration(manager, paths, *, identities=(), known_identities=None):
    """Capture only involved disk identities/preimages, before owned RAM edits."""
    paths = list(dict.fromkeys(tuple(path) for path in paths))
    identities = list(
        dict.fromkeys(
            [*(tuple(path) for path in identities), *(_node(path) for path in paths)]
        )
    )
    with _LOCK:
        raw, _digest = _read(manager)
        effective = _effective(manager, raw)
        for path in identities:
            saved, memory = _state(effective, path), _state(manager.config, path)
            if saved == memory or _generated_arr_cache_matches(
                manager, path, saved, memory
            ):
                continue
            known = (known_identities or {}).get(path, ())
            if (
                saved["present"]
                and memory["present"]
                and any(
                    configuration_identity_matches(path, saved["value"], identity)
                    for identity in known
                )
                and any(
                    configuration_identity_matches(path, memory["value"], identity)
                    for identity in known
                )
            ):
                continue
            raise CleanuparrSetupError(
                "An involved source, target or Arr configuration has unsaved or conflicting identity changes. Review that service and obtain a fresh migration preview; unrelated session settings were not saved."
            )
        return {
            "protocol_version": 1,
            "baseline": _snapshot(manager, raw, paths, identities),
        }


def _matches(manager, raw, snapshot):
    if any(_state(raw, row["path"]) != row["state"] for row in snapshot["paths"]):
        return False
    effective = _effective(manager, raw)
    return all(
        target_state_identity_matches(
            row["path"], _state(effective, row["path"]), row["fingerprint"]
        )
        for row in snapshot["identities"]
    )


def validate_configuration(manager, guard, *, owned_ram_changes=False):
    """Check involved identities and exact saved preimages, never unrelated RAM."""
    with _LOCK:
        raw, _digest = _read(manager)
        baseline = guard["baseline"]
        if not _matches(manager, raw, baseline):
            pending = guard.get("pending")
            if not pending or not _matches(manager, raw, pending):
                raise CleanuparrSetupError(
                    "An involved saved configuration changed after review. Migration did not overwrite it; obtain a fresh preview or inspect retained recovery state."
                )
            guard["baseline"] = baseline = pending
            guard.pop("pending", None)
        paths = [row["path"] for row in baseline["paths"]]
        for row in baseline["identities"]:
            state = _state(manager.config, row["path"])
            observed = (
                _masked(state, row["path"], paths) if owned_ram_changes else state
            )
            expected = (
                row.get("ram_masked_fingerprint", row["masked_fingerprint"])
                if owned_ram_changes
                else row.get("ram_fingerprint", row["fingerprint"])
            )
            if not target_state_identity_matches(row["path"], observed, expected):
                raise CleanuparrSetupError(
                    "An involved runtime configuration changed after review. Save or discard only that service's intended edits, then obtain a fresh migration preview."
                )
        return raw


def _candidate(manager, guard, raw, changes):
    candidate = copy.deepcopy(raw)
    paths = {tuple(row["path"]) for row in guard["baseline"]["paths"]}
    if set(changes) != paths:
        raise CleanuparrSetupError(
            "The scoped migration write does not match its reviewed owned paths."
        )
    for path, state in changes.items():
        _put(candidate, path, state)
    effective = _effective(manager, candidate)
    for path, state in changes.items():
        if _state(effective, path) != state:
            raise CleanuparrSetupError(
                "An involved migration field is controlled by an environment variable or Docker secret that conflicts with this change. Review that service's environment selection; no ineffective flag was persisted."
            )
    schema = getattr(manager, "schema", None)
    if isinstance(schema, dict):
        try:
            validate(effective, schema)
        except ValidationError:
            raise CleanuparrSetupError(
                "The scoped migration candidate does not satisfy the controller configuration schema; no change was persisted."
            ) from None
    return candidate


def validate_changes(manager, guard, changes, *, owned_ram_changes=False):
    """Preflight the intended owned delta without changing RAM, files or services."""
    raw = validate_configuration(manager, guard, owned_ram_changes=owned_ram_changes)
    _candidate(manager, guard, raw, changes)


def persist_configuration(manager, guard, *, journal=None):
    """Merge owned fields into fresh disk, retaining a write-ahead recovery proof."""
    with _LOCK:
        paths = [tuple(row["path"]) for row in guard["baseline"]["paths"]]
        identities = [tuple(row["path"]) for row in guard["baseline"]["identities"]]
        changes = {path: _state(manager.config, path) for path in paths}
        for _attempt in range(3):
            raw = validate_configuration(manager, guard, owned_ram_changes=True)
            candidate = _candidate(manager, guard, raw, changes)
            serialize = getattr(manager, "_serialize_config_for_disk", None)
            predicted = serialize(candidate) if callable(serialize) else candidate
            guard["pending"] = _snapshot(manager, predicted, paths, identities)
            if journal is not None:
                journal(guard)
            fresh, _digest = _read(manager)
            if fresh != raw:
                continue
            writer = getattr(manager, "_atomic_write", None)
            if not callable(writer):
                raise CleanuparrSetupError(
                    "The controller's scoped atomic writer is unavailable; no whole configuration save was attempted."
                )
            try:
                guard["write_attempted"] = True
                writer(candidate)
            except Exception:
                raise CleanuparrSetupError(
                    "Scoped migration persistence could not be confirmed. Disk may have changed; retained recovery evidence must be checked before retrying."
                ) from None
            saved, _digest = _read(manager)
            if not _matches(manager, saved, guard["pending"]):
                raise CleanuparrSetupError(
                    "The owned migration write could not be read back. Preserve retained recovery evidence and review the involved services before retrying."
                )
            guard["baseline"] = guard.pop("pending")
            guard.pop("write_attempted", None)
            if journal is not None:
                journal(guard)
            return
        raise CleanuparrSetupError(
            "Controller configuration kept changing during the scoped migration write. Unrelated changes were retained; retry after reviewing the involved services."
        )


def present(value):
    return {"present": True, "value": copy.deepcopy(value)}


def configuration_changes(manager, paths):
    return {tuple(path): _state(manager.config, path) for path in paths}
