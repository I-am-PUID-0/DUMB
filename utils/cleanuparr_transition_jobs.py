"""Durable, opt-in background preparation; never resume or cut over at startup."""

from __future__ import annotations

from contextlib import nullcontext
import copy
import os
import threading
import time
import uuid

from utils.cleanuparr_transition_io import (
    read_receipt as read_ownership,
    write_receipt as write_ownership,
)
from utils.cleanuparr_transition_errors import failure_diagnostics, safe_failure_frames
from utils.service_lifecycle import ServiceLifecycleBusy, service_start_admission

_LOCK = threading.RLock()
_JOBS = {}
_WORKERS = {}
_OWNER = uuid.uuid4().hex
MAX_ACTIVE = 4
_PENDING = frozenset({"queued", "preparing"})
_PUBLIC_FIELDS = (
    "phase",
    "background_job",
    "retry_of",
    "error",
    "retryable",
    "can_retry",
    "fresh_preview_required",
    "retry_payload",
    "reason_code",
    "failed_phase",
)
_FAILED = (
    "Preparation could not be completed. NeutArr was retained; review the target "
    "and retained transition status before retrying."
)
_INTERRUPTED = (
    "Preparation was interrupted before completion. NeutArr was retained; "
    "review the target and explicitly retry preparation."
)


def _transition():
    # transition_status uses status_snapshot; do not create an import cycle.
    from utils import cleanuparr_transition

    return cleanuparr_transition


def _public(record):
    result = _transition()._public(record)
    for key in _PUBLIC_FIELDS:
        if key in record:
            result[key] = copy.deepcopy(record[key])
    return result


def _key(directory, source, target):
    root = os.path.abspath(directory or _transition()._DIRECTORY)
    return root, source, target or source


def _admit(key):
    """Bound work and source/target ownership before allocating an attempt."""
    active = [candidate for candidate, job in _JOBS.items() if job["worker"].is_alive()]
    for candidate in active:
        if candidate[0] == key[0] and (
            candidate[1] == key[1] or candidate[2] == key[2]
        ):
            raise _transition().TransitionConflict(
                "Preparation already owns this source or target; wait for its "
                "retained status before preparing another replacement."
            )
    if len(active) >= MAX_ACTIVE:
        raise _transition().TransitionConflict(
            "Preparation capacity is full; wait for an active preparation to "
            "finish before starting another."
        )


def status_snapshot(record, *, directory=None):
    """Return an interruption-aware copy, without changing retained evidence."""
    snapshot = copy.deepcopy(record)
    if snapshot.get("background_job") is True and snapshot.get("status") in _PENDING:
        with _LOCK:
            worker = _WORKERS.get(snapshot.get("prepared_id"))
            active = worker is not None and worker.is_alive()
        if not active:
            if directory is not None:
                # The writer can publish its terminal receipt after our first
                # read and unregister before this check. Reload outside _LOCK:
                # enqueue holds jobs -> I/O, never the reverse lock order.
                fresh = read_ownership(
                    _transition()._path(snapshot["prepared_id"], directory=directory)
                )
                if any(
                    fresh.get(key) != snapshot.get(key)
                    for key in ("prepared_id", "source_instance", "target_instance")
                ):
                    raise _transition().TransitionConflict(
                        "The retained preparation identity changed while inspecting status."
                    )
                if fresh.get("status") not in _PENDING:
                    return status_snapshot(fresh)
                snapshot = fresh
            snapshot.update(
                status="interrupted",
                phase="interrupted",
                error=_INTERRUPTED,
                retryable=True,
                can_retry=False,
            )
    if snapshot.get("background_job") is True and snapshot.get("status") in {
        "prepare_failed",
        "interrupted",
    }:
        snapshot.update(retryable=True, can_retry=False)
    return snapshot


def _latest_retry(key, directory):
    transition = _transition()
    root = transition._path("0" * 32, directory=directory).parent
    latest = None
    for path in list(root.glob("*.json"))[:1000]:
        if len(path.stem) != 32:
            continue
        record = read_ownership(transition._path(path.stem, directory=directory))
        if (record.get("source_instance"), record.get("target_instance")) != key[1:]:
            continue
        snapshot = status_snapshot(record)
        if snapshot.get("status") not in {"prepare_failed", "interrupted"}:
            continue
        if latest is None or snapshot.get("updated_at", 0) > latest.get(
            "updated_at", 0
        ):
            latest = snapshot
    return latest.get("prepared_id") if latest else None


