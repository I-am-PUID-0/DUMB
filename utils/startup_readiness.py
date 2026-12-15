"""Current startup readiness is separate from retained boot history."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets

CURRENT_READINESS_MAX_AGE_SECONDS = 30
MAX_STARTUP_SERVICES = 200
_HASH = re.compile(r"[a-f0-9]{64}")


def new_startup_id():
    return secrets.token_hex(32)


def startup_failure_fingerprint(failures):
    return hashlib.sha256(
        json.dumps(failures, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def valid_startup_id(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def valid_expected_services(expected):
    return (
        isinstance(expected, list)
        and 0 < len(expected) <= MAX_STARTUP_SERVICES
        and all(
            isinstance(name, str) and name == name.strip() and 0 < len(name) <= 256
            for name in expected
        )
        and expected == sorted(set(expected))
    )


def current_readiness_state(phase, expected, failures, services):
    if phase == "recovery_required":
        return "recovery_required"
    if phase == "shutting_down":
        return "shutting_down"
    if phase not in {"ready", "degraded"}:
        return "starting"
    if not valid_expected_services(expected) or not isinstance(failures, dict):
        return "unknown"
    if any(name not in expected for name in failures):
        return "degraded"
    if not isinstance(services, dict) or set(services) != set(expected):
        return "unknown"
    for name in expected:
        row = services[name]
        if not isinstance(row, dict) or row.get("state") != "ready":
            return "degraded"
        if type(row.get("pid")) is not int or row["pid"] <= 0:
            return "unknown"
        created = row.get("process_created_at")
        if (
            type(created) not in {int, float}
            or not math.isfinite(created)
            or created <= 0
        ):
            return "unknown"
    return "ready"


def snapshot_is_fresh(snapshot, context, now):
    if not isinstance(snapshot, dict):
        return False
    checked = snapshot.get("checked_at")
    return (
        type(snapshot.get("protocol")) is int
        and snapshot["protocol"] == 1
        and snapshot.get("startup_id") == context["startup_id"]
        and snapshot.get("phase") == context["phase"]
        and snapshot.get("expected_services") == context["expected_services"]
        and snapshot.get("history_sha256")
        == startup_failure_fingerprint(context["failures"])
        and type(checked) in {int, float}
        and math.isfinite(checked)
        and -1 <= now - checked <= CURRENT_READINESS_MAX_AGE_SECONDS
    )


def startup_history_subject(context, generation):
    if not context["failures"]:
        return None
    return hashlib.sha256(
        json.dumps(
            [
                "startup-history-v1",
                context["startup_id"],
                context["revision"],
                generation,
                startup_failure_fingerprint(context["failures"]),
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
