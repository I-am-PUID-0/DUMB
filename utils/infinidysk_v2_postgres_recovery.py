"""Recognize an independently completed native switch without replaying it."""

import hashlib
import os
import re
import stat

from utils.infinidysk_migration_admission import (
    InfiniDyskMigrationAdmissionError,
    admit_v2_job,
)
from utils.infinidysk_v2_environment import native_database_environment_url
from utils.infinidysk_v2_postgres import _fingerprint, _target_url
from utils.infinidysk_v2_runtime import _directory

# Compatibility with the original untyped recovery record. No other recovery
# reason (in particular, an unacknowledged POST) grants this authority.
_DISAPPEARED = (
    "Native transfer disappeared; inspect retained evidence before continuing."
)
REVIEW = (
    "PostgreSQL was selected outside DUMB. The destination, saved SQLite copy, "
    "service health or delivery could not be verified. Keep both stores and "
    "the recovery record. Check the service and mount before refreshing status."
)


def _observed_transfer(job, *, cold_start):
    stage = job.get("stage")
    # The native copy keeps running without an open dashboard. The last
    # persisted poll may precede synchronization, or even be the initial
    # POST acknowledgement. Only cold boot may verify this earlier state.
    early = cold_start and stage in ("copying", "verifying")
    if not early and stage != "syncing":
        return False
    native = job.get("native")
    if early and (
        not isinstance(native, dict) or native.get("env_managed") is not False
    ):
        return False
    if job.get("status") == "recovery_required":
        if job.get("recovery_required") is not True:
            return False
        if not early:
            return job.get("message") in (_DISAPPEARED, REVIEW)
        return job.get("message") == _DISAPPEARED and native.get("backend") in (
            "postgres",
            "postgresql",
        )
    return (
        (not early or native.get("backend") == "sqlite")
        and job.get("status") == ("copying" if early else "syncing")
        and job.get("recovery_required") is False
    )


def candidate(job, *, cold_start=False):
    return bool(
        job
        and _observed_transfer(job, cold_start=cold_start)
        and job.get("operation") == "infinidysk_v2_postgres"
        and type(job.get("protocol")) is int
        and job["protocol"] == 1
        and job.get("release_controls_schema") == "standard-v1"
        and job.get("native_admission_confirmed") is True
        and job.get("native_admission_attempted") is True
        and "native_started_ms" not in job
        and not any(
            job.get(k)
            for k in (
                "native_transfer_mismatch",
                "cancel_requested",
                "rollback_requested",
                "protection_token_private",
                "cleanup_required",
            )
        )
    )


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < 100:
        raise ValueError(REVIEW)
    return info


def _snapshot_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify_snapshot(manager, job, snapshot):
    # This backup may be many GiB. Reuse a positive readback only under the
    # operation lock for the same job, digest and unmodified regular file.
    stamp = _snapshot_stamp(_regular(snapshot))
    proof = (job["job_id"], job["snapshot_sha256"], stamp)
    if manager._verified_snapshot == proof:
        return
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(snapshot, flags), "rb") as stream:
        if _snapshot_stamp(os.fstat(stream.fileno())) != stamp:
            raise ValueError(REVIEW)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != job["snapshot_sha256"] or _snapshot_stamp(_regular(snapshot)) != stamp:
        raise ValueError(REVIEW)
    manager._verified_snapshot = proof


