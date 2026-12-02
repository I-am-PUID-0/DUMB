"""Bounded Silo startup observation and schema-aware recovery receipts.

Native migration waits, Goose execution and audit-index creation have separate
budgets. Bootstrap and the automatic pre-migration backup are cancellation-only;
DUMB's deadline therefore stops observation, never a still-migrating child.
"""

from __future__ import annotations

from functools import wraps
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
import threading

from utils.private_files import atomic_write_private_text, read_private_text

RECEIPT_ROOT = Path("/config/silo-updates")
MAX_STARTUP_SECONDS = 7 * 24 * 60 * 60
_RECEIPT_LOCK = threading.RLock()
_DURATION = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")
_UNITS = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 0.001,
    "s": 1,
    "m": 60,
    "h": 3600,
}


class SiloRecoveryRequired(ValueError):
    pass


def _serialized(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        with _RECEIPT_LOCK:
            return function(*args, **kwargs)

    return guarded


def _duration(value, default):
    text = str(value or "").strip()
    if not text:
        return default
    if text in {"0", "+0", "-0"}:
        return 0
    sign = -1 if text.startswith("-") else 1
    text = text[1:] if text[:1] in {"+", "-"} else text
    position, seconds = 0, 0.0
    for match in _DURATION.finditer(text):
        if match.start() != position:
            return default
        seconds += float(match[1]) * _UNITS[match[2]]
        position = match.end()
    return (
        seconds * sign
        if position == len(text)
        and position
        and math.isfinite(seconds)
        and seconds <= 9223372036
        else default
    )


def silo_startup_budget(config, stabilization_seconds=15):
    explicit = config.get("startup_timeout_seconds", 0)
    if type(explicit) is int and explicit > 0:
        return min(explicit, MAX_STARTUP_SECONDS)
    env = config.get("env") or {}
    wait = _duration(env.get("SILO_MIGRATION_WAIT"), 3600)
    migration = _duration(env.get("SILO_MIGRATE_TIMEOUT"), 1200)
    if wait <= 0 or migration <= 0:
        # An operator can remove native deadlines. Observation remains finite,
        # and timeout preserves the child/database for explicit intervention.
        return 2 * 60 * 60
    return min(
        MAX_STARTUP_SECONDS,
        math.ceil(wait + 2 * migration + 600 + max(0, stabilization_seconds)),
    )


def receipt_path(config):
    root = os.path.realpath(config.get("config_dir") or "/silo")
    return RECEIPT_ROOT / (hashlib.sha256(root.encode()).hexdigest()[:24] + ".json")


def _receipt_root(create=False):
    if create:
        RECEIPT_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not os.path.lexists(RECEIPT_ROOT):
        return
    info = RECEIPT_ROOT.lstat()
    if (
        RECEIPT_ROOT.is_symlink()
        or not RECEIPT_ROOT.is_dir()
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
    ):
        raise SiloRecoveryRequired(
            "Silo's recovery directory must be controller-owned and private; existing recovery records were preserved."
        )


@_serialized
def read_silo_receipt(config):
    _receipt_root()
    path = receipt_path(config)
    if not os.path.lexists(path):
        return {}
    try:
        value = json.loads(
            read_private_text(path, owner_ids=(os.geteuid(),), max_bytes=16384)
        )
    except (OSError, ValueError):
        raise SiloRecoveryRequired(
            "Silo's private recovery receipt is unreadable; review its retained recovery state before starting."
        ) from None
    if (
        not isinstance(value, dict)
        or value.get("format") != 1
        or value.get("status")
        not in {
            "prepared",
            "starting",
            "healthy",
            "activation_failed",
            "configuration_failed",
            "recovery_required",
        }
    ):
        raise SiloRecoveryRequired(
            "Silo's private recovery receipt is invalid; review its retained recovery state before starting."
        )
    return value


@_serialized
def assert_silo_launch_allowed(config):
    if read_silo_receipt(config).get("status") in {"starting", "recovery_required"}:
        raise SiloRecoveryRequired(
            "Silo's previous startup may have changed its database. Review the retained Silo update receipt and restore the matching database/key/runtime if required before clearing recovery state and retrying."
        )


def _installed_commit(config):
    from utils.silo_installer import _metadata, silo_runtime_owned

    runtime = Path(config.get("runtime_dir") or "/opt/silo")
    return (
        str(_metadata(runtime).get("commit_sha") or "")
        if silo_runtime_owned(runtime)
        else ""
    )


@_serialized
def record_silo_phase(
    config, status, *, previous_commit=None, selected_commit=None, reason=""
):
    from utils.logger import redact_sensitive_log_data

    value = read_silo_receipt(config)
    current = _installed_commit(config)
    value.update(
        format=1,
        status=status,
        updated_at=int(time.time()),
        config_dir=str(config.get("config_dir") or "/silo"),
        runtime_dir=str(config.get("runtime_dir") or "/opt/silo"),
        config_fingerprint=hashlib.sha256(
            json.dumps(config, sort_keys=True).encode()
        ).hexdigest(),
        previous_commit_sha=(
            previous_commit
            if previous_commit is not None
            else value.get("previous_commit_sha", current)
        ),
        selected_commit_sha=(
            selected_commit
            if selected_commit is not None
            else value.get("selected_commit_sha", current)
        ),
        native_pre_migration_backup_enabled=str(
            (config.get("env") or {}).get("SILO_BACKUP_ENABLED", "true")
        ).lower()
        == "true",
        automatic_database_rollback=False,
        reason=redact_sensitive_log_data(str(reason))[:1000],
    )
    _receipt_root(create=True)
    atomic_write_private_text(
        receipt_path(config), json.dumps(value, sort_keys=True) + "\n"
    )
    return value


@_serialized
def begin_silo_start(config):
    assert_silo_launch_allowed(config)
    previous = read_silo_receipt(config)
    current = _installed_commit(config)
    if previous.get("status") == "prepared":
        return record_silo_phase(config, "starting")
    return record_silo_phase(
        config, "starting", previous_commit=current, selected_commit=current
    )


@_serialized
def mark_silo_healthy(config):
    if read_silo_receipt(config).get("status") == "starting":
        record_silo_phase(config, "healthy")
