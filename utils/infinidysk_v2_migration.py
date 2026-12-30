"""Guarded, persisted InfiniDysk 1.x to 2.x jobs.

Native conversion runs only through the trusted execution adapter. Preview is
metadata inspection; only an accepted contained native import is a rehearsal.
The original v1 runtime/data remain the rollback source, never a reverse copy.
"""

from __future__ import annotations

from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import threading
import time
from urllib.parse import quote

from utils.infinidysk_release_controls import selected_release, set_release_selection
from utils.config_loader import CONFIG_MANAGER
from utils.infinidysk_migration_admission import INFINIDYSK_MIGRATION_ADMISSION_LOCK
from utils.infinidysk_v2_io_progress import IOProgress, public_io_progress
from utils.infinidysk_v2_stages import (
    checkpoint,
    public_stage_progress,
    stage_plan,
    storage_work,
)
from utils.infinidysk_v2_input_integrity import public_input_integrity
from utils.infinidysk_v2_provider_diagnostics import sanitize_provider_diagnostics
from utils.infinidysk_v2_releases import (
    NativeReleaseError,
    selected_release as selected_native_release,
)
from utils.infinidysk_v2_queue import (
    QueueInputError,
    _private_sqlite_copy,
    create_import_input,
    empty_queue_message,
    inspect_queue,
    observe_queue,
    public_queue,
    public_queue_state,
    queue_matches,
    sqlite_queue,
    verify_import_input,
)
from utils.infinidysk_v2_scan_progress import (
    MetadataScanProgress,
    metadata_progress,
    public_scan_progress,
)
from utils.infinidysk_v2_inventory import (
    MAX_TREE_MANIFEST_BYTES,
    InventoryError,
    tree_fingerprint,
    tree_summary,
)
from utils.infinidysk_v2_proxy import (
    compatibility_auth_environment,
    compatibility_auth_policy,
)
from utils.infinidysk_v2_subprocess import migration_process_cleanup_complete
from utils.infinidysk_v2_importer import has_history_links, importer_version
from utils.infinidysk_v2_support import (
    LEGACY_IMPORTER,
    V2_RELEASE,
    generation,
    has_v1_data,
    v1_data_root,
)
from utils.infinidysk_v2_topology import associated_rclone, rclone_mount_path

PROTOCOL = 1
JOB_TYPE = "infinidysk_v1_to_v2"
PREVIEW_TTL = 30 * 60
MINIMUM_SCHEMA = "20260824160000"
MAX_STATE_BYTES = 4 * 1024 * 1024
ACTIVE = {
    "queued",
    "running",
    "quiescing",
    "snapshotting",
    "rehearsing",
    "importing",
    "validating",
    "cutover",
    "rolling_back",
    "stage_retry_required",
}
PREPARED = {"prepared"}
RECOVERY = {"interrupted", "recovery_required"}
ACKNOWLEDGEMENTS = ("backup", "downtime", "beta", "oidc_policy", "downstream")
_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
_MANAGED_SOURCE_ALIASES = (Path("/infinidysk"), Path("/nzbdav"))


class InfiniDyskV2MigrationError(RuntimeError):
    """A refused or interrupted guarded major-version operation."""


class InfiniDyskV2Cancelled(InfiniDyskV2MigrationError):
    """Cooperative cancellation at an owned migration checkpoint."""


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _path(value):
    path = Path(str(value))
    if not path.is_absolute() or path == Path("/") or ".." in path.parts:
        raise InfiniDyskV2MigrationError(
            "Use dedicated absolute paths without parent traversal."
        )
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise InfiniDyskV2MigrationError(
                "A migration path crosses a symbolic link."
            )
    return path.resolve()


def _source_path(value, data_root):
    """Permit only DUMB's expected root alias into its configured data root."""
    path = Path(str(value))
    if not path.is_absolute() or path == Path("/") or ".." in path.parts:
        raise InfiniDyskV2MigrationError("The retained source path is invalid.")
    aliases = []
    for parent in (path, *path.parents):
        if not parent.is_symlink():
            continue
        if parent not in _MANAGED_SOURCE_ALIASES:
            raise InfiniDyskV2MigrationError(
                "The retained source crosses an unmanaged symbolic link."
            )
        expected = _path(Path(data_root) / parent.name)
        if parent.resolve() != expected:
            raise InfiniDyskV2MigrationError(
                "The managed source alias points outside its expected data root."
            )
        aliases.append(
            {
                "path": str(parent),
                "link": os.readlink(parent),
                "link_identity": _identity(parent),
                "target": str(expected),
                "target_identity": _identity(expected),
            }
        )
    return _path(path.resolve()), aliases


def _queue_input_allocations(state, target, database_bytes):
    def device(path):
        path = Path(path)
        while not path.exists():
            path = path.parent
        return path.stat().st_dev

    # Derivation needs a disposable read copy and its projected output on the
    # local state filesystem. That copy is gone before atomic candidate publish.
    same = device(state) == device(target)
    rows = [(state, database_bytes * 2 + 64 * 1024**2, "queue_import_input")]
    if not same:
        rows.append((target, database_bytes + 64 * 1024**2, "queue_import_input"))
    return rows


def _identity(path):
    try:
        value = Path(path).lstat()
    except FileNotFoundError:
        return None
    return {
        "device": value.st_dev,
        "inode": value.st_ino,
        "mode": stat.S_IFMT(value.st_mode),
    }


def _source_summary(
    path, *, validate_links=False, role="Source", check_cancel=None, progress=None
):
    try:
        return tree_summary(
            path,
            validate_links=validate_links,
            role=role,
            check_cancel=check_cancel,
            progress=progress,
        )
    except InventoryError as error:
        raise InfiniDyskV2MigrationError(str(error)) from error


def _source_fingerprint(
    path, *, scratch_root, validate_links=False, role="Source", progress=None
):
    try:
        options = dict(
            scratch_root=scratch_root, validate_links=validate_links, role=role
        )
        if progress is not None:
            options["progress"] = progress
        return tree_fingerprint(path, **options)
    except InventoryError as error:
        raise InfiniDyskV2MigrationError(str(error)) from error


def _unavailable_capacity():
    return {
        "status": "unavailable",
        "complete": False,
        "estimated": True,
        "reserved": False,
        "observed_at": int(time.time()),
        "source": {"entries": None, "logical_bytes": None, "root_count": None},
        "filesystems": [],
    }


def _format_capacity_bytes(value):
    amount = value
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.2f} {unit}"
        amount /= 1024


class InfiniDyskV2CapacityError(InfiniDyskV2MigrationError):
    """A complete capacity estimate that refuses copying but remains reviewable."""

    def __init__(self, capacity):
        self.capacity = capacity
        detail = "; ".join(
            f"Filesystem {row['id'].rsplit('_', 1)[-1]}: "
            f"{_format_capacity_bytes(row['required_bytes'])} required, "
            f"{_format_capacity_bytes(row['free_bytes'])} free, "
            f"{_format_capacity_bytes(row['shortfall_bytes'])} short"
            for row in capacity["filesystems"]
            if not row["sufficient"]
        )
        super().__init__(
            "Insufficient estimated free space for retained backups, candidate "
            f"data and native database headroom. {detail}. Source copying is blocked."
        )


