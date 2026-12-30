"""Durable review and activation of one accepted native conversion.

A prepared candidate is intentionally stopped. Its job continues to own lifecycle
admission across controller restarts until explicit activation or v1 restoration.
"""

import copy
from pathlib import Path
import threading
import time

from utils.infinidysk_migration_admission import INFINIDYSK_MIGRATION_ADMISSION_LOCK
from utils.infinidysk_v2_importer import importer_version, verified_importer
from utils.infinidysk_v2_support import LEGACY_IMPORTER, V2_RELEASE
from utils.infinidysk_v2_runtime import (
    installed_active_v2_version,
    installed_v2_version,
    runtime_dir,
)


def verified_activation_runtime(plan, service):
    """Fresh installs use their verified release; only v1 imports use the fixed pin."""
    if plan.get("mode") == "fresh":
        return installed_active_v2_version(service)
    pin = importer_version(plan)
    if pin == V2_RELEASE:
        return verified_importer(service)
    if pin == LEGACY_IMPORTER:
        return installed_v2_version(service)
    return None


class PreparedMigration:
    def __init__(self, manager):
        self.manager = manager

    @staticmethod
    def _refuse(message):
        from utils.infinidysk_v2_migration import InfiniDyskV2MigrationError

        raise InfiniDyskV2MigrationError(message)

    def _binding(self, job, workspace):
        from utils.infinidysk_v2_migration import _digest, _identity

        manager = self.manager
        plan = job["plan"]
        manager._assert_job_owner(job)
        manager._assert_stopped(plan)
        mode = plan.get("mode")
        if mode not in {"fresh", "migrate"}:
            self._refuse(
                "The prepared operation mode is unsupported. Preserve recovery files and restore the previous installation."
            )
        restoration = (
            "restore the previous installation" if mode == "fresh" else "restore v1"
        )
        if _digest(manager._owned_for_job(manager._config(), job)) != _digest(
            manager._owned_for_job(plan["config_snapshot"], job)
        ):
            self._refuse(
                f"Migration configuration changed while the prepared database was paused. {restoration.capitalize()} before preparing again."
            )
        candidate = Path(workspace["candidate_data"])
        if _identity(candidate) != job["snapshot"]["candidate_identity"]:
            self._refuse(
                f"The prepared database directory was replaced. Keep the recovery archive and {restoration}."
            )
        service = plan["target"]["service"]
        # Both the plan's converter pin and the exact installed bytes must
        # survive review and activation. Fresh setup uses its selected release.
        if not verified_activation_runtime(plan, service):
            self._refuse(
                "The pinned native runtime changed. Keep the recovery archive and restore v1."
                if mode == "migrate"
                else "The prepared native runtime could not be verified. Keep the recovery archive and restore the previous installation."
            )
        self.manager.executor._assert_unmounted(plan["target"]["mount_path"])
        return {
            "job_id": job["job_id"],
            "plan_fingerprint": job["plan_fingerprint"],
            "snapshot_fingerprint": job["snapshot"]["snapshot_fingerprint"],
            "accepted_import": _digest(job["accepted_import"]),
            "owned_config": _digest(manager._owned_for_job(manager._config(), job)),
            "candidate_identity": _identity(candidate),
            "candidate_fingerprint": manager._fingerprint(
                job, candidate, scratch_root=workspace["root"]
            ),
            "runtime_fingerprint": manager._fingerprint(
                job, runtime_dir(service), scratch_root=workspace["root"]
            ),
            "target_identity": _identity(plan["target"]["data_dir"]),
            "target_parent_identity": _identity(candidate.parent),
            "mount_identity": _identity(plan["target"]["mount_path"]),
            "omission_proof": copy.deepcopy(job.get("omission_proof_ref")),
            "queue_input": _digest(job.get("queue_input")),
        }

    def record(self, job, workspace, receipt):
        if receipt.get("candidate_prepared") is not True:
            self._refuse(
                "Native preparation did not confirm its stopped converted database."
            )
        self.manager._validate_receipt(job, receipt)
        job["prepared_binding"] = self._binding(job, workspace)
        self.manager._write(Path(workspace["receipt_path"]), receipt)

    def verify(self, job, workspace):
        manager = self.manager
        restoration = (
            "restore the previous installation"
            if job["plan"].get("mode") == "fresh"
            else "restore v1"
        )
        receipt = manager._read(Path(workspace["receipt_path"]))
        if (
            not isinstance(receipt, dict)
            or receipt.get("candidate_prepared") is not True
        ):
            self._refuse(
                f"The prepared conversion receipt is unavailable. {restoration.capitalize()} before preparing again."
            )
        manager._validate_receipt(job, receipt)
        if job.get("prepared_binding") != self._binding(job, workspace):
            self._refuse(
                f"The prepared database, runtime or migration proof changed. Keep recovery files and {restoration}."
            )
        # Reuse the accepted conversion. Revalidate retained originals/archive,
        # never rerun capture, staging or native conversion.
        manager._accept(job, copy.deepcopy(receipt), persist_proof=False)
        return receipt

    def start(self, request):
        manager = self.manager
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK, manager._lock:
            job = manager._read(manager._job_path(request.get("job_id")))
            if (
                not job
                or job.get("status") != "prepared"
                or job.get("mode") != "prepare"
                or job.get("activation_exposed")
            ):
                self._refuse("There is no stopped prepared database to activate.")
            if request.get("confirmation") != f"ACTIVATE INFINIDYSK V2 {job['job_id']}":
                self._refuse("Confirm activation of this exact prepared database.")
            report = job.get("import_report") or {}
            if report.get("review_required") and (
                (request.get("acknowledgements") or {}).get("skipped_media") is not True
                or request.get("skip_review_digest") != report.get("review_digest")
            ):
                self._refuse(
                    "Review and acknowledge the skipped items from this prepared conversion before activation."
                )
            from utils.infinidysk_v2_migration import ACTIVE, RECOVERY, PREPARED

            if any(
                item.get("job_id") != job["job_id"]
                and manager._effective_status(item) in ACTIVE | RECOVERY | PREPARED
                for item in manager._jobs()
            ) or (manager._cleanup is not None and manager._cleanup.has_blocking_job()):
                self._refuse("Another migration owns recovery admission.")
            job.update(
                status="queued",
                stage="activating",
                worker_id=manager._worker_id,
                updated_at=int(time.time()),
            )
            manager._active_id = job["job_id"]
            manager._thread = threading.Thread(
                target=manager._run,
                args=(job,),
                kwargs={"activating": True},
                name=f"infinidysk-activate-{job['job_id'][:8]}",
                daemon=True,
            )
            manager._write(manager._job_path(job["job_id"]), job)
            try:
                manager._thread.start()
            except Exception:
                job.update(status="prepared", stage="awaiting_activation")
                manager._active_id = None
                manager._write(manager._job_path(job["job_id"]), job)
                raise
            return {"job": manager._public_job(job)}