def saved_selection(manager, job, *, cold_start=False):
    """Require the original source renamed by native cutover, not another copy."""
    service = manager._service()
    data = _directory(manager._data())
    source = data / "infinidysk.sqlite"
    retired = data / "infinidysk.sqlite.pre-postgres"
    info = _regular(retired)
    boot = manager._boot()
    identity = job["target_identity"]
    if (
        not candidate(job, cold_start=cold_start)
        or str(service.get("runtime_generation")) != "2"
        or _fingerprint(service) != job["service_fingerprint"]
        or native_database_environment_url(service) is not None
        or "migration" in boot
        or boot.get("url") != job["target_url_private"]
        or job["target_url_private"] != _target_url(job["target_private"])
        or any(
            not identity.get(k)
            for k in ("system_identifier", "database_oid", "schema", "owner")
        )
        or identity["schema"] != "public"
        or identity.get("collation") != "C"
        or os.path.lexists(source)
        or job["source_sqlite_identity_private"]
        != {"path": str(source), "device": info.st_dev, "inode": info.st_ino}
        or not re.fullmatch("[a-f0-9]{32}", job["job_id"])
        or not re.fullmatch("[a-f0-9]{64}", job["snapshot_sha256"])
    ):
        raise ValueError(REVIEW)
    snapshot = (
        _directory(manager.state_root / job["job_id"]) / "before-native-copy.sqlite"
    )
    if str(snapshot) != job["snapshot_private"]:
        raise ValueError(REVIEW)
    _verify_snapshot(manager, job, snapshot)
    with retired.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise ValueError(REVIEW)
    return info.st_size


def check_target(manager, job):
    actual = manager._binding(job)
    # A previously emptied database can still have the same physical OID.
    tables = {
        name for schema, name in actual.get("relations", ()) if schema == "public"
    }
    if not {"items", "queue", "history", "config"}.issubset(tables):
        raise ValueError(REVIEW)


def _check_provider(job, native, size):
    target = job["target_private"]
    address = f"{target['user']}@{target['host']}:{target['port']}/{target['dbname']}"
    rollback = native.get("rollback") or {}
    if (
        native.get("backend") not in ("postgres", "postgresql")
        or native.get("env_managed") is not False
        or native.get("migration") is not None
        or native.get("target") != address
        or rollback.get("status") != "ready"
        or not rollback.get("revision")
        or rollback.get("size_bytes") != size
    ):
        raise ValueError(REVIEW)


def verify_switch(manager, job, native, *, cold_start=False):
    """Called under the manager lock and the existing PostgreSQL owner lane."""
    size = saved_selection(manager, job, cold_start=cold_start)
    _check_provider(job, native, size)
    check_target(manager, job)
    generation = manager._native(path="/api/v1/database/cutover", timeout=2)
    started = generation.get("started_ms")
    if (
        generation.get("state") != "none"
        or type(started) is not int
        or type(job["created_at"]) is not int
        or not 0 < job["created_at"] * 1000 <= started
        or manager._native(path="/healthz", timeout=2).get("status")
        not in ("ok", "healthy", "ready")
        or not manager._delivery_ready()
    ):
        raise ValueError(REVIEW)

    # Do not use the now-stale observation to clear a replacement transfer.
    current = manager._native(timeout=2)
    _check_provider(job, current, saved_selection(manager, job, cold_start=cold_start))
    if current["rollback"] != native["rollback"] or manager._job() != job:
        raise ValueError(REVIEW)
    completed = {
        **job,
        "external_cutover": True,
        "status": "completed",
        "stage": "completed",
        "completed_at": int(manager.clock()),
        "native": {"backend": current["backend"], "env_managed": False},
        "recovery_required": False,
        "can_rollback": False,
        "rollback_unavailable_reason": "DUMB did not perform this switch. Keep the saved SQLite copy; automatic rollback is unavailable.",
        "message": "Verified the PostgreSQL switch completed in InfiniDysk. Both recovery copies were retained.",
    }
    manager._save(completed)
    return completed


def reconcile_external(manager, job, native):
    if not candidate(job):
        return False
    try:
        with admit_v2_job("postgres", existing=True):
            completed = verify_switch(manager, job, native)
    except InfiniDyskMigrationAdmissionError:
        # Another owner is acting. Never write over its evidence.
        raise ValueError(REVIEW) from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        if manager._job() != job:
            raise ValueError(REVIEW) from None
        job.update(
            status="recovery_required",
            recovery_required=True,
            message=REVIEW,
            native={
                "backend": native["backend"],
                "env_managed": native.get("env_managed") is True,
            },
        )
        manager._save(job)
    else:
        job.update(completed)
    return True
