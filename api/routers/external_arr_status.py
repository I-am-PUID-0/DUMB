"""Read-only snapshot of explicitly supplied external Radarr and Sonarr status."""

import fcntl
import inspect
import re
from collections.abc import Iterable, Mapping
from itertools import islice
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

from api.routers.external_connections import PrivateRoute, _principal
from utils import external_connection_policy as policy
from utils.external_arr_snapshot import configured_source

external_arr_status_router = APIRouter(route_class=PrivateRoute)

_CONNECTION_STATES = {
    "unknown",
    "connected",
    "unauthorized",
    "unreachable",
    "identity_mismatch",
    "unavailable",
}
_HEALTH_STATES = {"unknown", "healthy", "issues"}
_HEALTH_COUNTS = ("errors", "warnings", "notices", "other")
_HEALTH_COUNT_BUDGET = 100
_MAX_SERVICE_ROWS = 32
_OPAQUE = re.compile(r"[A-Za-z0-9._~-]{1,128}\Z")
_VERSION = re.compile(r"v?([1-9][0-9]{0,3}(?:\.[0-9]{1,10}){1,3})\Z", re.IGNORECASE)
_UNSAFE_LABEL = re.compile(
    r"(?:[a-z][a-z0-9+.-]*://|\blocalhost\b|[A-Za-z0-9_-]+:\d{1,5}\b|"
    r"\[[0-9A-Fa-f:.%]+\](?::\d{1,5})?|"
    r"(?<![A-Za-z0-9_.-])(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:.%]+"
    r"(?![A-Za-z0-9_.-])|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}|"
    r"(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9_-]{32,})",
    re.IGNORECASE,
)


class SnapshotUnavailable(ValueError):
    """The injected snapshot is absent, unreadable, or outside its contract."""


def _now_utc():
    return datetime.now(timezone.utc)


def _timestamp(value):
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(text)
        except ValueError as error:
            raise SnapshotUnavailable from error
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise SnapshotUnavailable
    try:
        if value.utcoffset() is None:
            raise SnapshotUnavailable
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError) as error:
        raise SnapshotUnavailable from error


def _timestamp_text(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def _freshness(checked_at, now):
    if checked_at is None:
        return "unknown"
    age = (now - checked_at).total_seconds()
    if age < 0:
        return "unknown"
    return "fresh" if age < 60 else "stale"


def _safe_label(value, service_key):
    fallback = "External Radarr" if service_key == "radarr" else "External Sonarr"
    if not isinstance(value, str):
        return fallback
    label = value.strip()
    if (
        not label
        or len(label) > 120
        or not label.isprintable()
        or "/" in label
        or "\\" in label
        or "@" in label
        or _UNSAFE_LABEL.search(label)
    ):
        return fallback
    return label


def _normalized_version(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    match = _VERSION.fullmatch(value.strip())
    return match.group(1) if match else None


def _unknown_health():
    return {
        "status": "unknown",
        "checked_at": None,
        "counts": None,
        "truncated": False,
    }


def _health_snapshot(value):
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise SnapshotUnavailable
    truncated = value.get("truncated", False)
    if type(truncated) is not bool:
        raise SnapshotUnavailable
    raw_counts = value.get("counts")
    if raw_counts is None:
        return _unknown_health()
    if not isinstance(raw_counts, Mapping):
        raise SnapshotUnavailable

    status = value.get("status", "unknown")
    if status not in _HEALTH_STATES:
        raise SnapshotUnavailable
    if status == "unknown":
        return _unknown_health()
    checked_at = _timestamp(value.get("checked_at"))
    if checked_at is None:
        return _unknown_health()

    counts = {}
    remaining = _HEALTH_COUNT_BUDGET
    for name in _HEALTH_COUNTS:
        count = raw_counts.get(name, 0)
        if type(count) is not int or count < 0:
            raise SnapshotUnavailable
        bounded = min(count, remaining)
        if bounded < count:
            truncated = True
        counts[name] = bounded
        remaining -= bounded
    if status == "healthy":
        if sum(counts.values()):
            status = "issues"
        elif truncated:
            # An incomplete zero-count sample cannot establish healthy status.
            return _unknown_health()
    return {
        "status": status,
        "checked_at": _timestamp_text(checked_at),
        "counts": counts,
        "truncated": truncated,
    }


def _service_snapshot(value, now):
    if not isinstance(value, Mapping):
        raise SnapshotUnavailable
    if value.get("external") is not True:
        return None

    service_key = value.get("service_key")
    if service_key not in {"radarr", "sonarr"}:
        return None

    service_id = value.get("id")
    revision = value.get("revision")
    if (
        not isinstance(service_id, str)
        or not _OPAQUE.fullmatch(service_id)
        or not isinstance(revision, str)
        or not _OPAQUE.fullmatch(revision)
    ):
        raise SnapshotUnavailable

    status = value.get("status", "unknown")
    if status not in _CONNECTION_STATES:
        raise SnapshotUnavailable
    checked_at = _timestamp(value.get("checked_at"))
    if checked_at is None and status != "unavailable":
        status = "unknown"

    # Clear previous observations after the final connection state is known.
    connected = status == "connected"
    return {
        "id": service_id,
        "revision": revision,
        "label": _safe_label(value.get("label"), service_key),
        "service_key": service_key,
        "external": True,
        "status": status,
        "version": _normalized_version(value.get("version")) if connected else None,
        "checked_at": _timestamp_text(checked_at),
        "freshness": _freshness(checked_at, now),
        "health": (
            _health_snapshot(value.get("health")) if connected else _unknown_health()
        ),
        "capabilities": {"disconnect": False},
    }


def normalize_snapshot(value, now=None):
    if not isinstance(value, Mapping):
        raise SnapshotUnavailable
    rows = value.get("services")
    if not isinstance(rows, Iterable) or isinstance(
        rows, (Mapping, str, bytes, bytearray, memoryview)
    ):
        raise SnapshotUnavailable
    try:
        bounded_rows = list(islice(iter(rows), _MAX_SERVICE_ROWS + 1))
    except Exception as error:
        raise SnapshotUnavailable from error
    if len(bounded_rows) > _MAX_SERVICE_ROWS:
        raise SnapshotUnavailable
    now = _timestamp(now or _now_utc())
    services = []
    seen = set()
    for row in bounded_rows:
        service = _service_snapshot(row, now)
        if service is None:
            continue
        if service["id"] in seen:
            raise SnapshotUnavailable
        seen.add(service["id"])
        services.append(service)
    return {"services": services}


@external_arr_status_router.get("/external-arr-services")
def external_arr_services(request: Request, principal=Depends(_principal)):
    # Keep the policy lease through the in-memory snapshot read. This endpoint
    # never opens the external registry or credential store.
    with policy.policy_directory() as directory:
        fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
        policy.authorize_snapshot_inspection(directory, principal)
        source = configured_source(request.app)
        if source is None:
            raise HTTPException(503, "External Arr status is unavailable.")
        try:
            snapshot = source.snapshot()
            if inspect.isawaitable(snapshot):
                close = getattr(snapshot, "close", None)
                if callable(close):
                    close()
                raise SnapshotUnavailable
            return normalize_snapshot(snapshot)
        except Exception:
            # Source errors may contain endpoints, credentials or diagnostics.
            raise HTTPException(503, "External Arr status is unavailable.") from None