def _mark_failed(path, error=None):
    record = read_ownership(path)
    if record.get("status") not in _PENDING | {"prepare_failed"}:
        return
    diagnostics = failure_diagnostics(error, record.get("phase"))
    record.update(
        status="prepare_failed",
        phase="prepare_failed",
        updated_at=time.time(),
        background_job=True,
        retryable=True,
        can_retry=False,
        **diagnostics,
    )
    write_ownership(path, record)


def _run(key, identifier, path, manager, handler, updater, options, guard_factory):
    try:
        with service_start_admission(
            handler, options.get("target_instance") or "Cleanuparr transition"
        ):
            with guard_factory() if guard_factory else nullcontext():
                record = read_ownership(path)
                record.update(phase="preparing", updated_at=time.time())
                write_ownership(path, record)
                _transition().prepare_transition(
                    manager,
                    handler,
                    options["source_instance"],
                    options["target_instance"],
                    options["source_fingerprint"],
                    prepared_id=identifier,
                    directory=options["directory"],
                    client_factory=options["client_factory"],
                    updater=updater,
                    target_fingerprint=options["target_fingerprint"],
                    target_mode=options["target_mode"],
                    **options.get("recovery_options", {}),
                )
        # Successful preparation must have committed its complete native receipt.
        if read_ownership(path).get("status") in _PENDING:
            _mark_failed(path)
    except ServiceLifecycleBusy:
        # A reset owns service files now. Leave the queued receipt intact so it
        # becomes a visible interrupted attempt; never write a failure receipt
        # into a directory that reset may be removing.
        return
    except Exception as error:
        # Exception text may contain native credentials or installer output.
        try:
            _mark_failed(path, error)
        except (OSError, ValueError):
            # A remaining pending receipt becomes visibly interrupted, never resumed.
            pass
        logger = getattr(handler, "logger", None)
        if logger is not None:
            safe = failure_diagnostics(error, "preparing")
            logger.error(
                "Cleanuparr preparation failed: phase=%s reason=%s code_locations=%s",
                safe["failed_phase"],
                safe["reason_code"],
                safe_failure_frames(error),
            )
    finally:
        with _LOCK:
            _WORKERS.pop(identifier, None)
            if _JOBS.get(key, {}).get("prepared_id") == identifier:
                _JOBS.pop(key, None)


def begin_preparation(
    manager,
    handler,
    updater,
    source_instance,
    target_instance,
    source_fingerprint,
    *,
    target_fingerprint=None,
    target_mode=None,
    directory=None,
    client_factory=None,
    guard_factory=None,
    recover_removed_target=False,
    recovery_fingerprint=None,
    confirm_removed_target_recreation=False,
):
    try:
        with service_start_admission(
            handler, target_instance or "Cleanuparr transition"
        ):
            return _begin_preparation_admitted(
                manager,
                handler,
                updater,
                source_instance,
                target_instance,
                source_fingerprint,
                target_fingerprint=target_fingerprint,
                target_mode=target_mode,
                directory=directory,
                client_factory=client_factory,
                guard_factory=guard_factory,
                recover_removed_target=recover_removed_target,
                recovery_fingerprint=recovery_fingerprint,
                confirm_removed_target_recreation=confirm_removed_target_recreation,
            )
    except ServiceLifecycleBusy as error:
        raise _transition().TransitionConflict(str(error)) from None


