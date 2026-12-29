"""Bring up only the recorded provider and delivery chain before consumers."""

from configparser import ConfigParser
from contextlib import closing
import os
from pathlib import Path
import time
import subprocess

import psycopg2

from utils.infinidysk_migration_admission import admit_v2_job
from utils.managed_data_aliases import service_data_alias
from utils.infinidysk_v2_postgres import INFINIDYSK_V2_POSTGRES_MANAGER, _fingerprint
from utils.infinidysk_v2_postgres_prepare import _managed_process, _prove_cluster
from utils.infinidysk_v2_postgres_recovery import (
    REVIEW,
    candidate,
    check_target,
    saved_selection,
    verify_switch,
)
from utils.infinidysk_v2_runtime import (
    _directory,
    ensure_active_v2_runtime,
    installed_active_v2_version,
    runtime_dir,
)
from utils.infinidysk_v2_topology import (
    validate_native_mount_target,
    validate_rclone_topology,
    validate_selected_owners,
    selected_topology,
)


def _wait(handler, probe):
    deadline = time.monotonic() + 120
    while not handler.shutting_down and time.monotonic() < deadline:
        try:
            if probe():
                return
        except (OSError, ValueError, psycopg2.OperationalError):
            pass
        time.sleep(1)
    raise ValueError(REVIEW)


def _existing_cluster(config, postgres, expected):
    directory = Path(postgres["config_dir"])
    logical, mapped = service_data_alias(
        "postgres", postgres, config.get("data_root") or "/data"
    )
    if (
        directory == logical
        and directory.is_symlink()
        and directory.readlink() == mapped
    ):
        directory = mapped
    directory = _directory(directory)
    control = _directory(directory / "global") / "pg_control"
    for item in (directory / "PG_VERSION", control):
        if item.is_symlink() or not item.is_file():
            raise ValueError(REVIEW)
    # An existing but unrelated cluster must not be started to probe its ID.
    result = subprocess.run(
        ["pg_controldata", str(directory)],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
        timeout=20,
        check=True,
    )
    if not any(
        key.strip() == "Database system identifier" and value.strip() == expected
        for key, _, value in (
            line.partition(":") for line in result.stdout.splitlines()
        )
    ):
        raise ValueError(REVIEW)


def _managed_ready(manager, job, postgres):
    process = _managed_process(manager, postgres)
    target = job["target_private"]
    if target["host"] not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(REVIEW)
    hostaddr = "::1" if target["host"] == "::1" else "127.0.0.1"
    with closing(
        psycopg2.connect(
            **target,
            hostaddr=hostaddr,
            connect_timeout=3,
            options="-c statement_timeout=5000",
        )
    ) as connection:
        connection.set_session(readonly=True, autocommit=True)
        with connection.cursor() as cursor:
            return (
                _prove_cluster(cursor, postgres, process, target)
                == job["target_identity"]["system_identifier"]
            )


def _launch(handler, config, key, service, started, instance=None):
    name = service["process_name"]
    if (
        handler.shutting_down
        or service.get("enabled") is not True
        or not name
        or config.find_key_for_process(name) != (key, instance)
        or handler._prefixed_name(name) in handler.process_names
    ):
        raise ValueError(REVIEW)
    success, _ = handler.start_prepared_process(name)
    if not success:
        raise ValueError(REVIEW)
    started.add(name)


def _delivery_owner(manager, service, job):
    instances = (manager._config().get("rclone") or {}).get("instances") or {}
    if not validate_selected_owners(service, instances)[0]:
        raise ValueError(REVIEW)
    if service.get("mount_backend") == "fuse":
        return None
    if not validate_rclone_topology(service, instances)[0]:
        raise ValueError(REVIEW)
    (owner,) = selected_topology(service, instances)
    name = owner["instance"]
    instance = instances[name]
    expected = job["rclone_fingerprints"][name]
    # Startup prunes derived wait entries. Only reconstruct the standard
    # native health URL if doing so recovers the complete original digest.
    if "wait_for_url" not in instance and _fingerprint(instance) != expected:
        port = int(service.get("frontend_port") or 3000)
        restored = {
            **instance,
            "wait_for_url": [{"url": f"http://127.0.0.1:{port}/healthz"}],
        }
        if _fingerprint(restored) == expected:
            instance.update(restored)
    if (
        _fingerprint(instance) != expected
        or not instance.get("command")
        or not validate_native_mount_target(owner["path"])[0]
    ):
        raise ValueError(REVIEW)
    # A saved command and a correctly named mount do not prove that the
    # referenced remote still points at the selected native WebDAV endpoint.
    remote = ConfigParser(interpolation=None)
    path = Path(instance["config_file"])
    if not path.is_file() or path.is_symlink():
        raise ValueError(REVIEW)
    with path.open(encoding="utf-8") as source:
        remote.read_file(source)
    section = remote[instance["mount_name"]]
    port = int(service.get("frontend_port") or 3000)
    if (
        section.get("type") != "webdav"
        or section.get("url") != f"http://127.0.0.1:{port}/"
        or f"--config={path}" not in instance["command"]
    ):
        raise ValueError(REVIEW)
    return name, instance, Path(owner["path"])