def defer_cleanup(manager, job):
    """Optional deletion never delays application resumption or changes its result."""
    from utils.infinidysk_v2_blob_staging import ExternalBlobStaging

    terminal = {"completed", "rehearsed", "failed_restored", "cancelled", "rolled_back"}
    job_id = job["job_id"]

    class CleanupManager:
        _rollback_active = False

        def __getattr__(self, name):
            return getattr(manager, name)

        def _assert_job_owner(self, unused):
            with manager._lock:
                current = manager._read(manager._job_path(job_id))
                if not current or current.get("status") not in terminal:
                    raise ValueError(
                        "Optional staging cleanup no longer owns this finished job."
                    )

        def _progress(self, *args, **kwargs):
            self._assert_job_owner(None)

        def _recovery_progress(self, *args, **kwargs):
            self._assert_job_owner(None)

        def _write(self, path, payload):
            if Path(path) == manager._job_path(job_id):
                # The cleanup worker only owns its staging record, never the job
                # state, activation result or later recovery journal.
                with manager._lock:
                    self._assert_job_owner(None)
                    current = manager._read(Path(path))
                    current["snapshot"]["external_blob_staging"] = copy.deepcopy(
                        payload["snapshot"]["external_blob_staging"]
                    )
                    if (
                        payload["snapshot"]["external_blob_staging"].get("state")
                        == "cleaned"
                    ):
                        current.pop("staging_cleanup_required", None)
                    manager._write(Path(path), current)
            else:
                manager._write(path, payload)

    with manager._lock:
        current = manager._read(manager._job_path(job_id))
        if not current or current.get("status") not in terminal:
            return
        current["staging_cleanup_required"] = True
        manager._write(manager._job_path(job_id), current)

    def run():
        controller = CleanupManager()
        try:
            controller._assert_job_owner(None)
            private = manager._read(manager._job_path(job_id))
            ExternalBlobStaging(controller).cleanup(private)
        except Exception:
            # All remaining inputs and recovery archives stay retained. A later
            # reviewed cleanup can retry; service success is already durable.
            pass

    threading.Thread(
        target=run, name=f"infinidysk-cleanup-{job_id[:8]}", daemon=True
    ).start()