def _begin_preparation_admitted(
    manager,
    handler,
    updater,
    source_instance,
    target_instance,
    source_fingerprint,
    *,
    target_fingerprint=None,
    target_mode=None,
    directory=None,
    client_factory=None,
    guard_factory=None,
    recover_removed_target=False,
    recovery_fingerprint=None,
    confirm_removed_target_recreation=False,
):
    """Persist a queued receipt and return immediately; duplicate requests join."""
    transition = _transition()
    if recover_removed_target and (
        confirm_removed_target_recreation is not True or not recovery_fingerprint
    ):
        raise transition.TransitionConflict(
            "Review and explicitly confirm recreation of this removed failed target before preparation."
        )
    recovery_options = (
        {
            "recover_removed_target": True,
            "recovery_fingerprint": recovery_fingerprint,
            "confirm_removed_target_recreation": True,
        }
        if recover_removed_target
        else {}
    )
    with _LOCK:
        key = _key(directory, source_instance, target_instance)
        active = _JOBS.get(key)
        if active and active["worker"].is_alive():
            if (
                active["source_fingerprint"] != source_fingerprint
                or active["target_fingerprint"] != target_fingerprint
                or active["target_mode"] != target_mode
                or active.get("recovery_options", {}) != recovery_options
            ):
                raise transition.TransitionConflict(
                    "Preparation is already running for this source and target; "
                    "wait for its retained status before changing the reviewed choices."
                )
            return _public(read_ownership(active["path"]))

        _admit(key)
        plan = transition.preview_transition(
            manager.config,
            source_instance,
            target_instance,
            target_mode=target_mode,
            directory=directory,
            manager=manager,
            **(
                {"handler": handler, "recover_removed_target": True}
                if recover_removed_target
                else {}
            ),
        )
        if plan["source_fingerprint"] != source_fingerprint:
            raise transition.TransitionConflict(
                "NeutArr changed since preview; review a fresh preview."
            )
        if (
            recover_removed_target
            and plan.get("recovery", {}).get("fingerprint") != recovery_fingerprint
        ):
            raise transition.TransitionConflict(
                "The removed-target recovery proof changed; obtain a fresh explicit preview."
            )
        if target_mode is not None and not target_fingerprint:
            raise transition.TransitionConflict(
                "Preview and accept the target fingerprint before preparation."
            )
        if (
            target_fingerprint is not None
            and plan.get("target_fingerprint") != target_fingerprint
        ):
            _name, _settings, _creation, receipt = transition.target_proposal(
                manager.config,
                source_instance,
                plan["target_instance"],
                directory or transition._DIRECTORY,
                manager=manager,
                target_mode=target_mode,
            )
            if (
                not receipt
                or receipt.get("proposal_identity") != target_fingerprint
                or receipt.get("target_mode") != target_mode
            ):
                raise transition.TransitionConflict(
                    "The target proposal changed since preview; review a fresh preview."
                )
        key = _key(directory, plan["source_instance"], plan["target_instance"])
        _admit(key)
        identifier = uuid.uuid4().hex
        queued_at = time.time()
        record = {
            **plan,
            "prepared_id": identifier,
            "status": "preparing",
            "phase": "queued",
            "background_job": True,
            "updated_at": queued_at,
            "queued_at": queued_at,
            "worker_owner": _OWNER,
        }
        retry_of = _latest_retry(key, directory)
        if retry_of:
            record["retry_of"] = retry_of
        path = transition._path(identifier, directory=directory, create=True)
        write_ownership(path, record)
        options = {
            "source_instance": plan["source_instance"],
            "target_instance": plan["target_instance"],
            "source_fingerprint": source_fingerprint,
            "target_fingerprint": target_fingerprint,
            "target_mode": target_mode,
            "directory": directory,
            "client_factory": client_factory,
            "recovery_options": recovery_options,
        }
        worker = threading.Thread(
            target=_run,
            args=(
                key,
                identifier,
                path,
                manager,
                handler,
                updater,
                options,
                guard_factory,
            ),
            name="cleanuparr-prepare-" + identifier,
            daemon=True,
        )
        _WORKERS[identifier] = worker
        _JOBS[key] = {
            "prepared_id": identifier,
            "source_fingerprint": source_fingerprint,
            "target_fingerprint": target_fingerprint,
            "target_mode": target_mode,
            "worker": worker,
            "path": path,
            "recovery_options": recovery_options,
        }
        try:
            worker.start()
        except Exception:
            _WORKERS.pop(identifier, None)
            _JOBS.pop(key, None)
            _mark_failed(path)
            return _public(read_ownership(path))
        return _public(record)
