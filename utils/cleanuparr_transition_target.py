"""Read-only target proposals and receipt-owned native target provisioning."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import time

from utils.setup_storage import setup_directory
from utils.arrangement_http import ApiClient, ApiError
from utils.cleanuparr_settings import CleanuparrSetupError, _state_path, instance_url
from utils.core_services import get_core_services
from utils.integration_ownership import fingerprint
from utils.cleanuparr_transition_identity import (
    legacy_target_identity_matches,
    target_identity_matches,
)
from utils.cleanuparr_transition_io import (
    read_receipt as read_ownership,
    write_receipt as write_ownership,
)
from utils.runtime_paths import default_config_file
from utils.cleanuparr_transition_errors import (
    failed_setup_result,
    failure_diagnostics,
    safe_phase,
)
from utils.cleanuparr_transition_persistence import (
    capture_configuration,
    persist_configuration,
    saved_effective_configuration,
    validate_configuration,
    validate_changes,
    present,
)
from utils.service_lifecycle import ServiceLifecycleBusy, service_start_admission


def _default_target(manager=None):
    path = getattr(manager, "default_config_path", None) or default_config_file()
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    template = ((value.get("cleanuparr") or {}).get("instances") or {}).get("Default")
    if not isinstance(template, dict):
        raise CleanuparrSetupError("The shipped Cleanuparr template is unavailable.")
    return copy.deepcopy(template)


def notice_subject(source_instance):
    identity = json.dumps(["neutarr", source_instance], separators=(",", ":"))
    return "cleanuparr:" + hashlib.sha256(identity.encode()).hexdigest()


def assert_saved_configuration(
    manager, allowed_paths=(), *, identities=(), known_identities=None
):
    return capture_configuration(
        manager, allowed_paths, identities=identities, known_identities=known_identities
    )


def save_owned_configuration(manager, allowed_paths, *, guard, journal=None):
    if {tuple(path) for path in allowed_paths} != {
        tuple(row["path"]) for row in guard["baseline"]["paths"]
    }:
        raise CleanuparrSetupError(
            "The configuration write does not match its owned transition scope."
        )
    persist_configuration(manager, guard, journal=journal)


def _receipt_path(target_instance, directory, *, create=False):
    parent = Path(directory)
    setup_directory(parent, create=create)
    if parent.exists():
        info = parent.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or any(ancestor.is_symlink() for ancestor in parent.parents)
        ):
            raise CleanuparrSetupError(
                "Target preparation storage must be private and controller-owned."
            )
    elif parent.is_symlink():
        raise CleanuparrSetupError(
            "Target preparation storage cannot be a symbolic link."
        )
    root = parent / "targets"
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    if root.exists():
        info = root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or any(parent.is_symlink() for parent in root.parents)
        ):
            raise CleanuparrSetupError(
                "Target preparation receipts must be private and controller-owned."
            )
    elif root.is_symlink():
        raise CleanuparrSetupError(
            "Target preparation storage cannot be a symbolic link."
        )
    key = fingerprint(["cleanuparr-target", target_instance])
    return root / (key + ".json")


def _configured_services(configuration):
    for family, section in configuration.items():
        if not isinstance(section, dict):
            continue
        if section.get("process_name"):
            yield family, None, section
        for name, entry in (section.get("instances") or {}).items():
            if isinstance(entry, dict):
                yield family, name, entry
        if family == "dumb":
            for name, entry in section.items():
                if isinstance(entry, dict) and entry.get("process_name"):
                    yield "dumb_" + name, None, entry


def _present(path):
    return bool(path) and (Path(path).exists() or Path(path).is_symlink())


def _runtime_identity(settings):
    root = Path(settings["runtime_dir"])
    marker, binary = root / ".dumb-cleanuparr.json", root / "Cleanuparr"
    if not marker.exists() or not binary.exists():
        return None
    identities = []
    for path in (marker, binary):
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise CleanuparrSetupError(
                "The migration-owned runtime identity is not protected by its controller."
            )
        identities.append(
            (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
                info.st_uid,
                info.st_gid,
                info.st_mode,
            )
        )
    return fingerprint(identities)


def _untouched_default(name, current, template):
    if name != "Default" or current != template or current.get("enabled"):
        return False
    if any(
        _present(current.get(key))
        for key in ("runtime_dir", "config_dir", "config_file", "log_file")
    ):
        return False
    return not _state_path(name).exists()


def _check_identities(configuration, name, candidate, *, replacing=False):
    paths = {
        key: Path(candidate[key]).resolve()
        for key in ("runtime_dir", "config_dir", "log_file")
    }
    if (
        paths["runtime_dir"] == paths["config_dir"]
        or paths["runtime_dir"] in paths["config_dir"].parents
        or paths["config_dir"] in paths["runtime_dir"].parents
    ):
        raise CleanuparrSetupError(
            "The proposed runtime and state directories overlap."
        )
    for family, instance, entry in _configured_services(configuration):
        if replacing and family == "cleanuparr" and instance == name:
            continue
        if (
            str(entry.get("process_name") or "").casefold()
            == candidate["process_name"].casefold()
        ):
            raise CleanuparrSetupError(
                "The proposed Cleanuparr process name is already configured. Choose another target name."
            )
        for other_key in ("runtime_dir", "config_dir", "log_file"):
            if not entry.get(other_key):
                continue
            other = Path(entry[other_key]).resolve()
            for key, path in paths.items():
                if path == other or path in other.parents or other in path.parents:
                    raise CleanuparrSetupError(
                        "The proposed Cleanuparr paths overlap an existing configured service, including a disabled instance. Choose another target name."
                    )


def _verify_unconfirmed_target(receipt, current):
    if (
        receipt
        and not receipt.get("configuration_written")
        and current is not None
        and not target_identity_matches(
            current, receipt.get("proposal_config_identity")
        )
        and not (
            isinstance(receipt.get("original_placeholder"), dict)
            and target_identity_matches(
                current, fingerprint(receipt["original_placeholder"])
            )
        )
    ):
        raise CleanuparrSetupError(
            "The unconfirmed migration-owned target has unsaved configuration changes. Existing settings were preserved; review its retained preparation before retrying."
        )


def target_proposal(
    configuration,
    source_instance,
    target_instance,
    directory,
    *,
    manager=None,
    target_mode=None,
    recovery_proof=None,
):
    source = ((configuration.get("neutarr") or {}).get("instances") or {}).get(
        source_instance
    )
    if not isinstance(source, dict) or not source.get("process_name"):
        raise CleanuparrSetupError(
            "Choose an exact configured NeutArr source instance."
        )
    name = target_instance or source_instance
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        raise CleanuparrSetupError(
            "Choose a nonempty target instance name of at most 128 characters."
        )
    template = _default_target(manager)
    saved_configuration = (
        saved_effective_configuration(manager)
        if manager is not None and getattr(manager, "file_path", None)
        else None
    )
    if target_mode not in {None, "create", "existing"}:
        raise CleanuparrSetupError("Choose create or explicit existing-target reuse.")
    existing = ((configuration.get("cleanuparr") or {}).get("instances") or {}).get(
        name
    )
    receipt = read_ownership(_receipt_path(name, directory))
    if recovery_proof is not None:
        from utils.cleanuparr_transition_recovery import RecoveryProof

        if not isinstance(recovery_proof, RecoveryProof) or target_mode != "create":
            raise CleanuparrSetupError(
                "Removed-target recovery requires its reviewed ownership proof."
            )
        recovery_proof.verify_receipt(receipt, source_instance, name)
        receipt = {}
    if receipt and (
        receipt.get("source_instance") != source_instance
        or receipt.get("target_instance") != name
    ):
        raise CleanuparrSetupError(
            "This target name is reserved by another retained preparation. Choose another target or review its recovery record."
        )
    _verify_unconfirmed_target(receipt, existing)
    if (
        receipt.get("runtime_identity") is not None
        and isinstance(existing, dict)
        and _runtime_identity(existing) != receipt["runtime_identity"]
    ):
        raise CleanuparrSetupError(
            "The migration-owned runtime changed after preparation. Retained state was preserved for explicit review."
        )
    if receipt.get("configuration_written"):
        if not isinstance(existing, dict) or not any(
            target_identity_matches(existing, identity)
            for identity in (
                receipt.get("configured_identity"),
                receipt.get("expected_launch_identity"),
            )
        ):
            raise CleanuparrSetupError(
                "The migration-owned target configuration changed or was removed. Existing state was preserved for review."
            )
        candidate, create, placeholder = copy.deepcopy(existing), False, False
    elif (
        receipt
        and isinstance(existing, dict)
        and target_identity_matches(existing, receipt.get("proposal_config_identity"))
    ):
        candidate, create, placeholder = copy.deepcopy(existing), False, False
    elif isinstance(existing, dict) and not _untouched_default(
        name, existing, template
    ):
        if target_mode == "create":
            raise CleanuparrSetupError(
                "A real Cleanuparr instance already uses this name. Choose another target name or explicitly review reuse of that existing instance."
            )
        candidate, create, placeholder = copy.deepcopy(existing), False, False
    else:
        if target_mode == "existing":
            raise CleanuparrSetupError(
                "The requested existing target is not configured. Choose creation instead."
            )
        from utils.cleanuparr_runtime import scope_fresh_cleanuparr_instance

        candidate = scope_fresh_cleanuparr_instance(template, name)
        cores = get_core_services(source)
        candidate["core_service"] = (
            copy.deepcopy(source.get("core_service"))
            if not source.get("core_services")
            else cores
        )
        if candidate["core_service"] is None:
            candidate["core_service"] = ""
        candidate["arr_instance_name"] = source.get("arr_instance_name") or ""
        candidate.update(
            enabled=True,
            auto_setup=False,
            arr_instances=[],
            downloader_instances=[],
            postgres_enabled=False,
            postgres_database="",
        )
        candidate["env"] = {
            **(candidate.get("env") or {}),
            "DATABASE_PROVIDER": "sqlite",
        }
        candidate["process_name"] = (
            "Cleanuparr" if name == "Default" else "Cleanuparr " + name
        )
        used_ports = set()
        reservations = [configuration] + (
            [saved_configuration] if saved_configuration is not None else []
        )
        for family, instance, entry in (
            service
            for values in reservations
            for service in _configured_services(values)
        ):
            if family == "cleanuparr" and instance == name:
                if existing is not None or (
                    receipt
                    and not receipt.get("configuration_written")
                    and receipt.get("configuration_guard", {}).get("pending")
                    and fingerprint(entry) == receipt.get("proposal_config_identity")
                ):
                    continue
            for key in (key for key in entry if key == "port" or key.endswith("_port")):
                try:
                    used_ports.add(int(entry.get(key)))
                except (ValueError, TypeError):
                    pass
        port = int(template.get("port") or 11011)
        maximum = min(65535, port + 255)
        while port <= maximum and (port in used_ports or not _port_unclaimed(port)):
            port += 1
        if port > maximum:
            raise CleanuparrSetupError(
                "No unassigned Cleanuparr listener port is available."
            )
        candidate["port"] = port
        placeholder = isinstance(existing, dict)
        _check_identities(configuration, name, candidate, replacing=placeholder)
        if saved_configuration is not None:
            saved_target = (
                (saved_configuration.get("cleanuparr") or {}).get("instances") or {}
            ).get(name)
            owned_saved = bool(
                receipt
                and not receipt.get("configuration_written")
                and saved_target is not None
                and fingerprint(saved_target)
                == receipt.get("proposal_config_identity")
                == fingerprint(candidate)
                and receipt.get("configuration_guard", {}).get("pending")
            )
            if saved_target is not None and existing is None:
                if not owned_saved:
                    raise CleanuparrSetupError(
                        "This target name already exists in the saved configuration but not the current runtime selection. Review that involved service before creating a replacement."
                    )
            _check_identities(
                saved_configuration,
                name,
                candidate,
                replacing=placeholder or owned_saved,
            )
        if any(
            _present(candidate.get(key))
            for key in ("runtime_dir", "config_dir", "log_file")
        ):
            raise CleanuparrSetupError(
                "The proposed target already has unclaimed runtime or state. It was not adopted or overwritten."
            )
        if receipt and fingerprint(candidate) != receipt.get(
            "proposal_config_identity"
        ):
            raise CleanuparrSetupError(
                "The target proposal changed after interrupted preparation. Review a new target name; retained files were preserved."
            )
        create = True
    manifest = {
        "instance": name,
        "process_name": candidate.get("process_name"),
        "exists": isinstance(existing, dict) and not create,
        "would_create": create,
        "reuses_untouched_template": placeholder,
        "owned_preparation": bool(receipt),
        "requires_review": isinstance(existing, dict) and not create and not receipt,
        "port": candidate.get("port"),
        "core_service": copy.deepcopy(candidate.get("core_service")),
        "core_services": get_core_services(candidate),
        "arr_instance_name": candidate.get("arr_instance_name") or "",
        "runtime_dir": candidate.get("runtime_dir"),
        "config_dir": candidate.get("config_dir"),
        "target_mode": target_mode,
        "fingerprint": fingerprint({"settings": candidate, "target_mode": target_mode}),
    }
    return name, candidate, manifest, receipt


def _running(handler, name):
    processes = getattr(handler, "process_names", {})
    process = processes.get(name)
    if process is None and hasattr(handler, "_prefixed_name"):
        process = processes.get(handler._prefixed_name(name))
    return process is not None and process.poll() is None


def _wait_ready(settings, *, client_factory=ApiClient, timeout=60):
    client = client_factory(instance_url(settings), managed=True, timeout=2)
    deadline = time.monotonic() + timeout
    while True:
        try:
            response = client.request("GET", "/health/ready")
            if response.status_code == 200:
                return
        except (ApiError, OSError):
            pass
        if time.monotonic() >= deadline:
            raise CleanuparrSetupError(
                "The prepared Cleanuparr process has not reached native readiness yet. The source remains unchanged; retry this retained preparation."
            )
        time.sleep(0.25)


def _port_unclaimed(port):
    with socket.socket() as connection:
        connection.settimeout(0.05)
        return connection.connect_ex(("127.0.0.1", port)) != 0


def retained_target_guard(
    manager, receipt, source_instance, target_instance, identities
):
    """Revalidate only an exact receipt-owned uncertain initial publication."""
    guard = receipt.get("configuration_guard") if receipt else None
    if receipt.get("configuration_written") or not guard or not guard.get("pending"):
        return None
    target_path = ("cleanuparr", "instances", target_instance)
    current = ((manager.config.get("cleanuparr") or {}).get("instances") or {}).get(
        target_instance
    )
    _verify_unconfirmed_target(receipt, current)
    expected = {target_path, ("neutarr", "instances", source_instance), *identities}
    if {tuple(row["path"]) for row in guard["baseline"]["paths"]} != {target_path} or {
        tuple(row["path"]) for row in guard["baseline"]["identities"]
    } != expected:
        raise CleanuparrSetupError(
            "The retained target write does not match its exact source and Arr scope. Existing settings were preserved for review."
        )
    validate_configuration(manager, guard, owned_ram_changes=True)
    return guard


def _binding_guard(receipt, source, target, identities):
    guard = receipt.get("binding_configuration_guard")
    if guard is None:
        return None
    leaf = ("cleanuparr", "instances", target, "env", "BIND_ADDRESS")
    scope = {
        ("neutarr", "instances", source),
        ("cleanuparr", "instances", target),
        *map(tuple, identities),
    }
    for snapshot in (guard.get("baseline"), guard.get("pending")):
        if snapshot is None:
            continue
        if {tuple(row["path"]) for row in snapshot["paths"]} != {leaf} or {
            tuple(row["path"]) for row in snapshot["identities"]
        } != scope:
            raise CleanuparrSetupError(
                "The retained launch write does not match this exact preparation scope."
            )
    return guard


def _canonical_running_binding(
    manager, source, name, target, receipt, path, identities, known
):
    from utils.cleanuparr_runtime import (
        cleanuparr_launch_config,
        validate_cleanuparr_native_listener,
    )

    guard = _binding_guard(receipt, source, name, identities)
    trusted = tuple(known.get(("cleanuparr", "instances", name), ()))
    legacy = any(
        legacy_target_identity_matches(target, identity) for identity in trusted
    )
    if guard is None and not legacy:
        return
    launch = cleanuparr_launch_config(target)
    desired = copy.deepcopy(target)
    if (
        target.get("bind_address") != "0.0.0.0"
        or not isinstance(desired.get("env"), dict)
        or desired["env"].get("BIND_ADDRESS") not in {"127.0.0.1", "0.0.0.0"}
    ):
        raise CleanuparrSetupError(
            "The running legacy target needs normal configuration before preparation."
        )
    desired["env"]["BIND_ADDRESS"] = "0.0.0.0"
    if fingerprint(desired) != fingerprint({**copy.deepcopy(target), **launch}):
        raise CleanuparrSetupError(
            "The running legacy target has other launch changes requiring review."
        )
    validate_cleanuparr_native_listener(target, launch)
    leaf = ("cleanuparr", "instances", name, "env", "BIND_ADDRESS")
    if guard is None:
        guard = capture_configuration(
            manager,
            [leaf],
            identities=[("neutarr", "instances", source), *identities],
            known_identities=known,
        )
        receipt["binding_configuration_guard"] = guard
    validate_changes(manager, guard, {leaf: present("0.0.0.0")}, owned_ram_changes=True)
    previous = target["env"]["BIND_ADDRESS"]
    target["env"]["BIND_ADDRESS"] = "0.0.0.0"

    def journal(current):
        receipt["binding_configuration_guard"] = current
        write_ownership(path, receipt)

    try:
        save_owned_configuration(manager, [leaf], guard=guard, journal=journal)
    except Exception:
        if not guard.get("write_attempted"):
            target["env"]["BIND_ADDRESS"] = previous
        raise


def provisioned_configuration_identities(manager, source, name, path):
    if path is None:
        return {}
    receipt = read_ownership(path)
    target = manager.config["cleanuparr"]["instances"][name]
    current = fingerprint(target)
    if (
        receipt.get("source_instance") != source
        or receipt.get("target_instance") != name
        or receipt.get("configured_identity") != current
    ):
        raise CleanuparrSetupError(
            "The owned target changed before its prepared configuration was captured."
        )
    known = {current}
    if target.get("bind_address") == "0.0.0.0":
        without_default = copy.deepcopy(target)
        without_default.pop("bind_address")
        known.add(fingerprint(without_default))
    return {("cleanuparr", "instances", name): known}


def provision_target(
    manager,
    handler,
    updater,
    source_instance,
    target_instance,
    expected_fingerprint,
    directory,
    *,
    client_factory=ApiClient,
    target_mode=None,
    configuration_identities=(),
):
    process_name = target_instance or "Cleanuparr target"
    try:
        with service_start_admission(handler, process_name):
            return _provision_target_admitted(
                manager,
                handler,
                updater,
                source_instance,
                target_instance,
                expected_fingerprint,
                directory,
                client_factory=client_factory,
                target_mode=target_mode,
                configuration_identities=configuration_identities,
            )
    except ServiceLifecycleBusy as error:
        raise CleanuparrSetupError(str(error)) from None


def _provision_target_admitted(
    manager,
    handler,
    updater,
    source_instance,
    target_instance,
    expected_fingerprint,
    directory,
    *,
    client_factory=ApiClient,
    target_mode=None,
    configuration_identities=(),
):
    name, candidate, manifest, receipt = target_proposal(
        manager.config,
        source_instance,
        target_instance,
        directory,
        manager=manager,
        target_mode=target_mode,
    )
    target_path = ("cleanuparr", "instances", name)
    known = (
        {
            target_path: {
                value
                for value in (
                    receipt.get("proposal_config_identity"),
                    receipt.get("configured_identity"),
                    receipt.get("expected_launch_identity"),
                )
                if value
            }
        }
        if receipt
        else None
    )
    target_node = ("cleanuparr", "instances", name)
    if known and any(
        legacy_target_identity_matches(candidate, identity)
        for identity in tuple(known[target_node])
    ):
        from utils.cleanuparr_runtime import cleanuparr_launch_config

        rendered = {**copy.deepcopy(candidate), **cleanuparr_launch_config(candidate)}
        precise = copy.deepcopy(candidate)
        if isinstance(precise.get("env"), dict):
            precise["env"]["BIND_ADDRESS"] = "0.0.0.0"
            if fingerprint(precise) == fingerprint(rendered):
                for value in (candidate, precise):
                    known[target_node].add(fingerprint(value))
                    without_default = copy.deepcopy(value)
                    without_default.pop("bind_address")
                    known[target_node].add(fingerprint(without_default))
    binding_guard = _binding_guard(
        receipt or {}, source_instance, name, configuration_identities
    )
    retained_guard = retained_target_guard(
        manager, receipt, source_instance, name, configuration_identities
    )
    recovering_write = retained_guard is not None
    if binding_guard is not None:
        validate_configuration(manager, binding_guard, owned_ram_changes=True)
        guard = binding_guard
    elif recovering_write:
        guard = retained_guard
    else:
        guard = assert_saved_configuration(
            manager,
            [target_path],
            identities=[
                ("neutarr", "instances", source_instance),
                *configuration_identities,
            ],
            known_identities=known,
        )
    # A disk/RAM edit between proposal and baseline capture must not turn a
    # previously absent target into an authorized whole-node replacement.
    _name, current, current_manifest, _receipt = target_proposal(
        manager.config,
        source_instance,
        target_instance,
        directory,
        manager=manager,
        target_mode=target_mode,
    )
    if fingerprint(current) != fingerprint(candidate) or current_manifest != manifest:
        raise CleanuparrSetupError(
            "The target changed while its configuration baseline was captured. Review a fresh target proposal; existing settings were preserved."
        )
    if expected_fingerprint and manifest["fingerprint"] != expected_fingerprint:
        # A retry may have its original proposal fingerprint, while the normal
        # installer has already added owned launch environment to the config.
        if not receipt or receipt.get("proposal_identity") != expected_fingerprint:
            raise CleanuparrSetupError(
                "The target changed after preview. Review a fresh target proposal before preparation."
            )
        if receipt.get("target_mode") != target_mode:
            raise CleanuparrSetupError(
                "The accepted creation or reuse choice changed; preview the target again."
            )
    if not manifest["would_create"] and not receipt:
        return name, candidate, manifest, None
    if updater is None:
        raise CleanuparrSetupError(
            "Managed target installation requires the DUMB lifecycle updater; no target or source was changed."
        )
    if not receipt.get("configuration_written"):
        validate_changes(
            manager,
            guard,
            {target_path: present(candidate)},
            owned_ram_changes=recovering_write,
        )
    path = _receipt_path(name, directory, create=True)
    instances = manager.config.setdefault("cleanuparr", {}).setdefault("instances", {})
    if not receipt:
        if _running(handler, candidate["process_name"]):
            raise CleanuparrSetupError(
                "The proposed target process identity is already running without matching preparation ownership. It was not replaced."
            )
        if not _port_unclaimed(candidate["port"]):
            raise CleanuparrSetupError(
                "The proposed target port is already in use outside its configured identity. Preview another target before preparation."
            )
        receipt = {
            "protocol_version": 1,
            "source_instance": source_instance,
            "target_instance": name,
            "target_mode": target_mode,
            "proposal_identity": manifest["fingerprint"],
            "proposal_config_identity": fingerprint(candidate),
            "proposal": copy.deepcopy(candidate),
            "original_placeholder": copy.deepcopy(instances.get(name)),
            "configuration_written": False,
            "stage": "reserved",
            "created_at": time.time(),
            "auto_setup_after_cutover": bool(
                _default_target(manager).get("auto_setup", True)
            ),
            "configuration_guard": guard,
        }
        write_ownership(path, receipt)
    if not receipt.get("configuration_written"):
        previous = instances.get(name)
        instances[name] = copy.deepcopy(candidate)
        try:

            def journal(current):
                receipt["configuration_guard"] = current
                write_ownership(path, receipt)

            save_owned_configuration(
                manager, [target_path], guard=guard, journal=journal
            )
        except Exception:
            if previous is None:
                instances.pop(name, None)
            else:
                instances[name] = previous
            raise
        receipt.update(
            configuration_written=True,
            configured_identity=fingerprint(instances[name]),
            stage="configured",
        )
        write_ownership(path, receipt)
    target = instances[name]
    from utils.cleanuparr_runtime import cleanuparr_launch_config

    expected_native_identity = fingerprint(
        {**copy.deepcopy(target), **cleanuparr_launch_config(target)}
    )
    receipt["expected_launch_identity"] = expected_native_identity
    write_ownership(path, receipt)
    try:
        if _running(handler, target["process_name"]):
            _canonical_running_binding(
                manager,
                source_instance,
                name,
                target,
                receipt,
                path,
                configuration_identities,
                known or {},
            )
        else:
            receipt["stage"] = "installing"
            write_ownership(path, receipt)
            process, error = updater.auto_update(
                target["process_name"], enable_update=False
            )
            if not process or error:
                raise failed_setup_result(error)
        if not any(
            target_identity_matches(target, identity)
            for identity in (receipt["configured_identity"], expected_native_identity)
        ):
            raise CleanuparrSetupError(
                "The target changed outside its owned native setup. It was preserved for explicit review."
            )
        runtime_identity = _runtime_identity(target)
        if runtime_identity is None:
            raise CleanuparrSetupError(
                "The native installer did not establish a protected target runtime identity. NeutArr remains unchanged."
            )
        receipt.update(
            configured_identity=fingerprint(target), stage="awaiting_native_api"
        )
        receipt["runtime_identity"] = runtime_identity
        write_ownership(path, receipt)
        _wait_ready(target, client_factory=client_factory)
        receipt["stage"] = "native_ready"
        write_ownership(path, receipt)
    except Exception as error:
        receipt["failed_stage"] = safe_phase(receipt.get("stage"))
        receipt["failure"] = failure_diagnostics(error, receipt.get("stage"))
        receipt["stage"] = "provision_failed"
        # Normal setup owns only this target. Retain its updated native launch
        # configuration for an idempotent retry, never copy source state to it.
        if fingerprint(target) == expected_native_identity:
            receipt["configured_identity"] = expected_native_identity
        write_ownership(path, receipt)
        raise
    manifest.update(
        exists=True,
        would_create=False,
        owned_preparation=True,
        fingerprint=fingerprint({"settings": target, "target_mode": target_mode}),
    )
    return name, target, manifest, path


def mark_rollback_links(source_instance, target_instance, directory, identifiers):
    path = _receipt_path(target_instance, directory)
    receipt = read_ownership(path)
    if receipt and receipt.get("source_instance") == source_instance:
        receipt["rollback_disabled_ids"] = list(identifiers)
        write_ownership(path, receipt)


def update_provision_receipt(
    source_instance, target_instance, directory, settings, stage, prepared_id=None
):
    path = _receipt_path(target_instance, directory)
    receipt = read_ownership(path)
    if not receipt:
        return
    if receipt.get("source_instance") != source_instance or not receipt.get(
        "configuration_written"
    ):
        raise CleanuparrSetupError(
            "The retained target preparation no longer belongs to this source."
        )
    receipt.update(
        configured_identity=fingerprint(settings), stage=stage, updated_at=time.time()
    )
    if prepared_id:
        receipt["prepared_id"] = prepared_id
    write_ownership(path, receipt)


def provision_status(source_instance, directory):
    root = Path(directory) / "targets"
    if not root.exists():
        return None
    candidates = []
    for path in list(root.glob("*.json"))[:1000]:
        record = read_ownership(path)
        if record.get("source_instance") == source_instance:
            candidates.append(record)
    if not candidates:
        return None
    receipt = max(
        candidates, key=lambda row: row.get("updated_at", row.get("created_at", 0))
    )
    stage = receipt.get("stage")
    return {
        "protocol_version": 1,
        "status": (
            "prepare_failed"
            if stage == "provision_failed"
            else "target_ready" if stage == "native_ready" else "preparing"
        ),
        "source_instance": source_instance,
        "target_instance": receipt["target_instance"],
        "target_process_name": (receipt.get("proposal") or {}).get("process_name"),
        "source_preserved": True,
        "target_creation": {
            "owned_preparation": True,
            "stage": stage,
            "instance": receipt["target_instance"],
        },
    }