def _capacity_check(
    requirements,
    *,
    source=None,
    phase=None,
    projected_release=None,
    filesystem_ids=None,
):
    """Complete read-only per-filesystem estimates; no storage is reserved."""
    grouped = {}
    for requirement in requirements:
        destination, required = requirement[:2]
        role = requirement[2] if len(requirement) > 2 else "retained_backup"
        parent = Path(destination)
        while not parent.exists():
            parent = parent.parent
        device = parent.stat().st_dev
        item = grouped.setdefault(device, {"path": parent, "required": 0, "roles": []})
        item["required"] += int(required)
        if role not in item["roles"]:
            item["roles"].append(role)
    filesystems = []
    for index, (device, item) in enumerate(grouped.items(), 1):
        margin = max(64 * 1024 * 1024, item["required"] // 10)
        required = item["required"] + margin
        free = shutil.disk_usage(item["path"]).free
        credit = (projected_release or {}).get(device, 0)
        shortfall = max(0, required - free - credit)
        filesystems.append(
            {
                "id": f"filesystem_{index}",
                "roles": item["roles"],
                "base_required_bytes": item["required"],
                "safety_margin_bytes": margin,
                "required_bytes": required,
                "free_bytes": free,
                "shortfall_bytes": shortfall,
                "sufficient": shortfall == 0,
                **(
                    {
                        "phase": phase,
                        "filesystem_id": (filesystem_ids or {}).get(
                            device, f"filesystem_{index}"
                        ),
                        "projected_released_bytes": credit,
                        "projected_available_bytes": free + credit,
                    }
                    if phase is not None
                    else {}
                ),
            }
        )
    sufficient = all(row["sufficient"] for row in filesystems)
    capacity = {
        "status": "sufficient" if sufficient else "insufficient",
        "complete": True,
        "estimated": True,
        "reserved": False,
        "observed_at": int(time.time()),
        "source": source or {"entries": 0, "logical_bytes": 0, "root_count": 0},
        "filesystems": filesystems,
    }
    if not sufficient:
        raise InfiniDyskV2CapacityError(capacity)
    return capacity


class InfiniDyskV2MigrationManager:
    def __init__(
        self,
        process_handler=None,
        updater=None,
        config_manager=CONFIG_MANAGER,
        state_root="/config/migrations/infinidysk-v2",
        executor=None,
    ):
        self.process_handler = process_handler
        self.updater = updater
        self.config_manager = config_manager
        self.state_root = Path(state_root)
        self.executor = executor
        self._lock = threading.RLock()
        self._worker_id = secrets.token_hex(16)
        self._thread = None
        self._active_id = None
        self._rollback_active = False
        self._cancel_requested = set()
        self._cleanup = None
        self._preview_tasks = None
        self._stage_retries = None

    def configure(
        self, *, process_handler=None, updater=None, config_manager=None, executor=None
    ):
        with self._lock:
            if process_handler is not None:
                self.process_handler = process_handler
            if updater is not None:
                self.updater = updater
            if config_manager is not None:
                self.config_manager = config_manager
            if executor is not None:
                self.executor = executor
        return self

    def _directory(self, path):
        path = _path(path)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        value = path.lstat()
        if not stat.S_ISDIR(value.st_mode) or value.st_uid != os.geteuid():
            raise InfiniDyskV2MigrationError(
                "Migration state must be controller-owned."
            )
        os.chmod(path, 0o700)
        return path

    def _write(self, path, payload):
        with self._lock:
            path = Path(path)
            if (
                path.parent == self.state_root / "jobs"
                and payload.get("job_id") in self._cancel_requested
            ):
                # A report/recovery checkpoint may hold an older in-memory job.
                # Never erase a cancellation already accepted by the API.
                payload["cancel_requested"] = True
            self._directory(path.parent)
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            if len(raw) > MAX_STATE_BYTES:
                raise InfiniDyskV2MigrationError(
                    "Migration state exceeds its supported bound."
                )
            temporary = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
            try:
                descriptor = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temporary.unlink(missing_ok=True)

    def _read(self, path):
        try:
            value = path.lstat()
        except FileNotFoundError:
            return None
        if (
            not stat.S_ISREG(value.st_mode)
            or value.st_nlink != 1
            or value.st_uid != os.geteuid()
            or stat.S_IMODE(value.st_mode) & 0o077
            or value.st_size > MAX_STATE_BYTES
        ):
            raise InfiniDyskV2MigrationError(
                "Migration state identity or permissions are unsafe."
            )
        _path(path.parent)
        flags = os.O_RDONLY | os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != (value.st_dev, value.st_ino):
                raise InfiniDyskV2MigrationError(
                    "Migration state changed while it was read."
                )
            raw = handle.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            raise InfiniDyskV2MigrationError(
                "Migration state exceeds its supported bound."
            )
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise InfiniDyskV2MigrationError("Migration state is invalid.")
        return result

    def _job_path(self, job_id):
        if not _ID.fullmatch(str(job_id or "")):
            raise InfiniDyskV2MigrationError("Invalid migration job identity.")
        return self.state_root / "jobs" / f"{job_id}.json"

    def _jobs(self):
        directory = self.state_root / "jobs"
        if not directory.exists():
            return []
        if directory.is_symlink():
            raise InfiniDyskV2MigrationError("Migration state crosses a symbolic link.")
        paths = sorted(directory.glob("*.json"))
        if len(paths) > 1000:
            raise InfiniDyskV2MigrationError(
                "Migration job inventory exceeds its bound."
            )
        return [job for path in paths if (job := self._read(path)) is not None]

    def _effective_status(self, job):
        if self._rollback_active and self._active_id == job.get("job_id"):
            return job.get("status")
        if job.get("status") in ACTIVE and (
            job.get("worker_id") != self._worker_id
            or self._active_id != job.get("job_id")
            or self._thread is None
            or not self._thread.is_alive()
        ):
            return "interrupted"
        if (
            job.get("status") == "running"
            and (job.get("stage_retry") or {}).get("state") == "waiting"
        ):
            return "stage_retry_required"
        return job.get("status")

    @staticmethod
    def _owned_process_cleanup_complete(job):
        return "owned_process_cleanup" not in job or migration_process_cleanup_complete(
            job["owned_process_cleanup"]
        )

    @staticmethod
    def _retain_owned_process_cleanup(job, error):
        if getattr(error, "cleanup_complete", None) is not False:
            return False
        evidence = getattr(error, "cleanup_evidence", None)
        group = evidence.get("process_group") if isinstance(evidence, dict) else None
        # Keep bounded cleanup evidence private, including any retained scratch
        # identity. Never publish it or infer termination from missing metadata.
        retained = {
            "process_group": group if type(group) is int and group > 0 else None,
            "evidence_incomplete": True,
        }
        if isinstance(evidence, dict):
            try:
                encoded = json.dumps(evidence, ensure_ascii=True, allow_nan=False)
                if len(encoded) <= 64 * 1024:
                    retained = json.loads(encoded)
            except (TypeError, ValueError, OverflowError):
                pass
        job["owned_process_cleanup"] = retained
        return True

    @staticmethod
    def _possibly_exposed(job):
        if "activation_exposed" in job:
            return job.get("activation_exposed") is True
        # Older jobs did not journal provider exposure separately. An activated
        # but unfinished target may already contain writes; do not infer v1-only
        # recovery from the absence of a marker introduced by newer code.
        return bool(
            job.get("mode") == "cutover"
            and job.get("activation_fingerprint")
            and job.get("status") in ACTIVE | RECOVERY | {"completed"}
        )

    def _public_job(self, job):
        if not job:
            return None
        state = self._effective_status(job)
        cancel_requested = bool(
            job.get("cancel_requested") or job.get("job_id") in self._cancel_requested
        )
        can_cancel = bool(
            state in ACTIVE
            and state != "rolling_back"
            and not self._rollback_active
            and not cancel_requested
        )
        rollback = bool(
            state in RECOVERY | PREPARED
            or (
                job.get("snapshot")
                and job.get("mode") in {"cutover", "prepare"}
                and state == "completed"
            )
        )
        exposed = self._possibly_exposed(job)
        legacy_exposed = exposed and "activation_exposed" not in job
        if exposed:
            can_cancel = False
            rollback = bool(
                state == "completed"
                and (job.get("activation_committed") is True or legacy_exposed)
                and job.get("snapshot")
                and job.get("mode") in {"cutover", "prepare"}
            )
        cleanup = self._cleanup_controller().public_state(job)
        if exposed and state != "completed":
            cleanup["can_cleanup"] = False
        if (job.get("plan", {}).get("options") or {}).get("reclaim_source_space"):
            cleanup["can_cleanup"] = False
        from utils.infinidysk_v2_runtime_policy import (
            LEGACY_RELEASE_RECOVERY,
            legacy_completed_release_job,
        )

        legacy_release = legacy_completed_release_job(job)
        rollback = (
            rollback
            and not legacy_release
            and self._owned_process_cleanup_complete(job)
            and not job.get("runtime_rollback_retired")
            and not cleanup["rollback_retired"]
            and not self._cleanup_controller().has_blocking_job(job)
        )
        public = {
            key: copy.deepcopy(job.get(key))
            for key in (
                "job_id",
                "job_type",
                "protocol",
                "mode",
                "import_report",
                "source_storage",
                "staging_cleanup_required",
                "stage",
                "message",
                "created_at",
                "updated_at",
                "plan_fingerprint",
                "result",
                "error",
                "import_progress",
                "preview_expires_at",
            )
        } | {
            "provider_diagnostics": sanitize_provider_diagnostics(
                job.get("provider_diagnostics")
            ),
            "status": state,
            "state": state,
            "importer_version": importer_version(job.get("plan") or {}),
            "can_rollback": rollback,
            "rollback_unavailable_reason": (
                LEGACY_RELEASE_RECOVERY
                if legacy_release
                else (job.get("runtime_rollback_retired") or {}).get("reason")
            ),
            "runtime_updates_unlocked": job.get("runtime_updates_unlocked") is True,
            "prepare_mode": (
                job.get("plan", {}).get("mode")
                if job.get("mode") == "prepare"
                else None
            ),
            "can_activate": state == "prepared"
            and job.get("mode") == "prepare"
            and not exposed,
            "activate_confirmation": f"ACTIVATE INFINIDYSK V2 {job['job_id']}",
            "can_cancel": can_cancel,
            "cancel_requested": cancel_requested,
            "cancel_confirmation_text": f"CANCEL INFINIDYSK V2 {job['job_id']}",
            "actions": {
                "rollback": rollback,
                "cancel": can_cancel,
                "cleanup": cleanup["can_cleanup"],
            },
            "rollback_confirmation_text": f"ROLLBACK INFINIDYSK V2 {job['job_id']}",
            "activation_exposed": exposed,
            "activation_committed": job.get("activation_committed") is True,
            "rollback_requires_discard_ack": exposed and rollback,
            **(self._consumer_recovery().public(job) if exposed else {}),
            **cleanup,
        }
        retry = self._stage_retry_controller().public(job, state)
        phrase = retry.pop("confirmation", None)
        public.update(retry)
        public["actions"]["retry_stage"] = public["can_retry_stage"]
        if phrase is not None:
            public.setdefault("confirmation_texts", {})["retry_stage"] = phrase
        public["stage_progress"] = public_stage_progress(job, state)
        public["storage_work"] = storage_work(
            job.get("plan") or {}, job.get("snapshot")
        )
        if (
            state in {"completed", "rolled_back", "failed_restored", "cancelled"}
            and (public.get("result") or {}).get("restart_required") is True
            and job.get("worker_id") != self._worker_id
            and getattr(self.process_handler, "startup_phase", None)
            in {"ready", "degraded"}
        ):
            # Preserve the recovery receipt; its old controller's restart request
            # is satisfied only after this new controller finishes normal startup.
            public["result"]["restart_required"] = False
            public["message"] = (
                "Generation 2 consumer recovery finished and normal DUMB startup completed. Review any retained consumer warnings below."
                if state == "completed"
                else "v1 restoration finished and normal DUMB startup completed. The migration result and any error remain recorded below."
            )
        if legacy_exposed and state in ACTIVE | RECOVERY:
            public.update(
                recovery_kind="v2_activation",
                can_retry_consumers=False,
                can_finish_consumer_recovery=False,
                message="This older activated job has no write-preserving activation receipt. Retain both v1 and v2 data and review the private job before recovery; automatic v1 restoration is unavailable.",
            )
        public["actions"].update(
            retry_consumers=public.get("can_retry_consumers", False),
            finish_consumer_recovery=public.get("can_finish_consumer_recovery", False),
        )
        if "owned_process_cleanup" in job and rollback:
            public["message"] = (
                "Helper termination is confirmed. Review and run rollback "
                "to restore the retained v1 service."
            )
        queue = public_queue_state(job.get("source_queue"))
        if queue is not None:
            public["source_queue"] = queue
        staging = (job.get("snapshot") or {}).get("external_blob_staging")
        if isinstance(staging, dict):
            public["external_blob_staging"] = {
                key: staging[key]
                for key in (
                    "state",
                    "entries",
                    "logical_bytes",
                    "allocated_bytes",
                    "copied_bytes",
                    "released_bytes",
                )
                if key in staging
            }
        scan = public_scan_progress(
            (
                (job.get("execution") or {}).get("scan_progress")
                if isinstance(job.get("execution"), dict)
                else None
            ),
            active=state in ACTIVE and job.get("stage") == "revalidating",
        )
        if scan is not None:
            public["scan_progress"] = scan
        io = public_io_progress(
            (
                (job.get("execution") or {}).get("io_progress")
                if isinstance(job.get("execution"), dict)
                else None
            ),
            active=state in ACTIVE,
            stage=job.get("stage"),
        )
        if io is not None:
            public["io_progress"] = io
        integrity = public_input_integrity(job.get("input_integrity"))
        if integrity is not None:
            public["input_integrity"] = integrity
        execution = job.get("execution")
        if not isinstance(execution, dict):
            execution = {}
        snapshot_progress = {}
        phase = execution.get("phase")
        if isinstance(phase, str) and phase in {
            "source_connection",
            "source_inventory",
            "snapshot_export",
            "backup_tool",
            "native_staging",
            "dump_storage",
            "database_dump",
            "source_cleanup",
            "restore_verification",
            "snapshot_receipt",
        }:
            snapshot_progress["phase"] = phase
        restore_phase = execution.get("restore_phase")
        if isinstance(restore_phase, str) and restore_phase in {
            "copying_dump",
            "initializing_database",
            "starting_database",
            "creating_database",
            "restoring_database",
            "verifying_database",
            "verified",
        }:
            snapshot_progress["restore_phase"] = restore_phase
        table = execution.get("table")
        if isinstance(table, str) and re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_.]{0,127}", table
        ):
            snapshot_progress["table"] = table
        for field in (
            "table_index",
            "table_count",
            "rows",
            "elapsed_seconds",
            "idle_seconds",
        ):
            value = execution.get(field)
            if type(value) is int and 0 <= value <= 2**63 - 1:
                snapshot_progress[field] = value
        if type(execution.get("stall_warning")) is bool:
            snapshot_progress["stall_warning"] = execution["stall_warning"]
        if snapshot_progress:
            public["snapshot_progress"] = snapshot_progress
        running = execution.get("original_running_names")
        if isinstance(running, list):
            public["affected_services"] = list(
                dict.fromkeys(
                    name
                    for name in running[:256]
                    if isinstance(name, str)
                    and 0 < len(name) <= 160
                    and name.isprintable()
                )
            )
        return public

    def _consumer_recovery(self):
        from utils.infinidysk_v2_consumer_recovery import InfiniDyskV2ConsumerRecovery

        return InfiniDyskV2ConsumerRecovery(self)

    def retry_consumers(self, request):
        return self._consumer_recovery().start(request)

    def finish_consumer_recovery(self, request):
        return self._consumer_recovery().start(request, finish=True)

    def _cleanup_controller(self):
        with self._lock:
            if self._cleanup is None:
                from utils.infinidysk_v2_cleanup import InfiniDyskV2Cleanup

                self._cleanup = InfiniDyskV2Cleanup(self)
            return self._cleanup

    def cleanup_preview(self, request):
        job = self._read(self._job_path(request.get("job_id")))
        if ((job or {}).get("plan", {}).get("options") or {}).get(
            "reclaim_source_space"
        ):
            raise InfiniDyskV2MigrationError(
                "Local v1 data was reused. Keep the retained archive for recovery; original-tree retirement does not apply."
            )
        return self._cleanup_controller().preview(request)

    def cleanup(self, request):
        return self._cleanup_controller().start(request)

    def get_job(self, job_id):
        with self._lock:
            return {"job": self._public_job(self._read(self._job_path(job_id)))}

    def has_blocking_job(self):
        with self._lock:
            if self._cleanup is not None and self._cleanup.has_blocking_job():
                return True
            return any(
                self._effective_status(job) in ACTIVE | RECOVERY | PREPARED
                for job in self._jobs()
            )

    def has_recovery_pending_job(self):
        with self._lock:
            return any(self._effective_status(job) in RECOVERY for job in self._jobs())

    def has_prepared_job(self):
        with self._lock:
            return any(job.get("status") == "prepared" for job in self._jobs())

    def runtime_update_blocker(self):
        from utils.infinidysk_v2_runtime_policy import major_runtime_update_blocker

        return major_runtime_update_blocker(self)

    def unlock_runtime_updates(self):
        from utils.infinidysk_v2_runtime_policy import unlock_runtime_updates

        return unlock_runtime_updates(self)

    def retire_runtime_rollback(self, receipt):
        from utils.infinidysk_v2_runtime_policy import retire_major_runtime_rollback

        return retire_major_runtime_rollback(self, receipt)

    def _config(self):
        value = getattr(self.config_manager, "config", None)
        if not isinstance(value, dict):
            raise InfiniDyskV2MigrationError(
                "The managed configuration is unavailable."
            )
        return copy.deepcopy(value)

    def _process_identity(self, name):
        handler = self.process_handler
        if handler is None:
            return None
        entries = getattr(handler, "processes", {})
        if isinstance(entries, dict):
            for info in entries.values():
                if not isinstance(info, dict) or info.get("name") != name:
                    continue
                process = info.get("process_obj")
                if process is not None and process.poll() is None:
                    return {"pid": process.pid}
        return None

    def _inventory(self, config, service):
        mounts, consumers = [], []
        instances = (config.get("rclone") or {}).get("instances") or {}
        for name, item in instances.items():
            if not isinstance(item, dict) or not item.get("enabled"):
                continue
            if not associated_rclone(item):
                continue
            path = rclone_mount_path(item)
            if not path or not os.path.isabs(path):
                raise InfiniDyskV2MigrationError("An associated mount path is invalid.")
            mounts.append(
                {
                    "instance": name,
                    "path": path,
                    "backend": "rclone",
                    "process_name": item.get("process_name"),
                    "identity": _identity(path),
                    "mounted": os.path.ismount(path),
                }
            )
        # All enabled managed Arr/media/request producers are part of quiescence,
        # not just consumers inferred from an optional core_service field.
        keys = {
            "radarr",
            "sonarr",
            "sportarr",
            "lidarr",
            "whisparr",
            "readarr",
            "chaptarr",
            "bazarr",
            "prowlarr",
            "plex",
            "jellyfin",
            "silo",
            "emby",
            "seerr",
            "pulsarr",
            "neutarr",
            "cleanuparr",
            "profilarr",
            "riven_backend",
        }
        for key in keys:
            section = config.get(key) or {}
            items = section.get("instances") if isinstance(section, dict) else None
            items = items.items() if isinstance(items, dict) else [(None, section)]
            for instance, item in items:
                if not isinstance(item, dict) or not item.get("enabled"):
                    continue
                name = item.get("process_name")
                if not name:
                    raise InfiniDyskV2MigrationError(
                        "An enabled consumer has no managed identity."
                    )
                consumers.append(
                    {
                        "service_key": key,
                        "instance": instance,
                        "process_name": name,
                        "process_identity": self._process_identity(name),
                        "config_fingerprint": _digest(item),
                    }
                )
        return {
            "mounts": mounts,
            "consumers": sorted(consumers, key=lambda item: item["process_name"]),
            "symlinks": list(service.get("symlink_backup_roots") or []),
            "strm": [],
        }

    def _copy_capacity(
        self, plan, *, postgres_size=None, postgres_snapshot=None, progress=None
    ):
        from utils.backup_storage import (
            BackupStorageError,
            get_backup_storage,
            require_local_path,
        )

        try:
            require_local_path(self.state_root)
            require_local_path(plan["target"]["data_dir"])
        except BackupStorageError as error:
            raise InfiniDyskV2MigrationError(str(error)) from error
        reporter = metadata_progress(progress)
        sizes = {}
        inventories = []
        for key in ("data_dir", "runtime_dir"):
            source = Path(plan["source"][key])
            if str(source) not in sizes:
                role = (
                    "Retained v1 data" if key == "data_dir" else "Retained v1 runtime"
                )
                phase = "source_data" if key == "data_dir" else "source_runtime"
                with reporter.scan(
                    phase,
                    f"Measuring {role.lower()} files and available migration storage.",
                ) as measured:
                    summary = _source_summary(
                        source,
                        validate_links=str(source) == plan["source"]["data_dir"],
                        check_cancel=reporter.check_cancel,
                        progress=measured,
                        role=role,
                    )
                sizes[str(source)] = summary["bytes"]
                inventories.append({"role": key, **summary})
        data = Path(plan["source"]["data_dir"])
        db = data / "db.sqlite"
        sqlite_files = [
            data / ("db.sqlite" + suffix) for suffix in ("", "-wal", "-shm", "-journal")
        ]
        database_bytes = 0
        for item in sqlite_files:
            try:
                value = item.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(value.st_mode):
                raise InfiniDyskV2MigrationError(
                    "A source SQLite file or sidecar is not a direct regular file."
                )
            database_bytes += value.st_size
        if postgres_snapshot:
            database_bytes = Path(postgres_snapshot["staged_sqlite"]).stat().st_size
        elif plan["source"]["provider"] in {"postgres", "postgresql"}:
            if not isinstance(postgres_size, int) or postgres_size <= 0:
                raise InfiniDyskV2MigrationError(
                    "The PostgreSQL source size must be estimated before retaining backups."
                )
            database_bytes = postgres_size * 4
        candidate = sizes.get(str(data), 0) + database_bytes
        if plan.get("options", {}).get("reclaim_source_space") is True:
            candidate = database_bytes
        # Native import writes a new metadata/blob database while retaining
        # its legacy inputs. Compression/schema changes prevent an exact bound;
        # budget at least another source tree as well as database growth.
        headroom = max(64 * 1024 * 1024, database_bytes * 3, sizes.get(str(data), 0))
        requirements = [
            (
                self.state_root,
                sum(sizes.values())
                + database_bytes
                * (
                    1
                    if plan.get("options", {}).get("omit_queued_downloads")
                    or plan["source"]["provider"] in {"postgres", "postgresql"}
                    else 2
                )
                + MAX_TREE_MANIFEST_BYTES,
                "retained_backup",
            ),
            (
                Path(plan["target"]["data_dir"]).parent,
                candidate + headroom,
                "candidate",
            ),
        ]
        selected = plan.get("backup_storage") or {}
        if selected.get("mode") == "cold_archive":
            try:
                identity = get_backup_storage(self.config_manager).bound_identity(
                    selected.get("destination_id")
                )
            except (BackupStorageError, OSError) as error:
                raise InfiniDyskV2MigrationError(
                    "The selected registered backup destination could not be verified."
                ) from error
            if identity["binding_fingerprint"] != selected.get("binding_fingerprint"):
                raise InfiniDyskV2MigrationError(
                    "The selected backup destination identity changed; preview again."
                )
            # Closed archives replace the full local retained-tree copy. The
            # candidate, validation DB and canonical manifest stay local.
            requirements[0] = (
                self.state_root,
                database_bytes * (2 if plan["source"]["provider"] == "sqlite" else 1)
                + MAX_TREE_MANIFEST_BYTES
                + MAX_STATE_BYTES,
                "local_verification",
            )
            entries = sum(item["entries"] for item in inventories)
            # No compression savings: allow bounded portable metadata/header
            # overhead as well as the complete logical source bytes.
            archive_bytes = (
                sum(sizes.values()) + entries * 16 * 1024 + MAX_TREE_MANIFEST_BYTES
            )
            if postgres_snapshot:
                archive_bytes += sum(
                    Path(postgres_snapshot[key]).stat().st_size
                    for key in ("dump_path", "staged_sqlite")
                )
            elif postgres_size is not None:
                archive_bytes += postgres_size * 6
            else:
                archive_bytes += database_bytes
            requirements.append(
                (Path(identity["artifact_root"]), archive_bytes, "cold_archive")
            )
        if postgres_size is not None and postgres_snapshot is None:
            import tempfile

            requirements.extend(
                [
                    (self.state_root, postgres_size * 6, "retained_backup"),
                    (tempfile.gettempdir(), postgres_size * 3, "postgres_temporary"),
                ]
            )
        if plan.get("options", {}).get("omit_queued_downloads"):
            requirements.extend(
                _queue_input_allocations(
                    self.state_root,
                    Path(plan["target"]["data_dir"]).parent,
                    database_bytes,
                )
            )
        source_report = {
            "entries": sum(item["entries"] for item in inventories),
            "logical_bytes": sum(sizes.values()),
            "root_count": len(sizes),
            "roots": [
                {
                    "role": item["role"],
                    "entries": item["entries"],
                    "logical_bytes": item["bytes"],
                }
                for item in inventories
            ],
        }
        if plan.get("options", {}).get("offload_legacy_blobs"):
            return self._external_blob_capacity(
                plan,
                requirements,
                source_report,
                database_bytes=database_bytes,
                native_headroom=headroom,
                progress=reporter,
            )
        return _capacity_check(requirements, source=source_report)

    def _external_blob_capacity(
        self,
        plan,
        requirements,
        source,
        *,
        database_bytes,
        native_headroom,
        progress=None,
    ):
        from utils.infinidysk_v2_blob_staging import blob_summary

        reporter = metadata_progress(progress)
        blobs = Path(plan["source"]["data_dir"]) / "blobs"
        try:
            with reporter.scan(
                "legacy_blob_allocation",
                "Measuring legacy input and space that can actually be freed.",
            ) as measured:
                summary = blob_summary(
                    blobs, check_cancel=reporter.check_cancel, progress=measured
                )
        except (ValueError, OSError, InventoryError) as error:
            raise InfiniDyskV2MigrationError(str(error)) from error
        selected = plan.get("backup_storage") or {}
        if not selected.get("artifact_root"):
            raise InfiniDyskV2MigrationError(
                "External legacy input requires a registered migration backup location."
            )
        before = [
            (path, database_bytes if role == "candidate" else size, role)
            for path, size, role in requirements
        ]
        before += [
            (self.state_root, MAX_TREE_MANIFEST_BYTES, "external_blob_manifest"),
            (
                selected["artifact_root"],
                summary["logical_bytes"] + summary["entries"] * 4096 + 64 * 1024**2,
                "external_blob_staging",
            ),
        ]
        after = [
            (
                Path(plan["target"]["data_dir"]).parent,
                native_headroom,
                "native_import_growth",
            ),
            (
                self.state_root,
                MAX_TREE_MANIFEST_BYTES + MAX_STATE_BYTES,
                "local_verification",
            ),
        ]
        after.extend(item for item in requirements if item[2] == "queue_import_input")
        filesystem_ids = {}
        for path, _size, _role in before + after:
            parent = Path(path)
            while not parent.exists():
                parent = parent.parent
            filesystem_ids.setdefault(
                parent.stat().st_dev, f"filesystem_{len(filesystem_ids) + 1}"
            )
        phases = []
        for phase, allocations, credit in (
            ("before_blob_release", before, {}),
            (
                "after_blob_release",
                after,
                {blobs.stat().st_dev: summary["allocated_bytes"]},
            ),
        ):
            try:
                report = _capacity_check(
                    allocations,
                    source=source,
                    phase=phase,
                    projected_release=credit,
                    filesystem_ids=filesystem_ids,
                )
            except InfiniDyskV2CapacityError as error:
                report = error.capacity
            rows = report["filesystems"]
            for row in rows:
                row["id"] = phase + "_" + row["filesystem_id"]
            phases.append(
                {"phase": phase, "status": report["status"], "filesystems": rows}
            )
        sufficient = all(item["status"] == "sufficient" for item in phases)
        report = {
            "status": "sufficient" if sufficient else "insufficient",
            "complete": True,
            "estimated": True,
            "reserved": False,
            "release_is_projected": True,
            "observed_at": int(time.time()),
            "source": source,
            "legacy_blobs": summary,
            "phases": phases,
            "filesystems": [row for item in phases for row in item["filesystems"]],
        }
        if not sufficient:
            raise InfiniDyskV2CapacityError(report)
        return report

    def _external_capacity_after_release(self, job, *, postgres_snapshot=None):
        snapshot, plan = job["snapshot"], job["plan"]
        staged = (
            Path(snapshot["source_database"])
            if snapshot.get("source_database")
            else None
        )
        database_bytes = staged.stat().st_size if staged is not None else 0
        headroom = max(
            64 * 1024**2, database_bytes * 3, snapshot.get("source_logical_bytes", 0)
        )
        report = _capacity_check(
            [
                (
                    Path(plan["target"]["data_dir"]).parent,
                    headroom,
                    "native_import_growth",
                ),
                (
                    self.state_root,
                    MAX_TREE_MANIFEST_BYTES + MAX_STATE_BYTES,
                    "local_verification",
                ),
            ],
            source=(plan.get("capacity") or {}).get("source"),
            phase="after_blob_release",
        )
        report["release_is_projected"] = False
        report["observed_released_bytes"] = snapshot["external_blob_staging"][
            "released_bytes"
        ]
        self._progress(
            job,
            "releasing_local_blobs",
            "Local free space was checked again after releasing verified legacy input.",
            capacity=report,
        )

    def _plan(self, options, *, progress=None, after_rehearsal=False):
        reporter = metadata_progress(progress)

        def report(stage, message):
            reporter(stage, message)

        report(
            "checking_source",
            "Checking source paths and migration selections. Services keep running.",
        )
        from utils.backup_storage import BackupStorageError, paths_overlap

        def overlaps(first, second):
            try:
                return paths_overlap(first, second)
            except (BackupStorageError, OSError) as error:
                raise InfiniDyskV2MigrationError(str(error)) from error

        config = self._config()
        service = config.get("infinidysk") or {}
        if not isinstance(service, dict):
            raise InfiniDyskV2MigrationError("InfiniDysk configuration is invalid.")
        old = generation(service)
        data_root = (
            config.get("data_root")
            or (config.get("dumb") or {}).get("data_root")
            or "/data"
        )
        source_data, data_aliases = _source_path(v1_data_root(service), data_root)
        source_runtime, runtime_aliases = _source_path(
            service.get("config_dir") or source_data, data_root
        )
        aliases = {item["path"]: item for item in data_aliases + runtime_aliases}
        target_data = _path(
            service.get("v2_data_dir") or Path(data_root) / "infinidysk-v2"
        )
        target_runtime = _path(service.get("v2_runtime_dir") or "/opt/infinidysk-v2")
        inventory = self._inventory(config, service)
        mount_backend = str(
            options.get("mount_backend") or service.get("mount_backend") or "rclone"
        )
        mount_path = str(
            inventory["mounts"][0]["path"]
            if options.get("mode", "migrate") == "migrate"
            and len(inventory["mounts"]) == 1
            else service.get("mount_path") or "/mnt/debrid/infinidysk"
        )
        env = service.get("env") or {}
        provider = str(
            env.get("DATABASE_PROVIDER")
            or ("postgres" if service.get("postgres_enabled") else "sqlite")
        ).lower()
        mode = str(options.get("mode") or "migrate")
        reclaim = options.get("reclaim_source_space", False)
        if type(reclaim) is not bool:
            raise InfiniDyskV2MigrationError(
                "Local storage reuse must be an explicit boolean choice."
            )
        offload = options.get("offload_legacy_blobs", False)
        if type(offload) is not bool:
            raise InfiniDyskV2MigrationError(
                "External legacy input staging must be an explicit boolean choice."
            )
        omit_queue = options.get("omit_queued_downloads", False)
        if type(omit_queue) is not bool:
            raise InfiniDyskV2MigrationError(
                "Queued-download omission must be an explicit boolean choice."
            )
        blockers = []
        if omit_queue and (mode != "migrate" or old != "1"):
            blockers.append(
                "Queued downloads can only be left out during a v1-to-v2 migration."
            )
        if offload and (not reclaim or mode != "migrate"):
            blockers.append(
                "Moving legacy input to the backup location requires archive-backed v1 storage reuse during migration."
            )
        if old != "1":
            blockers.append(
                "The service already selects generation 2; use its existing runtime or retained rollback."
            )
        if mode not in {"migrate", "fresh"}:
            blockers.append("Choose a fresh installation or a v1-to-v2 migration.")
        if mount_backend not in {"rclone", "fuse"}:
            blockers.append("Choose rclone or native FUSE.")
        if options.get("import_strategy", "preserve") != "preserve":
            blockers.append(
                "This protocol preserves existing outputs; automatic output conversion is unsupported."
            )
        for target in (target_data, target_runtime):
            for source in (source_data, source_runtime):
                if overlaps(target, source):
                    blockers.append(
                        "Generation 2 runtime/data must be separate from retained generation 1 paths."
                    )
        if overlaps(target_data, target_runtime):
            blockers.append("Keep generation 2 program files separate from its data.")
        if target_data.exists() and any(target_data.iterdir()):
            blockers.append(
                "The generation 2 data destination is not empty; inspect retained state before retrying."
            )
        has_data = (source_data / "db.sqlite").exists() or provider in {
            "postgres",
            "postgresql",
        }
        if mode == "fresh" and (has_data or has_v1_data(service)):
            blockers.append(
                "Existing v1 data must use the guided migration; a fresh installation cannot bypass it."
            )
        if mode == "migrate" and not has_data:
            blockers.append("No managed v1 application database was found.")
        if mount_backend == "rclone" and len(inventory["mounts"]) != 1:
            blockers.append(
                "Preserving rclone requires exactly one associated enabled managed mount."
                if mode == "migrate"
                else "Fresh rclone setup requires one enabled InfiniDysk rclone mount at the selected path. Configure it first or choose native FUSE."
            )
        if inventory["mounts"] and any(
            item["path"] != mount_path for item in inventory["mounts"]
        ):
            blockers.append(
                "The selected mount path differs from the existing consumer-visible mount."
            )
        if self.executor is None:
            blockers.append("The contained native migration executor is unavailable.")
        if (
            offload
            and getattr(self.executor, "supports_external_blob_staging", False)
            is not True
        ):
            blockers.append(
                "This backend executor does not support verified external legacy input."
            )
        supported = getattr(self.executor, "supported_source_providers", ("sqlite",))
        if provider in {"postgres", "postgresql"} and "postgres" not in supported:
            blockers.append(
                "This executor has no verified PostgreSQL snapshot/import path."
            )
        if self.process_handler is None or self.updater is None:
            blockers.append("Managed process and update dependencies are unavailable.")
        if getattr(self.process_handler, "shutting_down", False):
            blockers.append("DUMB is shutting down.")
        for source in (source_data, source_runtime):
            private_root = _path(self.state_root)
            if overlaps(source, private_root):
                blockers.append(
                    "Private migration storage must be outside the retained source trees."
                )
        target_service = copy.deepcopy(service)
        target_service.update(
            runtime_generation="2",
            mount_backend=mount_backend,
            mount_path=mount_path,
            v2_runtime_dir=str(target_runtime),
            v2_data_dir=str(target_data),
            postgres_enabled=False,
            enabled=True if mode == "fresh" else bool(service.get("enabled")),
        )
        if mode == "fresh":
            try:
                set_release_selection(target_service, selected_native_release(service))
            except NativeReleaseError as error:
                blockers.append(str(error))
        else:
            # The v1 importer still uses its fixed verified artifact. After
            # activation the service uses the normal moving-release preference.
            set_release_selection(target_service, "latest")
        timezone = env.get("TZ") or os.environ.get("TZ")
        target_service["env"] = {
            key: value
            for key, value in (service.get("env") or {}).items()
            if key
            not in {
                "DATABASE_PROVIDER",
                "DATABASE_CONNECTION_STRING",
                "INFINIDYSK_DATABASE_URL",
                "FRONTEND_BACKEND_API_KEY",
            }
        }
        if timezone:
            target_service["env"]["TZ"] = timezone
        if mount_backend == "fuse" and mode == "migrate":
            instances = (config.get("rclone") or {}).get("instances") or {}
            if any(
                str(argument).lower() in {"--no-modtime", "--no-modtime=true"}
                for mount in inventory["mounts"]
                for argument in (
                    instances.get(mount["instance"], {}).get("command") or []
                )
            ):
                # Native defaults expose real dates. Preserve historical epoch
                # dates before restarting consumers that cached --no-modtime.
                target_service["env"]["INFINIDYSK__MOUNT__EPOCH_TIMES"] = "true"
        runtime_marker = source_runtime / "version.txt"
        marker = (
            runtime_marker.read_text()[:256].strip() if runtime_marker.is_file() else ""
        )
        contract = {}
        contract_path = source_data / "db-contract.json"
        if contract_path.is_file() and contract_path.stat().st_size <= 64 * 1024:
            contract = json.loads(contract_path.read_text())
        terminal = str(
            contract.get("terminalMigration")
            or contract.get("terminal_migration")
            or ""
        )
        if (
            mode == "migrate"
            and provider not in {"postgres", "postgresql"}
            and terminal
            and terminal[:14] < MINIMUM_SCHEMA
        ):
            blockers.append(
                "Upgrade v1 to a native-import-compatible schema (v1.3.0 or newer) first."
            )
        plan = {
            "release_controls_schema": "standard-v1",
            "protocol": PROTOCOL,
            "job_type": JOB_TYPE,
            "mode": mode,
            "options": {
                "mode": mode,
                "mount_backend": mount_backend,
                "import_strategy": "preserve",
            },
            "source": {
                "service": service,
                "runtime_dir": str(source_runtime),
                "data_dir": str(source_data),
                "provider": provider,
                "timezone": timezone,
                "process_name": service.get("process_name") or "InfiniDysk",
                "process_identity": self._process_identity(
                    service.get("process_name") or "InfiniDysk"
                ),
                "runtime_identity": {
                    "directory": _identity(source_runtime),
                    "version_marker": marker,
                },
                "data_identity": _identity(source_data),
                "aliases": list(aliases.values()),
                "published_data_dir": str(v1_data_root(service)),
                "published_runtime_dir": str(service.get("config_dir") or source_data),
                "schema": terminal,
            },
            "target": {
                "service": target_service,
                "runtime_dir": str(target_runtime),
                "data_dir": str(target_data),
                "provider": "sqlite",
                "mount_backend": mount_backend,
                "mount_path": mount_path,
            },
            "config_snapshot": config,
            "inventory": inventory,
            "owned_config_paths": [["infinidysk"]],
            "blockers": blockers,
        }
        if omit_queue:
            plan["options"]["omit_queued_downloads"] = True
        report(
            "checking_queue",
            "Checking the current v1 download queue. Services keep running.",
        )
        observed_queue = None
        if mode == "migrate":
            # The restored service can still be writing its WAL. Repeat only
            # the read-only observation, never the conversion or restoration.
            retry = after_rehearsal and provider == "sqlite"
            for delay in ((0, 0.1, 0.3) if retry else (0,)):
                reporter.check_cancel()
                if delay:
                    time.sleep(delay)
                observed_queue = observe_queue(
                    plan,
                    check=reporter.check_cancel,
                    scratch_root=self._directory(self.state_root / "queue-checks"),
                )
                if type((observed_queue or {}).get("history_links")) is bool:
                    break
        plan["source_queue"] = public_queue(plan["options"], observed_queue)
        history_links = (observed_queue or {}).get("history_links")
        queue_blocked = bool(
            observed_queue and observed_queue["count"] and not omit_queue
        )
        if queue_blocked:
            plan["blockers"].append(empty_queue_message(observed_queue["count"]))
        try:
            compatibility_auth_environment(target_service)
        except ValueError as error:
            plan["blockers"].append(str(error))
        if mount_backend == "fuse":
            plan["owned_config_paths"].extend(
                ["rclone", "instances", item["instance"]]
                for item in inventory["mounts"]
            )
        selected_id = options.get("backup_destination_id") or ""
        if selected_id:
            from utils.backup_storage import BackupStorageError, get_backup_storage

            if not isinstance(selected_id, str):
                plan["blockers"].append("Choose a registered backup destination.")
                selected_id = "invalid"
            plan["options"]["backup_destination_id"] = selected_id
            plan["backup_storage"] = {
                "mode": "cold_archive",
                "destination_id": selected_id,
                "name": "Selected cold archive storage",
                "path": None,
                "format": "pax_tar_v1",
                "control_state_local": True,
                "candidate_local": True,
                "backups_retained": True,
            }
            try:
                selected = get_backup_storage(self.config_manager).bound_identity(
                    selected_id
                )
                plan["backup_storage"].update(selected)
                protected = [
                    source_data,
                    source_runtime,
                    target_data,
                    target_runtime,
                    self.state_root,
                ]
                for destination in (
                    Path(selected["path"]),
                    Path(selected["artifact_root"]),
                ):
                    candidate_prefix = f".{target_data.name}.dumb-v2-"
                    relative = None
                    try:
                        relative = destination.relative_to(target_data.parent)
                    except ValueError:
                        pass
                    parent_identity = _identity(target_data.parent)
                    destination_parents = (destination, *destination.parents)
                    reserved_candidate = (
                        relative is not None
                        and bool(relative.parts)
                        and relative.parts[0].startswith(candidate_prefix)
                    ) or any(
                        part.name.startswith(candidate_prefix)
                        and parent_identity is not None
                        and _identity(part.parent) == parent_identity
                        for part in destination_parents
                    )
                    if reserved_candidate or any(
                        overlaps(destination, item) for item in protected
                    ):
                        plan["blockers"].append(
                            "Choose backup storage separate from retained v1, active v2, candidate and local control paths."
                        )
                        break
            except (BackupStorageError, OSError):
                plan["blockers"].append(
                    "The selected backup destination is unavailable or its mounted identity changed; no local fallback is allowed."
                )
        if reclaim:
            from utils.infinidysk_v2_space_control import preflight_reuse

            plan["options"]["reclaim_source_space"] = True
            if not queue_blocked:
                try:
                    report(
                        "checking_reuse",
                        "Checking local storage reuse and retained source files.",
                    )
                    with reporter.scan(
                        "reuse_eligibility",
                        "Checking local storage reuse and retained source files.",
                    ) as measured:
                        preflight_reuse(
                            plan, check_cancel=reporter.check_cancel, progress=measured
                        )
                except (
                    ValueError,
                    OSError,
                    BackupStorageError,
                    InventoryError,
                ) as error:
                    plan["blockers"].append(str(error))
        if offload:
            plan["options"]["offload_legacy_blobs"] = True
            if not (plan.get("backup_storage") or {}).get("artifact_root"):
                plan["blockers"].append(
                    "Select a registered backup location on another filesystem for external legacy input."
                )
        plan["source_storage"] = {
            "mode": "archive_recovery" if reclaim else "retain_local",
            "reclaim_source_space": reclaim,
            "rollback_requires_archive": reclaim,
        }
        if offload:
            plan["source_storage"]["offload_legacy_blobs"] = True

        binding = copy.deepcopy(
            {
                key: plan[key]
                for key in (
                    "release_controls_schema",
                    "mode",
                    "options",
                    "source",
                    "target",
                    "inventory",
                )
            }
        )
        if plan.get("backup_storage"):
            binding["backup_storage"] = copy.deepcopy(plan["backup_storage"])
        binding["source"].pop("process_identity", None)
        for item in binding["inventory"]["consumers"]:
            item.pop("process_identity", None)
        for item in binding["inventory"]["mounts"]:
            item.pop("identity", None)
            item.pop("mounted", None)
        plan["plan_fingerprint"] = _digest(binding)
        plan["execution_identity_fingerprint"] = _digest(
            {
                "source": plan["source"]["process_identity"],
                "consumers": plan["inventory"]["consumers"],
                "mounts": plan["inventory"]["mounts"],
            }
        )
        postgres_size = None
        check = getattr(self.executor, "preflight", None)
        if callable(check):
            report(
                "checking_runtime",
                "Checking migration runtime, mount support and database identity.",
            )
            extra = check(copy.deepcopy(plan))
            if not isinstance(extra, dict):
                raise InfiniDyskV2MigrationError(
                    "Executor preflight returned an invalid result."
                )
            plan["blockers"].extend(str(item) for item in extra.get("blockers") or [])
            if provider in {"postgres", "postgresql"} and "postgres" in supported:
                source_binding = extra.get("source_binding")
                postgres_size = (
                    (source_binding or {}).get("database_size_bytes")
                    if isinstance(source_binding, dict)
                    else None
                )
                required = (
                    "physical_identity",
                    "schema_fingerprint",
                    "migration_history_fingerprint",
                    "terminal_migration",
                    "session_timezone",
                )
                if not isinstance(source_binding, dict) or any(
                    not source_binding.get(key) for key in required
                ):
                    # A size without a verified provider identity is not a
                    # complete source estimate, even if it is positive.
                    postgres_size = None
                    plan["blockers"].append(
                        "The PostgreSQL source needs a verified physical/schema identity preflight."
                    )
                else:
                    # Active source row/sequence contents may change until quiescence.
                    # Bind stable source identity/schema here; capture later records the
                    # complete exported-snapshot contents and restore proof.
                    retained_binding = {
                        key: copy.deepcopy(source_binding[key]) for key in required
                    }
                    retained_binding["server"] = copy.deepcopy(
                        source_binding.get("server")
                    )
                    plan["source"]["postgres_binding"] = retained_binding
                    plan["source"]["schema"] = retained_binding["terminal_migration"]
                    binding["source"]["postgres_binding"] = copy.deepcopy(
                        retained_binding
                    )
                    binding["source"]["schema"] = retained_binding["terminal_migration"]
                    columns = (
                        source_binding.get("tables", {})
                        .get("public.DavItems", {})
                        .get("columns")
                    )
                    if columns and all(
                        isinstance(row, (list, tuple))
                        and row
                        and isinstance(row[0], str)
                        for row in columns
                    ):
                        history_links = any(
                            row[0] == "HistoryItemId" for row in columns
                        )
        if mode == "migrate":
            # A failed live observation is not a legacy schema. Repeat this
            # preflight on submission, before any service stops.
            pin = None
            if type(history_links) is bool:
                pin = V2_RELEASE if history_links else LEGACY_IMPORTER
            else:
                plan["blockers"].append(
                    "Could not verify the source schema for importer selection. Let database writes settle and preview again."
                )
            plan["target"]["importer_version"] = pin
            binding["target"]["importer_version"] = pin
            if pin and target_runtime.exists():
                from utils.infinidysk_v2_prepared import verified_activation_runtime

                if (
                    not target_runtime.is_dir()
                    or os.path.ismount(target_runtime)
                    or (
                        any(target_runtime.iterdir())
                        and verified_activation_runtime(plan, target_service) != pin
                    )
                ):
                    plan["blockers"].append(
                        "The native program directory cannot be reused for this importer. Keep the retained program and recovery data. Review any previous job or choose an empty dedicated v2 runtime directory before previewing again."
                    )
        plan["plan_fingerprint"] = _digest(binding)
        plan["capacity"] = _unavailable_capacity()
        try:
            if queue_blocked:
                return plan
            report(
                "checking_capacity",
                "Measuring retained source files and available migration storage.",
            )
            plan["capacity"] = self._copy_capacity(
                plan, postgres_size=postgres_size, progress=reporter
            )
        except InfiniDyskV2Cancelled:
            raise
        except InfiniDyskV2CapacityError as error:
            plan["capacity"] = error.capacity
            plan["blockers"].append(str(error))
        except (InfiniDyskV2MigrationError, OSError) as error:
            plan["blockers"].append(str(error))
        return plan

    def status(self):
        with self._lock:
            config = self._config()
            service = config.get("infinidysk") or {}
            jobs = sorted(
                self._jobs(),
                key=lambda item: item.get("created_at_ns", item.get("created_at", 0)),
            )
            blocking = [
                job
                for job in jobs
                if self._effective_status(job) in ACTIVE | RECOVERY | PREPARED
            ]
            # A newer finished attempt must never hide older recovery evidence.
            selected = blocking[0] if blocking else (jobs[-1] if jobs else None)
            latest = self._public_job(selected)
            inventory = self._inventory(config, service)
            current_mount = (
                inventory["mounts"][0]["path"]
                if generation(service) == "1" and len(inventory["mounts"]) == 1
                else service.get("mount_path") or "/mnt/debrid/infinidysk"
            )
            blockers = []
            if generation(service) != "1":
                blockers.append("The service already selects generation 2.")
            if self.has_recovery_pending_job():
                blockers.append(
                    "A previous migration needs recovery before another can start."
                )
            elif self.has_blocking_job():
                blockers.append(
                    "An InfiniDysk 2 operation is already running. Its status is shown below."
                )
            if self.executor is None:
                blockers.append(
                    "The contained native migration executor is unavailable."
                )
            return {
                "protocol": PROTOCOL,
                "job_type": JOB_TYPE,
                "runtime_generation": generation(service),
                "importer_version": (
                    latest["importer_version"] if blocking else V2_RELEASE
                ),
                "mode": "migrate" if has_v1_data(service) else "fresh",
                "current": {
                    "mount_backend": service.get("mount_backend") or "rclone",
                    "mount_path": current_mount,
                    "database_provider": (
                        str(
                            (service.get("env") or {}).get("DATABASE_PROVIDER")
                            or (
                                "postgres"
                                if service.get("postgres_enabled")
                                else "sqlite"
                            )
                        ).lower()
                    ),
                    "import_strategy": "preserve",
                    "compatibility_auth_policy": (
                        compatibility_auth_policy(service)
                        if generation(service) == "2"
                        else {"enforced": False, "mode": None, "reason": None}
                    ),
                },
                "supported_mount_backends": ["rclone", "fuse"],
                "job": latest,
                "blocking_job_count": len(blocking),
                "capabilities": {
                    "external_blob_staging": True,
                    "async_preview": True,
                    "queue_omission": True,
                    "migration_stage_progress": True,
                    "migration_storage_work": True,
                },
                "preview_task": self._preview_controller().status()["task"],
                "eligibility": {"ready": not blockers, "blockers": blockers},
            }

    def _preview_controller(self):
        with self._lock:
            if self._preview_tasks is None:
                from utils.infinidysk_v2_preview import PreviewTasks

                self._preview_tasks = PreviewTasks(self)
            return self._preview_tasks

    def preview_start(self, request):
        return self._preview_controller().start(request)

    def preview_task(self, request=None):
        return self._preview_controller().status((request or {}).get("task_id"))

    def preview_cancel(self, request):
        return self._preview_controller().cancel(request.get("task_id"))

    def preview(self, options=None):
        return self._preview_controller().run_sync(options)

    def _compute_preview(self, options=None, *, progress=None):
        plan = self._plan(dict(options or {}), progress=progress)
        with self._lock:
            if self.has_blocking_job():
                plan["blockers"].append(
                    "A major migration is active or needs recovery."
                )
            token = secrets.token_urlsafe(32)
            expires = int(time.time()) + PREVIEW_TTL
            saved = {"plan": plan, "expires_at": expires, "used_for_start": False}
            self._write(
                self.state_root
                / "previews"
                / f"{hashlib.sha256(token.encode()).hexdigest()}.json",
                saved,
            )
            current = {
                "runtime_generation": "1",
                "database_provider": plan["source"]["provider"],
                "mount_backend": "rclone",
                "mount_path": plan["target"]["mount_path"],
            }
            return {
                "protocol": PROTOCOL,
                "job_type": JOB_TYPE,
                "ready": not plan["blockers"],
                "importer_version": importer_version(plan),
                "preview_token": token,
                "expires_at": expires,
                "preview_fingerprint": plan["plan_fingerprint"],
                "plan_fingerprint": plan["plan_fingerprint"],
                "confirmation_text": (
                    "MIGRATE INFINIDYSK TO V2"
                    if plan["mode"] == "migrate"
                    else "INSTALL INFINIDYSK V2"
                ),
                "current": current,
                "target": {
                    "runtime_generation": "2",
                    "importer_version": importer_version(plan),
                    "enabled": bool(plan["target"]["service"].get("enabled")),
                    "database_provider": "sqlite",
                    "mount_backend": plan["target"]["mount_backend"],
                    "mount_path": plan["target"]["mount_path"],
                    "runtime_dir": plan["target"]["runtime_dir"],
                    "data_dir": plan["target"]["data_dir"],
                    "compatibility_auth_policy": compatibility_auth_policy(
                        plan["target"]["service"]
                    ),
                },
                "backup_storage": (
                    {
                        key: copy.deepcopy(plan["backup_storage"].get(key))
                        for key in (
                            "mode",
                            "destination_id",
                            "name",
                            "path",
                            "storage_type",
                            "format",
                            "control_state_local",
                            "candidate_local",
                            "backups_retained",
                        )
                    }
                    if plan.get("backup_storage")
                    else {
                        "mode": "legacy_local_tree",
                        "destination_id": None,
                        "name": "Local retained backup",
                        "path": str(self.state_root / "backups"),
                        "storage_type": "local",
                        "format": "local_tree_v1",
                        "control_state_local": True,
                        "candidate_local": True,
                        "backups_retained": True,
                    }
                ),
                "source_storage": copy.deepcopy(plan["source_storage"]),
                "stage_plan": stage_plan(
                    plan, "prepare" if plan["mode"] == "migrate" else "cutover"
                ),
                "storage_work": storage_work(plan),
                "source_queue": copy.deepcopy(plan["source_queue"]),
                "capacity": copy.deepcopy(plan["capacity"]),
                "checks": [
                    {
                        "name": "source_schema",
                        "status": "verified_at_snapshot",
                        "minimum": MINIMUM_SCHEMA,
                    },
                    {
                        "name": "source_queue",
                        "status": (
                            "omitted_from_private_input"
                            if plan["options"].get("omit_queued_downloads")
                            else "must_be_empty_after_quiescence"
                        ),
                        "message": (
                            "Queued downloads will be left out of the private v2 import input. Original v1 queue records and all history remain retained."
                            if plan["options"].get("omit_queued_downloads")
                            else "Finish queued download tasks or choose to leave them out of v2. Completed and failed history is preserved; DUMB does not delete source queue tasks."
                        ),
                    },
                    {"name": "contained_native_import", "status": "required"},
                ],
                "blockers": list(plan["blockers"]),
                "warnings": [
                    *(
                        [
                            "The retained backend compatibility listener requires native admin authentication mode Required, locked by DUMB for each launch. Saved native authentication settings are unchanged; disable compatibility by using the same backend and frontend port to retain native Local/Disabled mode."
                        ]
                        if compatibility_auth_policy(plan["target"]["service"])[
                            "enforced"
                        ]
                        else []
                    ),
                    *(
                        [
                            "DUMB keeps rclone links and a 20-second directory cache. After activation, check the running release for optional directory refresh notifications."
                        ]
                        if plan["target"]["mount_backend"] == "rclone"
                        else []
                    ),
                    (
                        (
                            f"The v1 migration importer uses {importer_version(plan)}, can read NNTP, and requires a real contained rehearsal."
                            if importer_version(plan)
                            else "Run a new preview to verify the v1 importer before migration."
                        )
                        if plan["mode"] == "migrate"
                        else "Fresh setup installs the selected official InfiniDysk 2 release directly; it does not install v1 or use the v1 migration importer. Review the selected release's features and stability."
                    ),
                    (
                        "Keep independent backups. Rollback returns to retained v1 data and never merges later v2 writes."
                        if plan["mode"] == "migrate"
                        else "Keep independent backups. A fresh v2 installation does not create v1 data to roll back to."
                    ),
                    "Timezone, existing library paths and outputs are preserved; OIDC must be explicitly verified.",
                    (
                        "Rehearsal can temporarily stop all affected managed consumers and the v1 source."
                        if plan["mode"] == "migrate"
                        else "Fresh setup can temporarily stop affected managed services during guarded installation and mount changes."
                    ),
                    "Verify external media/Arr mount paths, remote mappings and existing symlink/STRM origins, and stop external writers and scanners during the upgrade. Managed mount readiness does not qualify external playback.",
                ],
                "inventory": plan["inventory"],
                "required_acknowledgements": list(ACKNOWLEDGEMENTS)
                + (
                    ["archive_recovery"]
                    if plan["options"].get("reclaim_source_space")
                    else []
                )
                + (
                    ["external_blob_staging"]
                    if plan["options"].get("offload_legacy_blobs")
                    else []
                ),
                "rehearsal_required": plan["mode"] == "migrate",
            }

    def _request_plan(self, request, *, revalidate=True):
        with self._lock:
            self._preview_controller().require_idle()
        token = str(request.get("preview_token") or "")
        if not _TOKEN.fullmatch(token):
            raise InfiniDyskV2MigrationError("Run a fresh preview before continuing.")
        path = (
            self.state_root
            / "previews"
            / f"{hashlib.sha256(token.encode()).hexdigest()}.json"
        )
        saved = self._read(path)
        if (
            not saved
            or saved["expires_at"] < int(time.time())
            or saved.get("used_for_start")
        ):
            raise InfiniDyskV2MigrationError("The preview expired or was already used.")
        plan = saved["plan"]
        confirmation = (
            "MIGRATE INFINIDYSK TO V2"
            if plan["mode"] == "migrate"
            else "INSTALL INFINIDYSK V2"
        )
        if request.get("confirmation") != confirmation:
            raise InfiniDyskV2MigrationError(f"Type {confirmation} to continue.")
        acknowledgements = request.get("acknowledgements") or {}
        if not isinstance(acknowledgements, dict) or any(
            acknowledgements.get(name) is not True
            for name in (
                list(ACKNOWLEDGEMENTS)
                + (
                    ["archive_recovery"]
                    if plan["options"].get("reclaim_source_space")
                    else []
                )
                + (
                    ["external_blob_staging"]
                    if plan["options"].get("offload_legacy_blobs")
                    else []
                )
            )
        ):
            raise InfiniDyskV2MigrationError(
                "Acknowledge backup, downtime, the selected release and feature differences, login policy, and downstream paths/playback."
            )
        if plan["blockers"]:
            raise InfiniDyskV2MigrationError("; ".join(plan["blockers"]))
        if revalidate:
            self._revalidate_reviewed_plan(plan)
        return plan, path, saved

    def _revalidate_reviewed_plan(self, plan, *, progress=None):
        current = self._plan(plan["options"], progress=progress)
        # A capacity failure can also prevent the private schema observation.
        # Report the actionable blocker before its secondary identity mismatch.
        if current["blockers"]:
            raise InfiniDyskV2MigrationError("; ".join(current["blockers"]))
        if (
            current["plan_fingerprint"]
            != plan.get("restored_plan_fingerprint", plan["plan_fingerprint"])
            or current["execution_identity_fingerprint"]
            != plan["execution_identity_fingerprint"]
        ):
            raise InfiniDyskV2MigrationError(
                "Configuration, runtime, source, mount or consumer identity changed; preview again."
            )

    def rehearse(self, request):
        return self._start(dict(request), "rehearsal")

    def start(self, request):
        return self._start(dict(request), "cutover")

    def prepare(self, request):
        return self._start(dict(request), "prepare")

    def _stage_retry_controller(self):
        from utils.infinidysk_v2_stage_retry import StageRetry

        with self._lock:
            if self._stage_retries is None:
                self._stage_retries = StageRetry(self)
            return self._stage_retries

    def _run_stage(self, job, operation, callback):
        return self._stage_retry_controller().run(job, operation, callback)

    def retry_stage(self, request):
        return self._stage_retry_controller().retry(dict(request))

    def activate(self, request):
        from utils.infinidysk_v2_prepared import PreparedMigration

        return PreparedMigration(self).start(request)

    def _start(self, request, mode):
        pause_on_error = request.get("pause_on_stage_error", False)
        if type(pause_on_error) is not bool:
            raise InfiniDyskV2MigrationError(
                "The DUMB step retry preference must be an explicit boolean."
            )
        plan, preview_path, saved = self._request_plan(request, revalidate=False)
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK, self._lock:
            self._preview_controller().require_idle()
            if self.has_blocking_job():
                raise InfiniDyskV2MigrationError(
                    "A major migration is active or needs recovery."
                )
            from utils.infinidysk_migration_admission import (
                infinidysk_external_mutation_active,
                infinidysk_namespace_migration_active,
                infinidysk_postgres_migration_active,
            )

            if (
                infinidysk_namespace_migration_active()
                or infinidysk_postgres_migration_active()
                or infinidysk_external_mutation_active()
            ):
                raise InfiniDyskV2MigrationError(
                    "Another migration or managed mutation owns admission."
                )
            latest = self._read(preview_path)
            if (
                not latest
                or latest.get("used_for_start")
                or latest["expires_at"] < int(time.time())
                or latest["plan"]["plan_fingerprint"] != plan["plan_fingerprint"]
            ):
                raise InfiniDyskV2MigrationError(
                    "The preview expired or changed before job admission."
                )
            if _digest(self._owned(self._config(), plan)) != _digest(
                self._owned(plan["config_snapshot"], plan)
            ):
                raise InfiniDyskV2MigrationError(
                    "Owned configuration changed before job admission; preview again."
                )
            saved = latest
            reviewed_report = None
            reviewed_proof = None
            if mode == "cutover" and plan["mode"] == "migrate":
                rehearsal = self._read(self._job_path(request.get("rehearsal_job_id")))
                if (
                    not rehearsal
                    or rehearsal.get("mode") != "rehearsal"
                    or rehearsal.get("status") != "rehearsed"
                    or (rehearsal.get("result") or {}).get("validated") is not True
                    or (rehearsal.get("result") or {}).get(
                        "download_credentials_verified"
                    )
                    is not True
                    or rehearsal.get("plan_fingerprint") != plan["plan_fingerprint"]
                ):
                    raise InfiniDyskV2MigrationError(
                        "A successful contained rehearsal with download-client credential preservation for this exact plan is required. Run a fresh rehearsal."
                    )
                reviewed_proof = {
                    "job_id": rehearsal["job_id"],
                    "reference": rehearsal.get("omission_proof_ref"),
                }
                self._read_omission_proof(rehearsal)
                reviewed_report = rehearsal.get("import_report")
                if reviewed_report and reviewed_report.get("review_required"):
                    if (
                        reviewed_report.get("status") != "review_required"
                        or (request.get("acknowledgements") or {}).get("skipped_media")
                        is not True
                        or request.get("skip_review_digest")
                        != reviewed_report.get("review_digest")
                    ):
                        raise InfiniDyskV2MigrationError(
                            "Review and explicitly acknowledge the exact skipped items from this rehearsal before cutover."
                        )
            job_id = secrets.token_hex(16)
            job = {
                "release_controls_schema": "standard-v1",
                "protocol": PROTOCOL,
                "job_type": JOB_TYPE,
                "job_id": job_id,
                "mode": mode,
                "stage_retry_enabled": pause_on_error,
                "source_storage": copy.deepcopy(
                    plan.get("source_storage")
                    or {
                        "mode": "retain_local",
                        "reclaim_source_space": False,
                        "rollback_requires_archive": False,
                    }
                ),
                "source_queue": copy.deepcopy(plan.get("source_queue")),
                "reviewed_skip_digest": (reviewed_report or {}).get("review_digest"),
                "reviewed_omission_proof": reviewed_proof,
                "status": "queued",
                "stage": "queued",
                "message": "Waiting for the guarded native migration worker.",
                "created_at": int(time.time()),
                "created_at_ns": time.time_ns(),
                "updated_at": int(time.time()),
                "worker_id": self._worker_id,
                "plan_fingerprint": plan["plan_fingerprint"],
                "plan": plan,
                "preview_record": str(preview_path),
                "result": None,
                "error": None,
                "snapshot": None,
                "activation_exposed": False,
                "activation_committed": False,
                "stage_progress": stage_plan(plan, mode),
            }
            self._active_id = job_id
            self._thread = threading.Thread(
                target=self._run,
                args=(job,),
                name=f"infinidysk-v2-{job_id[:8]}",
                daemon=True,
            )
            self._write(self._job_path(job_id), job)
            if mode in {"cutover", "prepare"}:
                saved["used_for_start"] = True
                self._write(preview_path, saved)
            try:
                self._thread.start()
            except Exception:
                job.update(
                    status="failed",
                    stage="failed",
                    message="The migration worker could not start.",
                )
                self._write(self._job_path(job_id), job)
                self._active_id = None
                raise
            return {"job": self._public_job(job)}

    def _progress(
        self, job, stage, message=None, *, finishing_rehearsal=False, **detail
    ):
        with self._lock:
            if not finishing_rehearsal:
                self._check_cancel(job)
            checkpoint(
                job,
                stage,
                completed=detail.pop("stage_steps_completed", ()),
                current=detail.pop("stage_step", None),
            )
            job.setdefault("execution", {}).update(copy.deepcopy(detail))
            if "import_progress" in detail:
                job["import_progress"] = copy.deepcopy(detail["import_progress"])
            job.update(
                status="running",
                stage=str(stage),
                message=str(message or stage)[:1000],
                updated_at=int(time.time()),
            )
            self._write(self._job_path(job["job_id"]), job)

    def _check_cancel(self, job):
        with self._lock:
            if (
                job["job_id"] in self._cancel_requested
                and job.get("status") != "rolling_back"
                and not self._rollback_active
            ):
                job["cancel_requested"] = True
                raise InfiniDyskV2Cancelled(
                    "Cancellation requested; stop the owned importer and restore v1."
                )

    def _recovery_progress(self, job, stage, message=None, **detail):
        # Cancellation must not interrupt the recovery that it requested.
        with self._lock:
            checkpoint(job, stage, recovery=True)
            job.setdefault("execution", {}).update(copy.deepcopy(detail))
            job.update(
                status="rolling_back",
                stage=str(stage),
                message=str(message or "Restoring the retained v1 service.")[:1000],
                updated_at=int(time.time()),
            )
            self._write(self._job_path(job["job_id"]), job)

    def cancel(self, request):
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK, self._lock:
            job = self._read(self._job_path(request.get("job_id")))
            if (
                not job
                or request.get("confirmation")
                != f"CANCEL INFINIDYSK V2 {job['job_id']}"
            ):
                raise InfiniDyskV2MigrationError(
                    "Confirm the exact running major migration to cancel."
                )
            if self._possibly_exposed(job):
                raise InfiniDyskV2MigrationError(
                    "Generation 2 may contain new writes. Use its consumer recovery controls; cancellation cannot restore v1."
                )
            if job.get("cancel_requested"):
                return {"job": self._public_job(job)}
            if not self._public_job(job)["can_cancel"]:
                raise InfiniDyskV2MigrationError(
                    "This migration is not cancellable. Use its retained rollback when recovery is required."
                )
            job.update(
                cancel_requested=True,
                message="Cancellation requested. Waiting for the owned worker to stop and restore v1; recovery remains protected.",
                updated_at=int(time.time()),
            )
            self._write(self._job_path(job["job_id"]), job)
            self._cancel_requested.add(job["job_id"])
            return {"job": self._public_job(job)}

    def _assert_stopped(self, plan):
        if self.process_handler is None:
            raise InfiniDyskV2MigrationError(
                "Managed process ownership is unavailable."
            )
        names = [plan["source"]["process_name"]]
        names.extend(item["process_name"] for item in plan["inventory"]["consumers"])
        names.extend(
            item["process_name"]
            for item in plan["inventory"]["mounts"]
            if item.get("process_name")
        )
        for name in names:
            if self._process_identity(name) is not None:
                raise InfiniDyskV2MigrationError(
                    f"{name} is still running; no source snapshot was taken."
                )

    def _check_source_queue(self, job):
        plan = job["plan"]
        if plan["mode"] != "migrate":
            return None
        self._assert_stopped(plan)
        self._check_cancel(job)
        self._progress(
            job,
            "checking_queue",
            "Checking the stopped download queue before the migration backup.",
        )
        try:
            observed = inspect_queue(
                plan,
                captured=True,
                check=lambda: self._check_cancel(job),
                scratch_root=self._directory(self.state_root / "queue-checks"),
            )
        except QueueInputError as error:
            raise InfiniDyskV2MigrationError(str(error)) from None
        except (OSError, sqlite3.Error):
            raise InfiniDyskV2MigrationError(
                "The stopped InfiniDysk 1 download queue could not be verified; no source tasks were changed."
            ) from None
        previous = job.get("cold_queue")
        if previous and not queue_matches(previous, observed):
            raise InfiniDyskV2MigrationError(
                "The stopped source download queue changed before capture; source tasks were retained."
            )
        job["cold_queue"] = observed
        job["source_queue"] = public_queue(plan["options"], observed, captured=True)
        self._progress(
            job,
            "checking_queue",
            "Verified the stopped source download queue before database backup or source copying.",
        )
        if observed["count"] and not plan["options"].get("omit_queued_downloads"):
            raise InfiniDyskV2MigrationError(empty_queue_message(observed["count"]))
        return observed

    def _prepare_import_database(self, job):
        if not job["plan"]["options"].get("omit_queued_downloads"):
            return None
        workspace = self._workspace(job)
        snapshot = job.get("snapshot") or {}
        source = Path(snapshot["source_database"])
        candidate = Path(workspace["candidate_data"])
        root = self._directory(Path(workspace["root"]))
        source_bytes = source.stat().st_size
        wal = Path(str(source) + "-wal")
        if wal.exists():
            source_bytes += wal.stat().st_size
        _capacity_check(_queue_input_allocations(root, candidate, source_bytes))
        self._progress(
            job,
            "preparing_import_database",
            "Preparing a separate queue-free v2 input. Original v1 queued downloads and history remain retained.",
        )
        receipt = create_import_input(
            source,
            root / "native-import-no-queue.sqlite",
            job["cold_queue"],
            check=lambda: self._assert_job_owner(job),
            progress=lambda stage, message, **detail: self._progress(
                job, stage, message, **detail
            ),
        )
        self._stage_candidate_database(
            candidate,
            root / "native-import-no-queue.sqlite",
            snapshot["candidate_identity"],
        )
        job["queue_input"] = receipt
        job["source_queue"] = public_queue(
            job["plan"]["options"],
            job["cold_queue"],
            captured=True,
            omitted=receipt["omitted_count"],
        )
        self._write(self._job_path(job["job_id"]), job)
        return receipt

    def _verify_queue_input(self, job):
        if not job["plan"]["options"].get("omit_queued_downloads"):
            return None
        snapshot = job.get("snapshot") or {}
        verify_import_input(
            snapshot["source_database"],
            Path(self._workspace(job)["candidate_data"]) / "db.sqlite",
            job.get("queue_input") or {},
            check=lambda: self._assert_job_owner(job),
        )
        job["queue_input_verified"] = True
        self._write(self._job_path(job["job_id"]), job)
        return True

    def _source_schema(
        self, database, *, allow_queued=False, expected_queue=None, check=None
    ):
        value = database.lstat()
        if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
            raise InfiniDyskV2MigrationError(
                "The captured source database must be a direct regular file."
            )
        descriptor = os.open(database, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            header = os.read(descriptor, 20)
        finally:
            os.close(descriptor)
        if (
            header[:16] != b"SQLite format 3\x00"
            or header[18:20] != b"\x01\x01"
            or any(
                Path(str(database) + suffix).exists()
                or Path(str(database) + suffix).is_symlink()
                for suffix in ("-wal", "-shm", "-journal")
            )
        ):
            raise InfiniDyskV2MigrationError(
                "The captured source database must be closed and standalone; retain its original WAL backup."
            )
        with closing(
            sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True)
        ) as connection:
            rows = connection.execute(
                "SELECT MigrationId FROM __EFMigrationsHistory ORDER BY MigrationId"
            ).fetchall()
            terminal = str(rows[-1][0]) if rows else ""
            if terminal[:14] < MINIMUM_SCHEMA:
                raise InfiniDyskV2MigrationError(
                    "The captured source schema is older than the v1.3 import floor."
                )
            history_links = has_history_links(connection)
            queue = sqlite_queue(
                connection, identities=expected_queue is not None, check=check
            )
            queued = queue["count"]
            if expected_queue is not None and not queue_matches(expected_queue, queue):
                raise InfiniDyskV2MigrationError(
                    "The captured download queue changed after the stopped-source check; source tasks were retained."
                )
            if queued and not allow_queued:
                raise InfiniDyskV2MigrationError(
                    f"The captured InfiniDysk 1 download queue contains {queued} item(s). "
                    "Finish or explicitly remove those download tasks using InfiniDysk or the Arr download-client controls, then rehearse again. "
                    "Failed history entries alone do not block this check; DUMB did not delete any queue entries."
                )
            oidc = False
            try:
                values = connection.execute(
                    "SELECT ConfigName, ConfigValue FROM ConfigItems"
                )
                oidc = any(
                    "oidc" in str(name).lower()
                    and str(value).lower() not in {"", "false", "0", "none", "null"}
                    for name, value in values
                )
            except sqlite3.OperationalError:
                raise InfiniDyskV2MigrationError(
                    "The captured source settings cannot be inspected safely."
                ) from None
            names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            if len(names) > 128:
                raise InfiniDyskV2MigrationError(
                    "The captured source table inventory exceeds its bound."
                )
            counts = {}
            for name in names:
                if check is not None:
                    check()
                quoted = str(name).replace('"', '""')
                counts[str(name)] = connection.execute(
                    f'SELECT COUNT(*) FROM "{quoted}"'
                ).fetchone()[0]
        return {
            "terminal_migration": terminal,
            "history_links": history_links,
            "queue_count": queued,
            "oidc_configured": oidc,
            "tables": counts,
            "database_path": str(database),
        }

    def _fingerprint(self, job, source, **options):
        capacity = job["plan"].get("capacity") or {}
        summary = capacity.get("source") or {}
        total = None
        for row in summary.get("roots") or []:
            if not isinstance(row, dict):
                continue
            if str(source) == job["plan"]["source"].get(row.get("role")):
                candidate = row.get("logical_bytes")
                if type(candidate) is int and candidate >= 0:
                    total = candidate
        if total is None and summary.get("root_count") == 1:
            candidate = summary.get("logical_bytes")
            if type(candidate) is int and candidate >= 0:
                total = candidate

        def verify():
            telemetry = IOProgress(
                lambda stage, message, **detail: self._progress(
                    job, stage, message, **detail
                ),
                "source_fingerprint",
                total=total,
                total_is_estimate=total is not None,
                check=lambda: self._assert_job_owner(job),
                message="Reading retained source content to verify its complete fingerprint.",
            )
            result = _source_fingerprint(source, progress=telemetry.add, **options)
            telemetry.finish()
            return result

        return self._run_stage(job, "source_fingerprint", verify)

    def _capture(self, job, workspace, postgres_snapshot=None):
        with self._lock:
            if job.get("snapshot") or job.get("capture_lease"):
                raise InfiniDyskV2MigrationError(
                    "The source snapshot was already captured or is being captured."
                )
            nonce = secrets.token_hex(16)
            job["capture_lease"] = nonce
            self._write(self._job_path(job["job_id"]), job)
        plan = job["plan"]

        def owner_check():
            with self._lock:
                if (
                    self._active_id != job["job_id"]
                    or job.get("worker_id") != self._worker_id
                    or job.get("capture_lease") != nonce
                    or job.get("status") not in ACTIVE
                ):
                    raise InfiniDyskV2MigrationError(
                        "The source capture worker no longer owns publication."
                    )

        owner_check()
        self._assert_stopped(plan)
        for key, expected in (
            ("data_dir", plan["source"].get("data_identity")),
            (
                "runtime_dir",
                (plan["source"].get("runtime_identity") or {}).get("directory"),
            ),
        ):
            if _identity(Path(plan["source"][key])) != expected:
                raise InfiniDyskV2MigrationError(
                    "An original source root changed before capture."
                )
        if not job.get("cold_queue"):
            self._check_source_queue(job)
        self._copy_capacity(plan, postgres_snapshot=postgres_snapshot)
        self._progress(
            job, "snapshotting", "Retaining the complete original v1 data and runtime."
        )
        if (plan.get("backup_storage") or {}).get("mode") == "cold_archive":
            snapshot = self._capture_archive(
                job, workspace, postgres_snapshot, owner_check
            )
        else:
            snapshot = self._capture_local_trees(job, workspace, postgres_snapshot)
        with self._lock:
            owner_check()
            job["snapshot"] = snapshot
            job.pop("capture_lease", None)
            self._write(self._job_path(job["job_id"]), job)
        return copy.deepcopy(snapshot)

    def _closed_source_database(self, job, source, root):
        source_bytes = sum(
            path.stat().st_size
            for path in (
                source,
                Path(str(source) + "-wal"),
                Path(str(source) + "-journal"),
            )
            if path.exists()
        )
        _capacity_check([(root, source_bytes * 2 + 64 * 1024**2, "local_verification")])
        database = root / "source-database.sqlite"
        descriptor = os.open(
            database, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        os.close(descriptor)
        check = lambda: self._assert_job_owner(job)
        self._progress(
            job,
            "snapshotting",
            "Creating a closed original database for native verification; the raw retained v1 tree stays unchanged.",
        )
        with _private_sqlite_copy(source, check=check, scratch_root=root) as temporary:
            with (
                closing(
                    sqlite3.connect(f"file:{quote(str(temporary))}?mode=ro", uri=True)
                ) as original,
                closing(sqlite3.connect(database)) as closed,
            ):
                original.backup(closed, pages=128, progress=lambda *_: check())
                closed.execute("PRAGMA journal_mode=DELETE")
                if closed.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise InfiniDyskV2MigrationError(
                        "The closed original source database did not validate."
                    )
        with database.open("rb") as handle:
            os.fsync(handle.fileno())
        check()
        return database

    def _capture_local_trees(self, job, workspace, postgres_snapshot=None):
        plan = job["plan"]
        root = self._directory(Path(workspace["root"]))
        self._write(Path(workspace["config_backup"]), plan["config_snapshot"])
        copied = {}
        originals = {}
        if plan["mode"] == "migrate" and plan["source"]["provider"] == "sqlite":
            original_db = Path(plan["source"]["data_dir"]) / "db.sqlite"
            info = original_db.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InfiniDyskV2MigrationError(
                    "The original source database is linked or unsafe."
                )
        for label, key in (("data", "data_dir"), ("runtime", "runtime_dir")):
            source = Path(plan["source"][key])
            if str(source) in copied:
                continue
            destination = root / f"source-{label}"
            if source.exists():
                if destination.exists():
                    raise InfiniDyskV2MigrationError(
                        "A retained snapshot path is already occupied."
                    )
                originals[str(source)] = self._fingerprint(
                    job,
                    source,
                    scratch_root=root,
                    validate_links=label == "data",
                    role=f"Retained v1 {label}",
                )
                shutil.copytree(source, destination, symlinks=True)
                if (
                    self._fingerprint(
                        job,
                        destination,
                        scratch_root=root,
                        validate_links=label == "data",
                        role=f"Copied v1 {label}",
                    )
                    != originals[str(source)]
                ):
                    raise InfiniDyskV2MigrationError(
                        "The retained source copy did not verify."
                    )
            else:
                destination.mkdir(mode=0o700)
            copied[str(source)] = str(destination)
        data_snapshot = Path(copied[plan["source"]["data_dir"]])
        schema = None
        if plan["mode"] == "migrate":
            database = data_snapshot / "db.sqlite"
            if plan["source"]["provider"] == "sqlite":
                database = self._closed_source_database(job, database, root)
            if plan["source"]["provider"] in {"postgres", "postgresql"}:
                receipt = postgres_snapshot or {}
                if (
                    receipt.get("verified_restore") is not True
                    or receipt.get("source_read_only") is not True
                    or not receipt.get("physical_identity")
                ):
                    raise InfiniDyskV2MigrationError(
                        "A verified independent PostgreSQL dump and read-only native snapshot are required."
                    )
                staged = Path(receipt.get("staged_sqlite") or "")
                dump = Path(receipt.get("dump_path") or "")
                if (
                    root not in staged.resolve().parents
                    or root not in dump.resolve().parents
                    or not staged.is_file()
                    or not dump.is_file()
                ):
                    raise InfiniDyskV2MigrationError(
                        "PostgreSQL backup artifacts are outside this private job."
                    )
                database = staged
            schema = self._source_schema(
                database,
                allow_queued=plan["options"].get("omit_queued_downloads") is True,
                expected_queue=job.get("cold_queue"),
                check=lambda: self._assert_job_owner(job),
            )
        candidate = Path(workspace["candidate_data"])
        self._progress(
            job,
            "preparing_candidate",
            "Preparing the independent native import input.",
            stage_steps_completed=["save_recovery"],
            stage_step="prepare_input",
        )
        _path(candidate.parent)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        if candidate.exists():
            raise InfiniDyskV2MigrationError("The private candidate path is occupied.")
        candidate.mkdir(mode=0o700)
        shutil.copytree(data_snapshot, candidate, symlinks=True, dirs_exist_ok=True)
        os.chmod(candidate, 0o700)
        candidate_identity = _identity(candidate)
        if schema:
            self._stage_candidate_database(candidate, database, candidate_identity)
        snapshot = {
            "candidate_identity": candidate_identity,
            "source_snapshot": str(root),
            "data_snapshot": str(data_snapshot),
            "runtime_snapshot": copied[plan["source"]["runtime_dir"]],
            "config_backup": workspace["config_backup"],
            "source_schema": schema,
            "source_database": str(database) if schema else None,
            "original_fingerprints": originals,
            "snapshot_fingerprint": _digest(originals),
            "postgres_snapshot": postgres_snapshot,
        }
        return snapshot

    def _stage_candidate_database(self, candidate, database, expected_identity):
        from utils.infinidysk_v2_archive import _source_leaf

        with _source_leaf(candidate, "db.sqlite", expected_identity) as (parent, leaf):
            # Remove only copied private sidecars. An old v1 SQLite WAL must
            # never be replayed against the authoritative PostgreSQL staging DB.
            for suffix in ("-wal", "-shm", "-journal"):
                name = leaf + suffix
                try:
                    value = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not (stat.S_ISREG(value.st_mode) or stat.S_ISLNK(value.st_mode)):
                    raise InfiniDyskV2MigrationError(
                        "A copied database sidecar is not safely replaceable."
                    )
                os.unlink(name, dir_fd=parent)
            try:
                value = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                value = None
            if value is not None and not (
                stat.S_ISREG(value.st_mode) or stat.S_ISLNK(value.st_mode)
            ):
                raise InfiniDyskV2MigrationError(
                    "The private candidate database is not safely replaceable."
                )
            temporary = ".dumb-postgres-snapshot-" + secrets.token_hex(16)
            source_fd = os.open(database, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                expected = os.fstat(source_fd)
                if not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
                    raise InfiniDyskV2MigrationError(
                        "The closed staging database is linked or unsafe."
                    )
                target_fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
                with (
                    os.fdopen(target_fd, "wb") as target,
                    os.fdopen(os.dup(source_fd), "rb") as source,
                ):
                    shutil.copyfileobj(source, target, 1024 * 1024)
                    target.flush()
                    os.fsync(target.fileno())
                after = os.fstat(source_fd)
                fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                if any(getattr(expected, key) != getattr(after, key) for key in fields):
                    raise InfiniDyskV2MigrationError(
                        "The closed staging database changed during its private copy."
                    )
                os.replace(temporary, leaf, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(source_fd)
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def _capture_archive(self, job, workspace, postgres_snapshot, owner_check):
        from utils.backup_storage import get_backup_storage
        from utils.infinidysk_v2_archive import create_retained_archive, _source_leaf

        plan = job["plan"]
        root = self._directory(Path(workspace["root"]))
        self._write(Path(workspace["config_backup"]), plan["config_snapshot"])
        originals = {}
        for key in ("data_dir", "runtime_dir"):
            source = plan["source"][key]
            if source not in originals:
                originals[source] = self._fingerprint(
                    job,
                    source,
                    scratch_root=root,
                    validate_links=source == plan["source"]["data_dir"],
                    role="Retained v1 source",
                )
        validation = self._directory(root / "source-database")
        schema = None
        extras = {}
        if plan["mode"] == "migrate":
            if plan["source"]["provider"] in {"postgres", "postgresql"}:
                proof = postgres_snapshot or {}
                if (
                    proof.get("verified_restore") is not True
                    or proof.get("source_read_only") is not True
                    or not proof.get("physical_identity")
                ):
                    raise InfiniDyskV2MigrationError(
                        "A verified independent PostgreSQL dump and read-only native snapshot are required."
                    )
                database = Path(proof.get("staged_sqlite") or "")
                dump = Path(proof.get("dump_path") or "")
                if any(
                    root not in path.resolve().parents
                    or not path.is_file()
                    or path.is_symlink()
                    for path in (database, dump)
                ):
                    raise InfiniDyskV2MigrationError(
                        "PostgreSQL source artifacts must remain inside this local job."
                    )
                extras["v1-postgres.dump"] = dump
                metadata = root / "v1-postgres-snapshot.json"
                if metadata.is_file():
                    extras["v1-postgres-snapshot.json"] = metadata
            else:
                raw = self._directory(validation / "raw")
                source_root = Path(plan["source"]["data_dir"])
                for name in (
                    "db.sqlite",
                    "db.sqlite-wal",
                    "db.sqlite-shm",
                    "db.sqlite-journal",
                ):
                    source = source_root / name
                    if not source.exists() and not source.is_symlink():
                        continue
                    value = source.lstat()
                    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
                        raise InfiniDyskV2MigrationError(
                            "A source SQLite file or sidecar is linked or unsafe."
                        )
                    with _source_leaf(
                        source_root, name, plan["source"].get("data_identity")
                    ) as (parent, leaf):
                        descriptor = os.open(
                            leaf,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=parent,
                        )
                        with os.fdopen(descriptor, "rb") as handle:
                            opened = os.fstat(handle.fileno())
                            before = (
                                value.st_dev,
                                value.st_ino,
                                value.st_size,
                                value.st_mtime_ns,
                                value.st_ctime_ns,
                            )
                            if (
                                opened.st_dev,
                                opened.st_ino,
                                opened.st_size,
                                opened.st_mtime_ns,
                                opened.st_ctime_ns,
                            ) != before:
                                raise InfiniDyskV2MigrationError(
                                    "A source SQLite file changed before its local validation copy."
                                )
                            destination_fd = os.open(
                                raw / name,
                                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                0o600,
                            )
                            with os.fdopen(destination_fd, "wb") as destination:
                                shutil.copyfileobj(handle, destination, 1024 * 1024)
                                destination.flush()
                                os.fsync(destination.fileno())
                            after = os.fstat(handle.fileno())
                            if (
                                after.st_dev,
                                after.st_ino,
                                after.st_size,
                                after.st_mtime_ns,
                                after.st_ctime_ns,
                            ) != before:
                                raise InfiniDyskV2MigrationError(
                                    "A source SQLite file changed during its local validation copy."
                                )
                database = validation / "source-database.sqlite"
                descriptor = os.open(
                    database,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                )
                os.close(descriptor)
                # SQLite sees only private copies here, including their WAL.
                # Its backup API produces one closed, independently usable DB.
                with closing(
                    sqlite3.connect(
                        f"file:{quote(str(raw / 'db.sqlite'))}?mode=ro", uri=True
                    )
                ) as original:
                    with closing(sqlite3.connect(database)) as closed:
                        original.backup(closed)
                        closed.execute("PRAGMA journal_mode=DELETE")
                        if (
                            closed.execute("PRAGMA integrity_check").fetchone()[0]
                            != "ok"
                        ):
                            raise InfiniDyskV2MigrationError(
                                "The standalone local source database did not validate."
                            )
                with database.open("rb") as handle:
                    os.fsync(handle.fileno())
                shutil.rmtree(raw)
            schema = self._source_schema(
                database,
                allow_queued=plan["options"].get("omit_queued_downloads") is True,
                expected_queue=job.get("cold_queue"),
                check=lambda: self._assert_job_owner(job),
            )
            extras["source-database.sqlite"] = database
        storage = get_backup_storage(self.config_manager)
        archived = create_retained_archive(
            plan,
            workspace,
            storage,
            originals,
            progress=lambda stage, message=None, **detail: self._progress(
                job, stage, message, **detail
            ),
            extra_files=extras,
            owner_check=owner_check,
            readback_retry=lambda callback: self._run_stage(
                job, "archive_readback", callback
            ),
            write_retry=lambda callback: self._run_stage(
                job, "archive_write", callback
            ),
        )
        owner_check()
        # Catch newly created/changed source entries after archive enumeration,
        # before they can enter an unbacked candidate or native conversion.
        for source, fingerprint in originals.items():
            if (
                self._fingerprint(
                    job,
                    source,
                    scratch_root=root,
                    validate_links=source == plan["source"]["data_dir"],
                )
                != fingerprint
            ):
                raise InfiniDyskV2MigrationError(
                    "An original source changed after its complete archive was verified."
                )
        snapshot = {
            "format_version": 2,
            "backup_format": "pax_tar_v1",
            "source_snapshot": str(root),
            "config_backup": workspace["config_backup"],
            "source_schema": schema,
            "source_database": str(database) if schema else None,
            "original_fingerprints": originals,
            "snapshot_fingerprint": _digest(originals),
            "postgres_snapshot": postgres_snapshot,
            "cold_archive": archived["receipt"],
            "archive_roots": archived["archive_roots"],
            "candidate_identity": None,
            "source_logical_bytes": _source_summary(
                plan["source"]["data_dir"], validate_links=True
            )["bytes"],
        }

        candidate = Path(workspace["candidate_data"])
        self._progress(
            job,
            "preparing_candidate",
            "Preparing native import input from the verified recovery copy.",
            stage_steps_completed=["save_recovery"],
            stage_step="prepare_input",
        )
        _path(candidate.parent)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        if candidate.exists() or candidate.is_symlink():
            raise InfiniDyskV2MigrationError("The private candidate path is occupied.")
        source_data = Path(plan["source"]["data_dir"])
        if plan["options"].get("reclaim_source_space"):
            from utils.infinidysk_v2_space_control import SpaceReuse

            SpaceReuse(self).prepare(job, workspace, snapshot, owner_check)
        else:
            candidate.mkdir(mode=0o700)
            if source_data.exists():
                shutil.copytree(
                    source_data, candidate, symlinks=True, dirs_exist_ok=True
                )
        os.chmod(candidate, 0o700)
        candidate_identity = _identity(candidate)
        self._progress(
            job,
            "snapshotting",
            "Verifying the independent local candidate.",
            candidate_identity=candidate_identity,
        )
        if (
            self._fingerprint(job, candidate, scratch_root=root, validate_links=True)
            != originals[plan["source"]["data_dir"]]
        ):
            raise InfiniDyskV2MigrationError(
                "The independent local candidate did not match its complete retained source."
            )
        if snapshot.get("space_recovery"):
            snapshot["space_recovery"]["native_mutations_authorized"] = True
            self._write(self._job_path(job["job_id"]), job)
        if schema:
            self._stage_candidate_database(candidate, database, candidate_identity)
        if plan["options"].get("offload_legacy_blobs"):
            from utils.infinidysk_v2_blob_staging import ExternalBlobStaging

            ExternalBlobStaging(self).prepare(job, workspace, snapshot, owner_check)
            self._external_capacity_after_release(
                job, postgres_snapshot=postgres_snapshot
            )
        owner_check()
        snapshot["candidate_identity"] = candidate_identity
        return snapshot

    def _validate_receipt(self, job, receipt):
        if job["plan"]["options"].get("omit_queued_downloads") and (
            receipt.get("queue_omission_verified") is not True
            or job.get("queue_input_verified") is not True
            or not job.get("queue_input")
        ):
            raise InfiniDyskV2MigrationError(
                "The native import did not verify its separate queue-free working input."
            )
        required = (
            "execution_verified",
            "isolation_verified",
            "import_complete",
            "inventory_verified",
        )
        if not isinstance(receipt, dict) or any(
            receipt.get(key) is not True for key in required
        ):
            raise InfiniDyskV2MigrationError(
                "Native execution did not supply its complete verified acceptance receipt."
            )
        if (
            job["plan"].get("mode") == "migrate"
            and receipt.get("download_credentials_verified") is not True
        ):
            raise InfiniDyskV2MigrationError(
                "The native import did not verify download-client credential preservation. Run a fresh rehearsal before cutover."
            )
        if job["plan"].get("mode") == "migrate":
            pin = importer_version(job["plan"])
            if pin is None or receipt.get("importer_version", LEGACY_IMPORTER) != pin:
                raise InfiniDyskV2MigrationError(
                    "Native execution did not verify the reviewed importer version."
                )
        protection = (
            "archive_recovery_verified"
            if job["plan"]["options"].get("reclaim_source_space")
            else "source_untouched"
        )
        if receipt.get(protection) is not True:
            raise InfiniDyskV2MigrationError(
                "The original source or its archive recovery was not verified."
            )
        if receipt.get("plan_fingerprint") != job["plan_fingerprint"]:
            raise InfiniDyskV2MigrationError(
                "Native execution was not bound to this exact plan."
            )
        report = receipt.get("report")
        if (
            not isinstance(report, dict)
            or report.get("failed_files") != 0
            or type(report.get("skipped_files")) is not int
            or report["skipped_files"] < 0
        ):
            raise InfiniDyskV2MigrationError(
                "The native import report contains skipped/failed files or is incomplete."
            )
        diagnostics = report.get("import_report")
        if report["skipped_files"]:
            if (
                not isinstance(diagnostics, dict)
                or diagnostics.get("status") != "review_required"
                or diagnostics.get("review_required") is not True
                or diagnostics.get("blocking_reasons")
                or not re.fullmatch(
                    r"[0-9a-f]{64}", str(diagnostics.get("review_digest") or "")
                )
            ):
                raise InfiniDyskV2MigrationError(
                    "The skipped media do not have a complete reconciled native report."
                )
        if job["plan"].get("mode") == "migrate":
            from utils.infinidysk_v2_omissions import (
                validate_omission_proof,
                verify_omission_subset,
            )

            proof = report.get("omission_proof")
            if proof is None:
                proof = self._read_omission_proof(
                    job, receipt.get("omission_proof_ref")
                )
            validate_omission_proof(proof)
            if len(proof["omitted"]) != report["skipped_files"] or (
                report["skipped_files"]
                and proof["review_digest"] != diagnostics.get("review_digest")
            ):
                raise InfiniDyskV2MigrationError(
                    "The complete omission proof does not match the reconciled native report."
                )
            if job["mode"] == "cutover":
                reviewed = job.get("reviewed_omission_proof") or {}
                reviewed_job = {
                    "job_id": reviewed.get("job_id"),
                    "plan_fingerprint": job["plan_fingerprint"],
                    "omission_proof_ref": reviewed.get("reference"),
                }
                verify_omission_subset(self._read_omission_proof(reviewed_job), proof)
        return receipt

    def _read_omission_proof(self, job, reference=None):
        from utils.infinidysk_v2_omission_store import read_proof

        job_id = job.get("job_id")
        self._job_path(job_id)
        return read_proof(
            self.state_root / "backups" / job_id,
            job_id,
            job["plan_fingerprint"],
            reference if reference is not None else job.get("omission_proof_ref"),
        )

    def _assert_job_owner(self, job):
        with self._lock:
            self._check_cancel(job)
            if (
                self._active_id != job["job_id"]
                or job.get("worker_id") != self._worker_id
                or job.get("status") not in ACTIVE
            ):
                raise InfiniDyskV2MigrationError(
                    "The native import worker no longer owns acceptance."
                )

    def _accept(self, job, receipt, *, persist_proof=True):
        self._assert_job_owner(job)
        self._validate_receipt(job, receipt)
        if (receipt.get("report") or {}).get("import_report") is not None:
            job["import_report"] = copy.deepcopy(receipt["report"]["import_report"])
        snapshot = job.get("snapshot")
        if not snapshot:
            raise InfiniDyskV2MigrationError("No verified retained v1 snapshot exists.")
        if job["plan"]["options"].get("offload_legacy_blobs"):
            from utils.infinidysk_v2_blob_staging import ExternalBlobStaging

            if receipt.get("external_blob_staging_verified") is not True:
                raise InfiniDyskV2MigrationError(
                    "The external legacy input has no verified read-only import receipt."
                )
            ExternalBlobStaging(self)._record(job)
        if (snapshot.get("source_schema") or {}).get("oidc_configured") and receipt.get(
            "oidc_policy_verified"
        ) is not True:
            raise InfiniDyskV2MigrationError(
                "The migrated OIDC policy has not been verified."
            )
        self._assert_stopped(job["plan"])
        if snapshot.get("space_recovery"):
            from utils.infinidysk_v2_space_control import SpaceReuse

            SpaceReuse(self).verify(job)
            if _identity(job["plan"]["source"]["data_dir"]) is not None:
                raise InfiniDyskV2MigrationError(
                    "The reused v1 source path was unexpectedly recreated."
                )
        for source, fingerprint in snapshot["original_fingerprints"].items():
            data = Path(job["plan"]["source"]["data_dir"])
            if snapshot.get("space_recovery") and (
                Path(source) == data or data in Path(source).parents
            ):
                continue
            if (
                self._fingerprint(
                    job,
                    source,
                    scratch_root=snapshot["source_snapshot"],
                    validate_links=source == job["plan"]["source"]["data_dir"],
                    role="Retained v1 source",
                )
                != fingerprint
            ):
                raise InfiniDyskV2MigrationError(
                    "The original v1 source changed during native execution."
                )
        with self._lock:
            self._assert_job_owner(job)
            if job["plan"].get("mode") == "migrate" and persist_proof:
                from utils.infinidysk_v2_omission_store import write_proof

                proof = receipt["report"].pop("omission_proof")
                reference = write_proof(
                    self._directory(Path(self._workspace(job)["root"])),
                    job["job_id"],
                    job["plan_fingerprint"],
                    proof,
                )
                job["omission_proof_ref"] = reference
                receipt["omission_proof_ref"] = copy.deepcopy(reference)
            # The full report has its own bounded private file. Ordinary job
            # state/receipts must not duplicate it or the complete consent proof.
            receipt.pop("native_report_private", None)
            job["accepted_import"] = {
                "validated": True,
                "snapshot_fingerprint": snapshot["snapshot_fingerprint"],
                "plan_fingerprint": job["plan_fingerprint"],
            }
            self._write(self._job_path(job["job_id"]), job)
            return copy.deepcopy(job["accepted_import"])

    def _owned(self, config, plan):
        result = []
        for path in plan["owned_config_paths"]:
            current = config
            for key in path[:-1]:
                current = current.get(key) if isinstance(current, dict) else None
            exists = isinstance(current, dict) and path[-1] in current
            result.append(
                {
                    "path": path,
                    "exists": exists,
                    "value": copy.deepcopy(current.get(path[-1])) if exists else None,
                }
            )
        return result

    def _owned_for_job(self, config, job):
        records = self._owned(config, job["plan"])
        # This passive backup preference did not exist in old job receipts.
        # Its new empty default cannot invalidate an otherwise exact recovery
        # fingerprint; a selected destination or any other edit still does.
        original = (job["plan"].get("config_snapshot") or {}).get("infinidysk") or {}
        if "backup_destination_id" not in original:
            for record in records:
                value = record.get("value")
                if (
                    record["path"] == ["infinidysk"]
                    and isinstance(value, dict)
                    and value.get("backup_destination_id") == ""
                ):
                    value.pop("backup_destination_id")
        return records

    def _restore_config(self, job):
        plan = job["plan"]
        config = getattr(self.config_manager, "config", None)
        if not isinstance(config, dict):
            raise InfiniDyskV2MigrationError(
                "Managed configuration is unavailable for rollback."
            )
        expected = job.get("activation_fingerprint") or _digest(
            self._owned_for_job(plan["config_snapshot"], job)
        )
        if _digest(self._owned_for_job(config, job)) != expected:
            raise InfiniDyskV2MigrationError(
                "Task-owned configuration changed after cutover; inspect recovery before restoring it."
            )
        for record in self._owned(plan["config_snapshot"], plan):
            current = config
            for key in record["path"][:-1]:
                current = current.setdefault(key, {})
            if record["exists"]:
                current[record["path"][-1]] = copy.deepcopy(record["value"])
            else:
                current.pop(record["path"][-1], None)
        self.config_manager.save_config(plan["source"]["process_name"])

    def _activate_config(self, job, prepared_service=None):
        if not job.get("accepted_import"):
            raise InfiniDyskV2MigrationError(
                "A verified native import must precede configuration activation."
            )
        plan = job["plan"]
        config = getattr(self.config_manager, "config", None)
        if _digest(self._owned_for_job(config, job)) != _digest(
            self._owned_for_job(plan["config_snapshot"], job)
        ):
            raise InfiniDyskV2MigrationError(
                "Task-owned configuration changed during migration."
            )
        prepared = copy.deepcopy(prepared_service or plan["target"]["service"])
        for key in (
            "runtime_generation",
            "mount_backend",
            "mount_path",
            "v2_data_dir",
            "v2_runtime_dir",
        ):
            if prepared.get(key) != plan["target"]["service"].get(key):
                raise InfiniDyskV2MigrationError(
                    "Prepared runtime configuration differs from the accepted target."
                )
        if selected_release(prepared) != selected_release(plan["target"]["service"]):
            raise InfiniDyskV2MigrationError(
                "Prepared runtime changed the accepted release selection."
            )
        expected_tz = plan["source"].get("timezone")
        if expected_tz and (prepared.get("env") or {}).get("TZ") != expected_tz:
            raise InfiniDyskV2MigrationError(
                "Prepared runtime changed the source timezone."
            )
        if any(
            (prepared.get("env") or {}).get(key)
            for key in ("DATABASE_PROVIDER", "DATABASE_CONNECTION_STRING")
        ):
            raise InfiniDyskV2MigrationError(
                "Legacy provider variables cannot remain on the activated v2 runtime."
            )
        # Private journals use canonical sorted keys. Preserve the user's
        # visible field order when publishing that saved service definition.
        current = config.get("infinidysk") or {}
        config["infinidysk"] = {
            **{key: prepared[key] for key in current if key in prepared},
            **{key: value for key, value in prepared.items() if key not in current},
        }
        if plan["target"]["mount_backend"] == "fuse":
            for mount in plan["inventory"]["mounts"]:
                config["rclone"]["instances"][mount["instance"]]["enabled"] = False
        self.config_manager.save_config(plan["source"]["process_name"])
        job["activation_fingerprint"] = _digest(self._owned_for_job(config, job))
        self._write(self._job_path(job["job_id"]), job)

    def _record_arr_clients(self, job, proof):
        self._assert_job_owner(job)
        self._check_cancel(job)
        if (
            not isinstance(proof, dict)
            or proof.get("schema") != 1
            or proof.get("plan_fingerprint") != job["plan_fingerprint"]
            or not isinstance(proof.get("records"), list)
        ):
            raise InfiniDyskV2MigrationError(
                "The pre-migration Arr connection proof did not match this operation."
            )
        job["arr_client_bindings"] = copy.deepcopy(proof)
        self._write(self._job_path(job["job_id"]), job)

    def _workspace(self, job):
        root = self.state_root / "backups" / job["job_id"]
        target = Path(job["plan"]["target"]["data_dir"])
        workspace = {
            "root": str(root),
            "plan_fingerprint": job["plan_fingerprint"],
            "source_snapshot": str(root),
            "candidate_data": str(
                target.parent / f".{target.name}.dumb-v2-{job['job_id']}"
            ),
            "config_backup": str(root / "dumb-config.json"),
            "receipt_path": str(root / "native-receipt.json"),
        }
        workspace["get_snapshot"] = lambda: copy.deepcopy(job.get("snapshot"))
        workspace["run_stage"] = lambda operation, callback: self._run_stage(
            job, operation, callback
        )
        workspace["capture_source"] = lambda postgres_snapshot=None: self._capture(
            job, workspace, postgres_snapshot
        )
        workspace["check_source_queue"] = lambda: self._check_source_queue(job)
        workspace["record_arr_clients"] = lambda proof: self._record_arr_clients(
            job, proof
        )
        workspace["prepare_import_database"] = lambda: self._prepare_import_database(
            job
        )
        workspace["verify_queue_input"] = lambda: self._verify_queue_input(job)
        workspace["accept_import"] = lambda receipt: self._accept(job, receipt)
        workspace["record_import_report"] = (
            lambda raw, diagnostics=None: self._record_import_report(
                job, raw, diagnostics
            )
        )
        workspace["record_provider_diagnostics"] = (
            lambda diagnostics, *, final=False: self._record_provider_diagnostics(
                job, diagnostics, final=final
            )
        )
        workspace["external_blob_source"] = lambda: self._verified_external_blobs(job)
        workspace["cleanup_blob_staging"] = lambda: self._cleanup_external_blobs(job)
        if job["plan"]["options"].get("offload_legacy_blobs"):
            from utils.infinidysk_v2_blob_staging import ExternalBlobStaging

            workspace["source_blob_census"] = lambda: ExternalBlobStaging(
                self
            ).verified_census(job)
        workspace["restore_source"] = (
            lambda assert_unmounted: self._restore_reused_source(job, assert_unmounted)
        )
        workspace["activate_config"] = (
            lambda prepared_service=None: self._activate_config(job, prepared_service)
        )
        workspace["restore_config"] = lambda: self._restore_config(job)
        workspace["resume_consumers"] = (
            lambda receipt: self._consumer_recovery().resume(job)
        )
        workspace[
            "expose_activation"
        ] = lambda service, receipt: self._consumer_recovery().expose(
            job, service, receipt
        )
        workspace["commit_activation"] = (
            lambda receipt: self._consumer_recovery().commit(job, receipt)
        )
        workspace["check_cancel"] = lambda: self._check_cancel(job)
        return workspace

    def _verified_external_blobs(self, job):
        if not job["plan"]["options"].get("offload_legacy_blobs"):
            return None
        from utils.infinidysk_v2_blob_staging import ExternalBlobStaging

        return ExternalBlobStaging(self).verify(job)

    def _cleanup_external_blobs(self, job):
        if not ((job.get("snapshot") or {}).get("external_blob_staging")):
            return
        from utils.infinidysk_v2_blob_staging import ExternalBlobStaging

        try:
            ExternalBlobStaging(self).cleanup(job)
        except (ValueError, OSError, sqlite3.Error):
            job["staging_cleanup_required"] = True
            self._write(self._job_path(job["job_id"]), job)
        else:
            job.pop("staging_cleanup_required", None)
            self._write(self._job_path(job["job_id"]), job)

    def _defer_external_cleanup(self, job):
        record = (job.get("snapshot") or {}).get("external_blob_staging")
        if not record or record.get("state") == "cleaned":
            return
        from utils.infinidysk_v2_prepared import defer_cleanup

        try:
            defer_cleanup(self, job)
        except Exception:
            # Optional cleanup scheduling must never revoke a durable accepted
            # activation/restoration, even when its worker cannot be started.
            return

    def _restore_reused_source(self, job, assert_unmounted):
        from utils.infinidysk_v2_space_control import SpaceReuse

        SpaceReuse(self).restore(job, assert_unmounted)

    def _record_import_report(self, job, raw, diagnostics=None):
        from utils.private_files import atomic_write_private_text

        if raw is not None:
            if not isinstance(raw, str) or len(raw.encode()) > 8_000_000:
                raise InfiniDyskV2MigrationError(
                    "Native report exceeds its supported size."
                )
            path = (
                self._directory(Path(self._workspace(job)["root"]))
                / "native-import-report.txt"
            )
            atomic_write_private_text(path, raw)
            job["native_report_path"] = str(path)
        if diagnostics is not None:
            job["import_report"] = copy.deepcopy(diagnostics)
        self._write(self._job_path(job["job_id"]), job)

    def _record_provider_diagnostics(self, job, diagnostics, *, final=False):
        safe = sanitize_provider_diagnostics(diagnostics)
        if safe is None:
            return
        with self._lock:
            # This callback also runs during cancellation and failed cleanup.
            # Preserve lifecycle state rather than publishing running progress.
            safe.update(final=final is True, recorded_at=int(time.time()))
            job["provider_diagnostics"] = safe
            self._write(self._job_path(job["job_id"]), job)

    def get_report(self, job_id):
        job = self._read(self._job_path(job_id))
        if not job:
            raise InfiniDyskV2MigrationError("No migration report exists for this job.")
        path = Path(self._workspace(job)["root"]) / "native-import-report.txt"
        if job.get("native_report_path") != str(path):
            raise InfiniDyskV2MigrationError(
                "The native report is unavailable for this job."
            )
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            value = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(value.st_mode)
                or value.st_nlink != 1
                or value.st_uid != os.geteuid()
                or value.st_mode & 0o077
                or value.st_size > 8_000_000
            ):
                raise InfiniDyskV2MigrationError("Native report ownership is invalid.")
            raw = handle.read(8_000_001)
        text = raw.decode("utf-8")

        def redact(value):
            nonlocal text
            if isinstance(value, dict):
                for key, item in value.items():
                    if (
                        any(
                            word in key.lower()
                            for word in (
                                "password",
                                "secret",
                                "token",
                                "api_key",
                                "connection_string",
                                "database_url",
                            )
                        )
                        and isinstance(item, str)
                        and len(item) >= 4
                    ):
                        text = text.replace(item, "[REDACTED]")
                    else:
                        redact(item)
            elif isinstance(value, list):
                for item in value:
                    redact(item)

        redact(job["plan"]["config_snapshot"])
        return re.sub(
            r"(?i)(?:https?|postgres(?:ql)?|nntps?)://[^\s<>\"']+",
            "[URL omitted]",
            text,
        )

    def _error(self, error, plan):
        message = str(error)[:2000]

        def scrub(value):
            nonlocal message
            if isinstance(value, dict):
                for key, item in value.items():
                    if (
                        any(
                            word in key.lower()
                            for word in (
                                "password",
                                "secret",
                                "token",
                                "api_key",
                                "connection_string",
                                "database_url",
                            )
                        )
                        and isinstance(item, str)
                        and len(item) >= 4
                    ):
                        message = message.replace(item, "[REDACTED]")
                    else:
                        scrub(item)
            elif isinstance(value, list):
                for item in value:
                    scrub(item)

        scrub(plan["config_snapshot"])
        return re.sub(
            r"(?i)(postgres(?:ql)?://)[^\s/@:]+:[^\s/@]+@", r"\1[REDACTED]@", message
        )

    def _run(self, job, *, activating=False):
        rehearsal_restored = False
        worker = threading.current_thread()
        update_lock = getattr(self.updater, "updating", None)
        acquired = update_lock is not None and update_lock.acquire(blocking=False)
        try:
            workspace = self._workspace(job)
            if not acquired:
                raise InfiniDyskV2MigrationError(
                    "A service update already owns lifecycle admission."
                )
            if activating:
                from utils.infinidysk_v2_prepared import PreparedMigration

                self._progress(
                    job,
                    "activating",
                    "Checking the prepared database before activation.",
                    stage_steps_completed=["review"],
                )
                receipt = PreparedMigration(self).verify(job, workspace)
                operation = lambda plan, space, progress: self.executor.activate(
                    plan, space, progress, receipt
                )
            else:
                self._progress(
                    job,
                    "revalidating",
                    "Rechecking the reviewed migration plan. Services keep running until these checks finish.",
                )
                scan_reporter = MetadataScanProgress(
                    lambda stage, message, **details: self._progress(
                        job, "revalidating", message, **details
                    ),
                    check_cancel=lambda: self._check_cancel(job),
                    prior_capacity=job["plan"].get("capacity"),
                )
                self._revalidate_reviewed_plan(job["plan"], progress=scan_reporter)
                self._check_cancel(job)
                self._progress(
                    job,
                    "running",
                    "Starting the contained native migration.",
                    stage_steps_completed=["check_plan"],
                )
                operation = {
                    "rehearsal": self.executor.rehearse,
                    "cutover": self.executor.cutover,
                    "prepare": getattr(self.executor, "prepare", None),
                }[job["mode"]]
                if not callable(operation):
                    raise InfiniDyskV2MigrationError(
                        "The prepared migration executor is unavailable."
                    )
                verify_clients = getattr(
                    self.executor, "verify_arr_clients_before_stop", None
                )
                if callable(verify_clients):
                    self._progress(
                        job,
                        "revalidating",
                        "Checking existing managed Arr download-client connections before pausing applications.",
                    )
                    verify_clients(copy.deepcopy(job["plan"]), workspace)
                    self._check_cancel(job)
            from utils.infinidysk_migration_admission import v2_migration_owner

            def execution_progress(stage, message=None, **detail):
                nonlocal rehearsal_restored
                # The executor reports this boundary only after stopping the
                # importer and restoring all retained owners. Cancellation at
                # this very checkpoint must not stop those services again.
                if (
                    stage == "source_restored"
                    and job["mode"] == "rehearsal"
                    and job.get("accepted_import")
                ):
                    rehearsal_restored = True
                # Keep cancellation latched while recording the actual restore
                # and cleanup milestones. Only rehearsal_cleaned can complete
                # cleanup_test. The receipt check below still stops promotion.
                self._progress(
                    job,
                    stage,
                    message,
                    finishing_rehearsal=rehearsal_restored
                    and stage
                    in {"source_restored", "discarding_rehearsal", "rehearsal_cleaned"},
                    **detail,
                )

            job["execution_started"] = True
            self._write(self._job_path(job["job_id"]), job)
            with v2_migration_owner("major"):
                receipt = operation(
                    copy.deepcopy(job["plan"]), workspace, execution_progress
                )
            if job["mode"] != "rehearsal":
                self._check_cancel(job)
            self._validate_receipt(job, receipt)
            if not job.get("accepted_import"):
                raise InfiniDyskV2MigrationError(
                    "The executor did not pass native import acceptance."
                )
            if job["mode"] == "rehearsal":
                if receipt.get("source_restored") is True:
                    rehearsal_restored = True
                self._check_cancel(job)
            if job["mode"] == "prepare" and not activating:
                from utils.infinidysk_v2_prepared import PreparedMigration

                PreparedMigration(self).record(job, workspace, receipt)
                checkpoint(job, "prepared", completed=["validate_import"])
                state = "prepared"
            elif job["mode"] == "rehearsal":
                if receipt.get("source_restored") is not True:
                    raise InfiniDyskV2MigrationError(
                        "Rehearsal did not restore the original v1 service."
                    )
                current = self._plan(
                    job["plan"]["options"], progress=scan_reporter, after_rehearsal=True
                )
                if current["mode"] == "migrate" and importer_version(current) is None:
                    raise InfiniDyskV2MigrationError(
                        "The original service was restored, but its source schema could not be verified after rehearsal. Let writes settle and preview again."
                    )
                if current["plan_fingerprint"] != job["plan_fingerprint"]:
                    from utils.infinidysk_v2_space_control import restored_plan_matches

                    if (
                        not job["plan"]["options"].get("reclaim_source_space")
                        or not restored_plan_matches(job["plan"], current)
                        or (job.get("snapshot", {}).get("space_recovery") or {}).get(
                            "state"
                        )
                        != "restored"
                    ):
                        raise InfiniDyskV2MigrationError(
                            "The source plan changed during rehearsal."
                        )
                    current["restored_plan_fingerprint"] = current["plan_fingerprint"]
                    current["plan_fingerprint"] = job["plan_fingerprint"]
                saved = self._read(Path(job["preview_record"]))
                if saved:
                    saved["plan"] = current
                    # A long, verified rehearsal must leave time to review cutover.
                    saved["expires_at"] = int(time.time()) + PREVIEW_TTL
                    job["preview_expires_at"] = saved["expires_at"]
                    self._write(Path(job["preview_record"]), saved)
                state = "rehearsed"
            else:
                if receipt.get("generation_2_started") is not True or not job.get(
                    "activation_fingerprint"
                ):
                    raise InfiniDyskV2MigrationError(
                        "Generation 2 activation was not verified."
                    )
                state = "completed"
            self._write(Path(workspace["receipt_path"]), receipt)
            with self._lock:
                self._check_cancel(job)
                job.update(
                    status=state,
                    stage="awaiting_activation" if state == "prepared" else state,
                    message=(
                        "The converted v2 database is ready. Apps remain stopped. Activate it or restore v1."
                        if state == "prepared"
                        else (
                            "Contained rehearsal verified; v1 is retained."
                            if state == "rehearsed"
                            else "Generation 2 cutover verified; retained v1 rollback is available."
                        )
                    ),
                    result={
                        "validated": True,
                        "execution_verified": True,
                        "plan_fingerprint": job["plan_fingerprint"],
                        "import_strategy": "preserve",
                        "restart_required": state == "completed"
                        and getattr(self.process_handler, "startup_phase", None)
                        == "recovery_required",
                        **(
                            {"download_credentials_verified": True}
                            if receipt.get("download_credentials_verified") is True
                            else {}
                        ),
                    },
                )
                self._write(self._job_path(job["job_id"]), job)
                self._active_id = None
                self._cancel_requested.discard(job["job_id"])
                # Publish completion and release admission in the same lane.
                update_lock.release()
                acquired = False
            if state != "prepared":
                self._defer_external_cleanup(job)
        except Exception as error:
            restored = False
            recovery_error = None
            cancelled = isinstance(error, InfiniDyskV2Cancelled)
            cleanup_pending = self._retain_owned_process_cleanup(job, error)
            if cancelled:
                job["cancel_requested"] = True
            if cleanup_pending:
                recovery_error = (
                    "Owned helper termination is unconfirmed; private recovery "
                    "files and migration admission remain retained."
                )
            elif self._possibly_exposed(job):
                self._consumer_recovery().hold(job, error)
                return
            elif rehearsal_restored:
                # The verified executor already restored v1. A stale or
                # unreadable final plan must not stop the service a second time.
                restored = True
            elif acquired and job.get("execution_started"):
                try:
                    self._recovery_progress(
                        job,
                        "rolling_back",
                        "Stopping native writers and restoring retained v1 state.",
                    )
                    recovery_job = copy.deepcopy(job)
                    recovery_job["restore_config"] = lambda: self._restore_config(job)
                    recovery_job["restore_source"] = (
                        lambda assert_unmounted: self._restore_reused_source(
                            job, assert_unmounted
                        )
                    )
                    from utils.infinidysk_migration_admission import v2_migration_owner

                    with v2_migration_owner("major"):
                        recovery = self.executor.rollback(
                            recovery_job,
                            lambda stage, message=None, **detail: self._recovery_progress(
                                job, stage, message, **detail
                            ),
                        )
                    restored = (
                        isinstance(recovery, dict)
                        and recovery.get("source_restored") is True
                        and recovery.get("generation_2_stopped") is True
                    )
                    if restored:
                        checkpoint(job, "restored", completed=["restore_v1"])
                except Exception as recovery_failure:
                    cleanup_pending = (
                        self._retain_owned_process_cleanup(job, recovery_failure)
                        or cleanup_pending
                    )
                    recovery_error = (
                        "Owned helper termination remains unconfirmed."
                        if cleanup_pending
                        else self._error(recovery_failure, job["plan"])
                    )
                    restored = False
            pre_execution = not job.get("execution_started") and not cleanup_pending
            job.update(
                status=(
                    "cancelled"
                    if cancelled and pre_execution
                    else (
                        "recovery_required"
                        if cleanup_pending
                        else (
                            ("cancelled" if cancelled else "failed_restored")
                            if restored
                            else (
                                "recovery_required"
                                if job.get("execution_started")
                                else "failed"
                            )
                        )
                    )
                ),
                stage=(
                    "cancelled"
                    if cancelled and (restored or pre_execution)
                    else "failed"
                ),
                message=(
                    "Migration cancelled. "
                    if cancelled
                    else "Migration did not pass acceptance. "
                )
                + (
                    "Checks stopped before applications were paused; this operation did not change source data."
                    if pre_execution
                    else (
                        "Owned helper termination is unconfirmed; recovery remains held."
                        if cleanup_pending
                        else (
                            "Original v1 service was restored."
                            if restored
                            else "Inspect retained recovery state before continuing."
                        )
                    )
                ),
                error=(
                    None
                    if cancelled and pre_execution
                    else (
                        "The owned migration helper could not be confirmed stopped."
                        if cleanup_pending
                        else self._error(error, job["plan"])
                    )
                    + (
                        f" Recovery remains pending: {recovery_error}"
                        if recovery_error
                        else ""
                    )
                ),
                result={
                    "validated": False,
                    "execution_verified": False,
                    "source_restored": restored,
                    "restart_required": restored
                    and getattr(self.process_handler, "startup_phase", None)
                    == "recovery_required",
                    **({"source_untouched": True} if pre_execution else {}),
                },
            )
        finally:
            with self._lock:
                try:
                    # A completed worker must not overwrite a later rollback or
                    # clear a newer worker's ownership after releasing its lane.
                    if self._active_id == job["job_id"] and self._thread is worker:
                        job["updated_at"] = int(time.time())
                        self._write(self._job_path(job["job_id"]), job)
                        self._active_id = None
                        self._cancel_requested.discard(job["job_id"])
                        if job.get("status") in {"failed_restored", "cancelled"}:
                            self._defer_external_cleanup(job)
                finally:
                    if acquired:
                        update_lock.release()

    def rollback(self, request):
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK, self._lock:
            job = self._read(self._job_path(request.get("job_id")))
            from utils.infinidysk_v2_runtime_policy import (
                LEGACY_RELEASE_RECOVERY,
                legacy_completed_release_job,
            )

            if legacy_completed_release_job(job):
                raise InfiniDyskV2MigrationError(LEGACY_RELEASE_RECOVERY)
            if job and not self._owned_process_cleanup_complete(job):
                raise InfiniDyskV2MigrationError(
                    "Owned helper termination is unconfirmed; retain recovery state before rollback."
                )
            if not job or not self._public_job(job)["can_rollback"]:
                raise InfiniDyskV2MigrationError(
                    "This job has no retained major-migration rollback."
                )
            if request.get("confirmation") != f"ROLLBACK INFINIDYSK V2 {job['job_id']}":
                raise InfiniDyskV2MigrationError(
                    "Confirm the exact retained major-migration rollback."
                )
            if (
                self._possibly_exposed(job)
                and request.get("acknowledge_discard_v2_writes") is not True
            ):
                raise InfiniDyskV2MigrationError(
                    "Explicitly acknowledge that retained v1 rollback discards later generation 2 writes."
                )
            if (
                self.has_blocking_job()
                and self._effective_status(job) not in RECOVERY | PREPARED
            ):
                raise InfiniDyskV2MigrationError(
                    "Another migration must finish before rollback."
                )
            lock = getattr(self.updater, "updating", None)
            if lock is None or not lock.acquire(blocking=False):
                raise InfiniDyskV2MigrationError("A service update is active.")
            self._active_id = job["job_id"]
            self._rollback_active = True
            job.update(
                status="rolling_back", stage="rolling_back", worker_id=self._worker_id
            )
            self._write(self._job_path(job["job_id"]), job)
        if job.get("mode") == "prepare" or job["plan"].get("options", {}).get(
            "offload_legacy_blobs"
        ):
            from utils.infinidysk_v2_recovery_worker import start_rollback_worker

            try:
                return start_rollback_worker(self, job, lock, self._finish_rollback)
            except RuntimeError:
                raise InfiniDyskV2MigrationError(
                    "The recovery worker could not start. Refresh recovery status before retrying."
                ) from None
        return self._finish_rollback(job, lock)

    def _finish_rollback(self, job, lock):
        try:
            private = copy.deepcopy(job)
            private["restore_config"] = lambda: self._restore_config(job)
            private["restore_source"] = (
                lambda assert_unmounted: self._restore_reused_source(
                    job, assert_unmounted
                )
            )
            from utils.infinidysk_migration_admission import v2_migration_owner

            with v2_migration_owner("major"):
                receipt = self.executor.rollback(
                    private,
                    lambda stage, message=None, **detail: self._recovery_progress(
                        job, stage, message, **detail
                    ),
                )
            if (
                not isinstance(receipt, dict)
                or receipt.get("generation_2_stopped") is not True
                or receipt.get("source_restored") is not True
            ):
                raise InfiniDyskV2MigrationError(
                    "The executor did not verify rollback ownership and v1 restoration."
                )
            job.pop("owned_process_cleanup", None)
            checkpoint(job, "restored", completed=["restore_v1"])
            job.update(
                status="rolled_back",
                stage="rolled_back",
                message="Retained v1 runtime/configuration restored. Later v2 writes were not copied back.",
                result={
                    "validated": True,
                    "reverse_copy_performed": False,
                    "restart_required": getattr(
                        self.process_handler, "startup_phase", None
                    )
                    == "recovery_required",
                },
            )
        except Exception as error:
            self._retain_owned_process_cleanup(job, error)
            job.update(
                status="recovery_required",
                stage="recovery_required",
                error=self._error(error, job["plan"]),
            )
            raise
        finally:
            try:
                with self._lock:
                    self._write(self._job_path(job["job_id"]), job)
                    self._active_id = None
                    self._rollback_active = False
                    if job.get("status") == "rolled_back":
                        self._defer_external_cleanup(job)
            finally:
                lock.release()
        return {"job": self._public_job(job)}


INFINIDYSK_V2_MIGRATION_MANAGER = InfiniDyskV2MigrationManager()
