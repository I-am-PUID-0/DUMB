"""Explicit new generations for removed, never-activated failed targets."""

from __future__ import annotations

from dataclasses import dataclass
import copy
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time

from utils.cleanuparr_settings import CleanuparrSetupError, _state_path
from utils.cleanuparr_transition_io import (
    _RECEIPT_IO_LOCK,
    read_receipt,
    write_receipt,
)
from utils.cleanuparr_transition_persistence import (
    capture_configuration,
    saved_effective_configuration,
)
from utils.core_services import get_core_services
from utils.integration_ownership import fingerprint
from utils.private_files import read_private_text


def _refuse():
    raise CleanuparrSetupError(
        "The removed target cannot be safely recreated from this retained attempt. "
        "Its history and NeutArr were preserved; review the target and source before retrying."
    )


@dataclass(frozen=True)
class RecoveryProof:
    source: str
    target: str
    receipt_fingerprint: str
    source_fingerprint: str
    controller_fingerprint: str
    jobs: tuple

    def verify_receipt(self, receipt, source, target):
        if (source, target) != (self.source, self.target) or fingerprint(
            receipt
        ) != self.receipt_fingerprint:
            _refuse()


def _workers_absent(directory, source, target, current_attempt=None):
    from utils import cleanuparr_transition_jobs as jobs

    root = os.path.abspath(directory)
    with jobs._LOCK:
        if current_attempt is not None:
            owned = jobs._JOBS.get((root, source, target))
            if (
                not owned
                or owned["prepared_id"] != current_attempt
                or owned["worker"] is not threading.current_thread()
            ):
                _refuse()
        for (location, selected_source, selected_target), job in jobs._JOBS.items():
            if location == root and (
                selected_source == source or selected_target == target
            ):
                if job["prepared_id"] != current_attempt and job["worker"].is_alive():
                    _refuse()


