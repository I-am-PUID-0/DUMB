"""Current startup readiness is separate from retained boot history."""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import math
import re
import secrets

CURRENT_READINESS_MAX_AGE_SECONDS = 30
MAX_STARTUP_SERVICES = 200
STARTUP_READINESS_FAILURE_KEY = "DUMB"
STARTUP_READINESS_UNVERIFIED_REASON = (
    "Current startup readiness could not be verified before the readiness deadline."
)
_HASH = re.compile(r"[a-f0-9]{64}")


def new_startup_id():
    return secrets.token_hex(32)


def startup_attempt_scope(handler, process_name):
    attempt = getattr(type(handler), "admitted_startup_attempt", None)
    return attempt(handler, process_name) if callable(attempt) else nullcontext()


def startup_failure_fingerprint(failures):
    return hashlib.sha256(
        json.dumps(failures, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def valid_startup_id(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def valid_expected_services(expected, *, allow_empty=False):
    return (
        isinstance(expected, list)
        and (0 if allow_empty else 1) <= len(expected) <= MAX_STARTUP_SERVICES
        and all(
            isinstance(name, str) and name == name.strip() and 0 < len(name) <= 256
            for name in expected
        )
        and expected == sorted(set(expected))
    )


def readiness_service_catalog(configuration):
    """Validate the bounded managed process catalog without starting anything."""
    if not isinstance(configuration, dict):
        raise ValueError("Current service configuration is unavailable.")
    catalog, normalized = {}, set()

    def add(family, instance, entry):
        if not isinstance(entry, dict) or "process_name" not in entry:
            return
        name = entry["process_name"]
        if (
            not valid_expected_services([name])
            or type(entry.get("enabled")) is not bool
        ):
            raise ValueError("Current service identity or enabled state is invalid.")
        identity = name.replace(" ", "").lower()
        if identity in normalized or len(catalog) >= MAX_STARTUP_SERVICES:
            raise ValueError("Current service identities are ambiguous or oversized.")
        normalized.add(identity)
        catalog[name] = (family, instance, entry)

    for family, section in configuration.items():
        if not isinstance(section, dict):
            continue
        if family == "dumb":
            for key in ("api_service", "frontend"):
                add(f"dumb_{key}", None, section.get(key))
        elif "instances" in section:
            if not isinstance(section["instances"], dict):
                raise ValueError("Current service instances are unavailable.")
            for instance, entry in section["instances"].items():
                add(family, instance, entry)
        else:
            add(family, None, section)
    if not catalog:
        raise ValueError("Current service configuration has no managed entries.")
    return catalog


def service_configuration_identity(family, instance, entry):
    return startup_failure_fingerprint([family, instance, entry])


def readiness_roster(boot_expected, catalog, *, stopped=(), managed=()):
    if not valid_expected_services(boot_expected, allow_empty=True):
        raise ValueError("The boot service catalog is invalid.")
    inactive, expected = {}, []
    for name, (_family, _instance, entry) in catalog.items():
        if not entry["enabled"]:
            state, reason = "disabled", "Disabled in the current configuration."
        elif name in managed:
            state, reason = "managed", "This component is managed by another service."
        elif name in stopped:
            state, reason = "stopped", "The managed process was deliberately stopped."
        else:
            expected.append(name)
            continue
        inactive[name] = {"state": state, "reason": reason}
    for name in set(boot_expected) - set(catalog):
        inactive[name] = {
            "state": "removed",
            "reason": "No longer present in the current service configuration.",
        }
    if len(inactive) > MAX_STARTUP_SERVICES:
        raise ValueError("The inactive service catalog is oversized.")
    expected.sort()
    selection = {
        "boot_expected_services": boot_expected,
        "expected_services": expected,
        "inactive_services": dict(sorted(inactive.items())),
        "roster_verified": True,
    }
    return {**selection, "roster_sha256": startup_failure_fingerprint(selection)}


def has_roster_proof(value):
    return isinstance(value, dict) and any(
        key in value
        for key in ("boot_expected_services", "roster_verified", "roster_sha256")
    )


def _valid_inactive_services(inactive):
    return (
        isinstance(inactive, dict)
        and len(inactive) <= MAX_STARTUP_SERVICES
        and all(
            valid_expected_services([name])
            and isinstance(row, dict)
            and set(row) == {"state", "reason"}
            and isinstance(row["state"], str)
            and row["state"] in {"disabled", "managed", "stopped", "removed"}
            and isinstance(row["reason"], str)
            and 0 < len(row["reason"]) <= 600
            for name, row in inactive.items()
        )
    )


def roster_proof_matches(snapshot, context):
    if not isinstance(snapshot, dict) or not isinstance(context, dict):
        return False
    digest = context.get("roster_sha256")
    return (
        context.get("roster_verified") is True
        and snapshot.get("roster_verified") is True
        and isinstance(digest, str)
        and _HASH.fullmatch(digest) is not None
        and snapshot.get("roster_sha256") == digest
        and valid_expected_services(context.get("expected_services"), allow_empty=True)
        and valid_expected_services(
            context.get("boot_expected_services"), allow_empty=True
        )
        and _valid_inactive_services(context.get("inactive_services"))
        and snapshot.get("expected_services") == context["expected_services"]
        and snapshot.get("boot_expected_services") == context["boot_expected_services"]
        and startup_failure_fingerprint(
            {
                "boot_expected_services": context["boot_expected_services"],
                "expected_services": context["expected_services"],
                "inactive_services": context["inactive_services"],
                "roster_verified": True,
            }
        )
        == digest
    )


def current_readiness_state(
    phase, expected, failures, services, *, boot_expected=None, roster_verified=None
):
    if phase == "recovery_required":
        return "recovery_required"
    if phase == "shutting_down":
        return "shutting_down"
    if phase not in {"ready", "degraded"}:
        return "starting"
    if roster_verified is False:
        return "unknown"
    if not valid_expected_services(
        expected, allow_empty=roster_verified is True
    ) or not isinstance(failures, dict):
        return "unknown"
    known = set(expected)
    if roster_verified is True:
        if not valid_expected_services(boot_expected, allow_empty=True):
            return "unknown"
        known.update(boot_expected)
    # A later healthy scan can recover this exact aggregate timeout. Other
    # non-roster failures must continue to keep the startup degraded.
    if any(
        name not in known
        and not (
            name == STARTUP_READINESS_FAILURE_KEY
            and failures[name] == STARTUP_READINESS_UNVERIFIED_REASON
        )
        for name in failures
    ):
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


def snapshot_context_matches(snapshot, context):
    """Return whether scan metadata still matches the active startup context."""
    if not isinstance(snapshot, dict) or not isinstance(context, dict):
        return False
    if (
        has_roster_proof(snapshot) or has_roster_proof(context)
    ) and not roster_proof_matches(snapshot, context):
        return False
    expected = context.get("expected_services")
    failures = context.get("failures")
    return (
        valid_expected_services(expected, allow_empty=True)
        and isinstance(failures, dict)
        and type(snapshot.get("protocol")) is int
        and snapshot["protocol"] == 1
        and snapshot.get("startup_id") == context.get("startup_id")
        and snapshot.get("phase") == context.get("phase")
        and snapshot.get("expected_services") == expected
        and snapshot.get("history_sha256") == startup_failure_fingerprint(failures)
    )


def snapshot_context_is_current(snapshot, context, now):
    """Return whether matching scan metadata is within the aggregate age limit."""
    if not snapshot_context_matches(snapshot, context):
        return False
    checked = snapshot.get("checked_at")
    return (
        type(checked) in {int, float}
        and math.isfinite(checked)
        and -1 <= now - checked <= CURRENT_READINESS_MAX_AGE_SECONDS
    )


def snapshot_service_is_fresh(row, now):
    """Return whether one retained service row contains fresh, valid evidence."""
    if not isinstance(row, dict) or not isinstance(row.get("state"), str):
        return False
    pid = row.get("pid")
    if pid is not None and (type(pid) is not int or pid <= 0):
        return False
    created = row.get("process_created_at")
    if created is not None and (
        type(created) not in {int, float} or not math.isfinite(created) or created <= 0
    ):
        return False
    checked = row.get("checked_at")
    return (
        type(checked) in {int, float}
        and math.isfinite(checked)
        and -1 <= now - checked <= CURRENT_READINESS_MAX_AGE_SECONDS
    )


def snapshot_is_fresh(snapshot, context, now):
    if not snapshot_context_is_current(snapshot, context, now):
        return False
    expected = snapshot["expected_services"]
    services = snapshot.get("services")
    if not isinstance(services, dict) or set(services) != set(expected):
        return False
    return all(snapshot_service_is_fresh(services.get(name), now) for name in expected)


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
