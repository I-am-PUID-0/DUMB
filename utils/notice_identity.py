"""Stable presentation identities; never operational acknowledgements."""

import hashlib
import json


def _text(value, limit=1024):
    return value.strip() if isinstance(value, str) and 0 < len(value) <= limit else None


def update_notice_preference_key(status, process_entry=None):
    """Identify release/build/event changes without using polling timestamps.

    Existing public notice IDs remain unchanged for older dashboards. An
    unidentified target has no durable preference key: a timestamp fallback
    must not turn repeated checks into new events or hide a different release.
    """
    if not isinstance(status, dict):
        return None
    entry = process_entry if isinstance(process_entry, dict) else {}
    kind = _text(status.get("type"))
    state = _text(status.get("status"))
    if state in {"update_available", "blocked"}:
        kind = "available"
    event_id = _text(status.get("id"), 4096)
    if kind in {"info", "applied"} and event_id:
        identity = {"kind": kind, "event": event_id}
    else:
        service = _text(entry.get("config_key")) or _text(
            status.get("process_name") or entry.get("process_name")
        )
        target = _text(status.get("available_version")) or _text(
            status.get("current_version")
        )
        if not service or not target or target.lower() in {"unknown", "latest", "dev"}:
            return None
        identity = {
            "kind": kind or "status",
            "service": service,
            "state": state,
            "target": target,
            "target_kind": _text(status.get("configured_target_kind")),
        }
        if kind == "available" and _text(status.get("major_update_version")):
            identity["major"] = _text(status["major_update_version"])
        if kind == "applied":
            applied = status.get("applied_at")
            if type(applied) is not int or applied <= 0:
                return None
            identity.update(
                applied_at=applied,
                previous=_text(status.get("previous_version")),
            )
        elif kind == "info":
            identity["message"] = _text(status.get("message"), 8192)
    raw = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "update:v1:" + hashlib.sha256(raw).hexdigest()