def _kernel_thread(process_path):
    """Use the kernel's explicit flag, never a process name or empty argv.

    Linux documents Kthread=1 as a kernel thread in /proc/PID/status. These
    tasks have no userspace executable and may deny unprivileged exe reads.
    """
    descriptor = os.open(
        process_path + "/status",
        os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        content = os.read(descriptor, 65537)
    finally:
        os.close(descriptor)
    if len(content) > 65536:
        return False
    flags = [
        line.partition(b":")[2].strip()
        for line in content.split(b"\n")
        if line.partition(b":")[0] == b"Kthread"
    ]
    identifiers = [
        line.partition(b":")[2].strip()
        for line in content.split(b"\n")
        if line.partition(b":")[0] == b"Pid"
    ]
    return flags == [b"1"] and identifiers == [os.fsencode(Path(process_path).name)]


def _runtime_process_absent(handler, proposal):
    registry = getattr(handler, "process_names", None)
    if not isinstance(registry, dict):
        _refuse()
    name = proposal["process_name"]
    names = {name}
    prefix = getattr(handler, "_prefixed_name", None)
    if callable(prefix):
        names.add(prefix(name))
    if any(selected in registry for selected in names):
        _refuse()
    expected = os.path.normpath(str(Path(proposal["runtime_dir"]) / "Cleanuparr"))
    try:
        with os.scandir("/proc") as entries:
            processes = [entry for entry in entries if entry.name.isdigit()]
        if len(processes) > 32768:
            _refuse()
        for entry in processes:
            try:
                try:
                    executable = os.readlink(entry.path + "/exe").removesuffix(
                        " (deleted)"
                    )
                except PermissionError:
                    if _kernel_thread(entry.path):
                        continue
                    descriptor = os.open(
                        entry.path + "/cmdline",
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    )
                    try:
                        command = os.read(descriptor, 8192)
                    finally:
                        os.close(descriptor)
                    if not command:
                        _refuse()
                    executable = os.fsdecode(command.split(b"\0", 1)[0])
                    if os.path.basename(
                        executable
                    ) == "Cleanuparr" and not os.path.isabs(executable):
                        _refuse()
            except (FileNotFoundError, ProcessLookupError):
                continue
            if os.path.normpath(executable) == expected:
                _refuse()
    except OSError:
        _refuse()
    port = proposal.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        _refuse()
    with socket.socket() as connection:
        connection.settimeout(0.1)
        if connection.connect_ex(("127.0.0.1", port)) == 0:
            _refuse()


def _paths_absent(proposal, target):
    from utils.cleanuparr_runtime import cleanuparr_paths

    cleanuparr_paths(proposal)
    paths = {
        proposal.get(key)
        for key in ("runtime_dir", "config_dir", "config_file", "log_file")
    }
    paths.update(
        (proposal.get("env") or {}).get(key)
        for key in (
            "HOME",
            "TMPDIR",
            "CLEANUPARR_CONFIG_PATH",
            "CLEANUPARR_LOGS_PATH",
            "DOTNET_BUNDLE_EXTRACT_BASE_DIR",
        )
    )
    for path in paths:
        if path is None:
            continue
        if (
            not isinstance(path, str)
            or not os.path.isabs(path)
            or ".." in Path(path).parts
            or os.path.lexists(path)
        ):
            _refuse()
    if os.path.lexists(_state_path(target)):
        _refuse()


def inspect_recreation(
    manager, handler, source, target, directory, *, current_attempt=None
):
    from utils import cleanuparr_transition as transition
    from utils.cleanuparr_transition_target import _receipt_path

    path = _receipt_path(target, directory)
    receipt = read_receipt(path)
    if (
        receipt.get("source_instance") != source
        or receipt.get("target_instance") != target
        or receipt.get("configuration_written") is not True
        or receipt.get("stage") != "provision_failed"
        or receipt.get("runtime_identity") is not None
        or receipt.get("prepared_id") is not None
        or receipt.get("failed_stage")
        not in {None, "configured", "installing", "native_setup"}
    ):
        _refuse()
    for configuration in (manager.config, saved_effective_configuration(manager)):
        if target in (((configuration.get("cleanuparr") or {}).get("instances")) or {}):
            _refuse()
    proposal = receipt.get("proposal")
    if not isinstance(proposal, dict) or not proposal.get("process_name"):
        _refuse()
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in (
            manager.config.get("puid", os.geteuid()),
            manager.config.get("pgid", os.getegid()),
        )
    ):
        _refuse()
    settings, _documents, _connections, mappings, source_fingerprint = (
        transition._source(manager.config, source, manager=manager)
    )
    if (
        not settings.get("enabled")
        or get_core_services(settings) != get_core_services(proposal)
        or (settings.get("arr_instance_name") or "")
        != (proposal.get("arr_instance_name") or "")
    ):
        _refuse()
    capture_configuration(
        manager,
        (),
        identities=transition._configuration_identities(source, target, mappings),
    )
    _workers_absent(directory, source, target, current_attempt)
    _paths_absent(proposal, target)
    _runtime_process_absent(handler, proposal)
    records = []
    candidates = list(Path(directory).glob("*.json"))
    if len(candidates) > 1000:
        _refuse()
    for candidate in candidates:
        if len(candidate.stem) != 32:
            continue
        row = read_receipt(transition._path(candidate.stem, directory=directory))
        if (row.get("source_instance"), row.get("target_instance")) != (
            source,
            target,
        ) or candidate.stem == current_attempt:
            continue
        if row.get("target_fingerprint") != receipt.get("proposal_identity"):
            continue
        if (
            row.get("status") not in {"prepare_failed", "interrupted"}
            or row.get("source_fingerprint") != source_fingerprint
            or any(
                key in row
                for key in (
                    "native_before",
                    "native_prepared",
                    "target_identity",
                    "source_stop_identity",
                )
            )
            or row.get("failed_phase")
            not in {
                None,
                "queued",
                "preparing",
                "installing_target",
                "native_setup",
                "reserved",
                "configured",
                "installing",
            }
            or any(
                row.get(key)
                for key in (
                    "source_stopped",
                    "source_stop_attempted",
                    "source_stop_identity",
                    "target_identity",
                    "native_before",
                    "native_connections",
                    "native_prepared",
                )
            )
        ):
            _refuse()
        records.append((candidate.stem, fingerprint(row)))
    if not records:
        _refuse()
    return RecoveryProof(
        source,
        target,
        fingerprint(receipt),
        source_fingerprint,
        fingerprint(
            {key: manager.config.get(key) for key in ("puid", "pgid", "data_root")}
        ),
        tuple(sorted(records)),
    )