def _restore_runtime(handler, config, service):
    from utils.infinidysk_v2_update import native_runtime_restore_metadata

    if not installed_active_v2_version(service):
        root = Path(config.file_path).parent / "updates" / "infinidysk-v2"
        if not native_runtime_restore_metadata(
            service, root, data_root=config.get("data_root") or "/data"
        ):
            raise ValueError(REVIEW)
        # Image recreation can discard /opt. Restore the recorded build only,
        # never substitute a newly resolved release for an existing database.
        if not ensure_active_v2_runtime(handler, service["process_name"], service)[0]:
            raise ValueError(REVIEW)


def _recover(manager, job):
    config, handler = manager._config(), manager.process_handler
    service = config.get("infinidysk")
    if (
        not service.get("command")
        and _fingerprint(service) != job["service_fingerprint"]
    ):
        derived = {**service, "command": [str(runtime_dir(service) / "infinidysk")]}
        if _fingerprint(derived) == job["service_fingerprint"]:
            service.update(derived)
    saved_selection(manager, job)
    owner = _delivery_owner(manager, service, job)
    started = set()
    if job.get("managed_postgres_fingerprint"):
        from utils.postgres import ensure_run_directory

        postgres = config.get("postgres")
        if (
            postgres.get("enabled") is not True
            or _fingerprint(postgres) != job["managed_postgres_fingerprint"]
        ):
            raise ValueError(REVIEW)
        _existing_cluster(config, postgres, job["target_identity"]["system_identifier"])
        if not ensure_run_directory()[0]:
            raise ValueError(REVIEW)
        # The ordinary setup path may initialize an absent database or
        # provision roles. Neither is authorized by a recovery receipt.
        _launch(handler, config, "postgres", postgres, started)
        _wait(handler, lambda: _managed_ready(manager, job, postgres))
    check_target(manager, job)
    _restore_runtime(handler, config, service)
    saved_selection(manager, job)
    _launch(handler, config, "infinidysk", service, started)
    _wait(
        handler,
        lambda: manager._native(path="/healthz", timeout=2).get("status")
        in ("ok", "ready", "healthy"),
    )
    if owner:
        key, instance, mount = owner
        if not validate_native_mount_target(mount)[0]:
            raise ValueError(REVIEW)
        mount.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(
                mount,
                int(config.get("puid")),
                int(config.get("pgid")),
                follow_symlinks=False,
            )
        _launch(handler, config, "rclone", instance, started, key)
    _wait(handler, manager._delivery_ready)
    if any(
        handler.process_names[handler._prefixed_name(name)].poll() is not None
        for name in started
    ):
        raise ValueError(REVIEW)
    verify_switch(manager, job, manager._native(timeout=2))
    return frozenset(started)


def resume_external_cutover(handler, config, *, manager=INFINIDYSK_V2_POSTGRES_MANAGER):
    """Do not grant general cold-resume rights to recovery_required records."""
    manager.configure(process_handler=handler, config_manager=config)
    with manager._lock:
        job = manager._job()
        if (
            not job
            or job.get("status") not in ("syncing", "recovery_required")
            or job.get("stage") != "syncing"
        ):
            return frozenset()
        if job["status"] == "syncing" and manager._boot().get("migration"):
            return frozenset()  # Ordinary online transfer is still in progress.
        if not candidate(job):
            raise ValueError(REVIEW)
        with admit_v2_job("postgres", existing=True):
            return _recover(manager, job)