def recovery_proposal(
    manager, handler, source, target, directory, *, current_attempt=None
):
    from utils import cleanuparr_transition as transition
    from utils.cleanuparr_transition_target import target_proposal, _receipt_path

    retained = read_receipt(_receipt_path(target, directory))
    acknowledged = retained.get("recovery") or {}
    if acknowledged:
        if not isinstance(acknowledged, dict):
            _refuse()
        if not acknowledged.get("confirmed") or (
            retained.get("source_instance"),
            retained.get("target_instance"),
        ) != (source, target):
            _refuse()
        history_id = acknowledged.get("history_id")
        if not isinstance(history_id, str) or Path(history_id).name != history_id:
            _refuse()
        archived = (
            _history_directory(_receipt_path(target, directory), create=False)
            / history_id
        )
        if fingerprint(read_receipt(archived)) != acknowledged.get(
            "supersedes"
        ) or transition._source(manager.config, source, manager=manager)[
            4
        ] != acknowledged.get(
            "source_fingerprint"
        ):
            _refuse()
        if fingerprint(
            {key: manager.config.get(key) for key in ("puid", "pgid", "data_root")}
        ) != acknowledged.get("controller_fingerprint"):
            _refuse()
        previous_jobs = acknowledged.get("previous_jobs")
        if not isinstance(previous_jobs, list) or not previous_jobs:
            _refuse()
        for identifier, expected in previous_jobs:
            if (
                fingerprint(
                    read_receipt(transition._path(identifier, directory=directory))
                )
                != expected
            ):
                _refuse()
        _workers_absent(directory, source, target, current_attempt)
        removed_again = (
            retained.get("configuration_written") is True
            and retained.get("stage") == "provision_failed"
            and all(
                target not in (((view.get("cleanuparr") or {}).get("instances")) or {})
                for view in (manager.config, saved_effective_configuration(manager))
            )
        )
        if not removed_again:
            _name, candidate, manifest, _receipt = target_proposal(
                manager.config,
                source,
                target,
                directory,
                manager=manager,
                target_mode="create",
            )
            manifest.update(
                fingerprint=retained["proposal_identity"], recovery_required=True
            )
            public = {
                key: acknowledged[key]
                for key in (
                    "kind",
                    "fingerprint",
                    "confirmation_required",
                    "previous_prepared_ids",
                )
            }
            return None, candidate, manifest, public

    proof = inspect_recreation(
        manager, handler, source, target, directory, current_attempt=current_attempt
    )
    _name, candidate, manifest, _receipt = target_proposal(
        manager.config,
        source,
        target,
        directory,
        manager=manager,
        target_mode="create",
        recovery_proof=proof,
    )
    _paths_absent(candidate, target)
    digest = fingerprint(
        {"proof": proof.__dict__, "candidate": candidate, "target_mode": "create"}
    )
    public = {
        "kind": "removed_failed_target",
        "fingerprint": digest,
        "confirmation_required": True,
        "previous_prepared_ids": [identifier for identifier, _digest in proof.jobs],
    }
    manifest.update(
        fingerprint=fingerprint(
            {"candidate": manifest["fingerprint"], "recovery": digest}
        ),
        recovery_required=True,
    )
    return proof, candidate, manifest, public


def _history_directory(path, *, create):
    history = path.parent / "history"
    if create:
        history.mkdir(mode=0o700, exist_ok=True)
    info = history.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or any(parent.is_symlink() for parent in history.parents)
    ):
        _refuse()
    return history


def _archive_copy(path, raw, receipt_fingerprint):
    history = _history_directory(path, create=True)
    archived = history / (path.stem + "-" + receipt_fingerprint + ".json")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".recovery-", dir=history)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, archived, follow_symlinks=False)
        except FileExistsError:
            if read_private_text(archived) != raw:
                _refuse()
    finally:
        temporary.unlink(missing_ok=True)
    directory = os.open(
        history, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return archived


def reserve_recreation(
    manager,
    handler,
    source,
    target,
    directory,
    *,
    source_fingerprint,
    target_fingerprint,
    recovery_fingerprint,
    current_attempt=None,
):
    from utils.cleanuparr_transition_target import _default_target, _receipt_path

    proof, candidate, manifest, public = recovery_proposal(
        manager, handler, source, target, directory, current_attempt=current_attempt
    )
    if (
        (proof is not None and proof.source_fingerprint != source_fingerprint)
        or manifest["fingerprint"] != target_fingerprint
        or public["fingerprint"] != recovery_fingerprint
    ):
        _refuse()
    if proof is None:
        return public
    path = _receipt_path(target, directory)
    from utils import cleanuparr_transition_jobs as jobs

    with jobs._LOCK:
        _workers_absent(directory, source, target, current_attempt)
        refreshed = inspect_recreation(
            manager, handler, source, target, directory, current_attempt=current_attempt
        )
        if refreshed != proof:
            _refuse()
        with _RECEIPT_IO_LOCK:
            raw = read_private_text(path)
            proof.verify_receipt(json.loads(raw), source, target)
            archived = _archive_copy(path, raw, proof.receipt_fingerprint)
            # The old active receipt remains in place until this fresh reservation
            # is atomically published. An archive-only interruption stays blocked.
            write_receipt(
                path,
                {
                    "protocol_version": 1,
                    "source_instance": source,
                    "target_instance": target,
                    "target_mode": "create",
                    "proposal_identity": target_fingerprint,
                    "proposal_config_identity": fingerprint(candidate),
                    "proposal": copy.deepcopy(candidate),
                    "original_placeholder": None,
                    "configuration_written": False,
                    "stage": "reserved",
                    "created_at": time.time(),
                    "auto_setup_after_cutover": bool(
                        _default_target(manager).get("auto_setup", True)
                    ),
                    "recovery": {
                        **public,
                        "confirmed": True,
                        "history_id": archived.name,
                        "supersedes": proof.receipt_fingerprint,
                        "source_fingerprint": source_fingerprint,
                        "controller_fingerprint": proof.controller_fingerprint,
                        "previous_jobs": [list(row) for row in proof.jobs],
                    },
                },
            )
            descriptor = os.open(
                path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return public
