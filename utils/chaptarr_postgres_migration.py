"""Chaptarr-only, rehearsal-bound three-store database cutover and recovery.

Provider selection is not data migration. Rehearsal uses isolated native schema
helpers and hot snapshots; only an explicitly authorized cutover stops the
original service. Final PostgreSQL destinations must not exist.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time

from psycopg2 import sql
from utils.postgres_migration_normalization import NORMALIZATION_POLICY

from utils import chaptarr_postgres_validation as validation
from utils.chaptarr_postgres import (
    CHAPTARR_POSTGRES_ROLES,
    ChaptarrPostgresError,
    chaptarr_database_selection,
    chaptarr_postgres_databases,
    chaptarr_postgres_environment,
    chaptarr_sqlite_paths,
)

_PROOF = "chaptarr-recovery.json"
_CONTRACT = "chaptarr-native-three-store-v1"


def _core():
    from utils import arr_postgres_migration

    return arr_postgres_migration


def _fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _instance(config_manager, process_name):
    key, instance_name = config_manager.find_key_for_process(process_name)
    instance = config_manager.get("chaptarr")
    if key != "chaptarr" or instance_name is not None or not isinstance(instance, dict):
        raise _core().ArrPostgresMigrationError(
            "The selected process is not the configured Chaptarr service."
        )
    return instance


def _paths(instance):
    paths = {name: Path(path) for name, path in chaptarr_sqlite_paths(instance).items()}
    paths["config_xml"] = (
        Path(instance.get("config_dir") or "/chaptarr/config") / "config.xml"
    )
    return paths


def _path_binding(paths, contracts):
    return _fingerprint(
        {
            name: {
                "path": str(path.resolve()),
                "physical_identity": contracts[name]["physical_identity"],
            }
            for name, path in paths.items()
            if name != "config_xml"
        }
    )


def _launch_binding(instance, postgres):
    # Credentials bind approvals but never enter the public job payload.
    native = _paths(instance)["config_xml"]
    return _fingerprint(
        {
            "instance": instance,
            "native_xml": (
                _digest(native)
                if native.is_file() and not native.is_symlink()
                else None
            ),
            "postgres_connection": {
                key: postgres.get(key)
                for key in ("host", "port", "user", "password", "config_dir")
            },
        }
    )


def _managed_identity(config_manager):
    identity = [
        config_manager.config.get("puid", os.geteuid()),
        config_manager.config.get("pgid", os.getegid()),
    ]
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in identity
    ):
        raise _core().ArrPostgresMigrationError(
            "Chaptarr managed OS identity is invalid."
        )
    return identity


def _catalog(postgres, databases):
    """Bind all database OIDs and the cluster without opening an absent target."""
    connection = _core()._pg_connect(postgres, "postgres")
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT system_identifier::text FROM pg_control_system()")
            cluster = str(cursor.fetchone()[0])
            result = {}
            for label, name in databases.items():
                cursor.execute(
                    "SELECT oid::text, datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user) "
                    "FROM pg_database WHERE datname=%s",
                    [name],
                )
                row = cursor.fetchone()
                result[label] = {
                    "name": name,
                    "exists": row is not None,
                    "database_oid": str(row[0]) if row else None,
                    "owned": bool(row and row[1]),
                }
        return {"system_identifier": cluster, "databases": result}
    finally:
        connection.close()


def _require_fresh_targets(postgres, databases, expected=None):
    catalog = _catalog(postgres, databases)
    if any(item["exists"] for item in catalog["databases"].values()):
        raise _core().ArrPostgresMigrationError(
            "Chaptarr migration requires three absent destination databases. "
            "Existing databases are never reset; choose fresh distinct names."
        )
    if expected is not None and catalog != expected:
        raise _core().ArrPostgresMigrationError(
            "Chaptarr PostgreSQL cluster or target identity changed after approval."
        )
    return catalog


def build_chaptarr_preflight(config_manager, process_name, api_state=None, root=None):
    core = _core()
    instance = _instance(config_manager, process_name)
    postgres = config_manager.get("postgres", {}) or {}
    paths = _paths(instance)
    checks = []

    def check(name, ok, message, *, warning=False):
        checks.append(
            {
                "id": name,
                "status": "pass" if ok else ("warn" if warning else "fail"),
                "message": message,
            }
        )

    check(
        "service_enabled",
        instance.get("enabled") is True,
        "Chaptarr must be enabled before migration.",
    )
    check(
        "native_config",
        core._is_regular_file_without_symlink(paths["config_xml"]),
        "Chaptarr's initialized native XML must be a regular source file.",
    )
    native_candidates = [
        paths["main"].parent / value
        for value in ("chaptarr.db", "readarr.db", "audioarr.db")
    ]
    check(
        "native_main_selection",
        sum(os.path.lexists(path) for path in native_candidates) <= 1,
        "Multiple native main database filenames require preservation and review of the running source; no inactive file is deleted.",
    )
    contracts = {}
    stores = {}
    for label in ("main", "log", "cache", "staging"):
        try:
            contract = validation.sqlite_contract(paths[label])
            contracts[label] = contract
            size = paths[label].stat().st_size if contract["present"] else 0
            check(
                "sqlite_" + label,
                contract["present"],
                (
                    label.capitalize() + " SQLite store is validated."
                    if contract["present"]
                    else label.capitalize() + " SQLite store is absent."
                ),
                warning=label in {"log", "cache"},
            )
        except (OSError, ValueError, validation.ChaptarrMigrationValidationError):
            contract = {
                "present": False,
                "physical_identity": None,
                "fingerprint": None,
                "ledger": [],
                "tables": {},
                "derived_tables": [],
            }
            contracts[label] = contract
            size = 0
            check(
                "sqlite_" + label,
                False,
                label.capitalize()
                + " SQLite store is unsafe or failed integrity validation.",
            )
        stores[label] = {
            "path": str(paths[label]),
            "exists": contract["present"],
            "bytes": size,
            "display_size": core._format_bytes(size),
            "schema_fingerprint": contract["fingerprint"],
        }
    identity = None
    try:
        identity = validation.runtime_identity(instance)
        check(
            "installed_runtime",
            True,
            "The exact controller-managed Chaptarr runtime is identified.",
        )
    except (OSError, ValueError, validation.ChaptarrMigrationValidationError):
        check(
            "installed_runtime",
            False,
            "A complete, source-identified Chaptarr runtime is required.",
        )
    names = {}
    try:
        selection = chaptarr_database_selection(instance, postgres)
        names = chaptarr_postgres_databases(instance)
        check(
            "sqlite_mode",
            selection["provider"] == "sqlite" and not selection["managed"],
            "Migration starts only from native SQLite; explicit PostgreSQL selections are preserved.",
        )
        # Validate the managed endpoint without mutating the original environment.
        chaptarr_postgres_environment(
            instance, postgres, databases=names, enabled=True, override_native=True
        )
        from utils.service_backup_postgres import service_databases

        proposed = copy.deepcopy(config_manager.config)
        proposed["chaptarr"]["postgres_enabled"] = True
        proposed.setdefault("postgres", {})["enabled"] = True
        ownership = service_databases(proposed, "chaptarr")
        check(
            "target_scope",
            {row["database"] for row in ownership} == set(names.values()),
            "All three destinations must belong exclusively to this Chaptarr service.",
        )
    except (OSError, ValueError, RuntimeError):
        check(
            "sqlite_mode",
            False,
            "Database selection or managed ownership is contradictory; no native settings were changed.",
        )
    target = None
    try:
        role = core._postgres_role_summary(postgres)
        check(
            "postgres_role",
            role["superuser"] and role["createdb"],
            "Guarded imports require DUMB PostgreSQL SUPERUSER and CREATEDB privileges.",
        )
        if len(names) == 3:
            target = _catalog(postgres, names)
            check(
                "fresh_destinations",
                not any(row["exists"] for row in target["databases"].values()),
                "All three destination databases must be absent; existing databases are never reset.",
            )
    except Exception:
        check(
            "postgres_connection",
            False,
            "DUMB PostgreSQL or its physical identity could not be verified.",
        )
    running = api_state.get_status(process_name) == "running" if api_state else None
    healthy = False
    if running:
        healthy, _ = validation.application_health(instance, expected_provider="sqlite")
    check(
        "application_health",
        healthy,
        "Cutover requires the running SQLite application to pass native provider health.",
        warning=not running,
    )
    backup_root = Path(root or core.DEFAULT_ROOT)
    probe = backup_root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    needed = max(sum(store["bytes"] for store in stores.values()) * 3, 1024**3)
    try:
        available = shutil.disk_usage(probe).free
    except OSError:
        available = 0
    check(
        "backup_space",
        available >= needed,
        "Private backup storage must have room for source snapshots and rollback evidence.",
    )
    postgres_probe = Path(str(postgres.get("config_dir") or "/postgres_data"))
    while not postgres_probe.exists() and postgres_probe.parent != postgres_probe:
        postgres_probe = postgres_probe.parent
    try:
        postgres_free = shutil.disk_usage(postgres_probe).free
    except OSError:
        postgres_free = 0
    check(
        "postgres_space",
        postgres_free >= needed,
        "PostgreSQL storage needs room for isolated stages and retained final copies.",
    )
    failures = sum(item["status"] == "fail" for item in checks)
    binding = {
        "contract": _CONTRACT,
        "normalization_policy": NORMALIZATION_POLICY,
        "process_name": process_name,
        "service_key": "chaptarr",
        "runtime": identity,
        "managed_identity": _managed_identity(config_manager),
        "source_schema_fingerprint": _fingerprint(
            {key: value["fingerprint"] for key, value in contracts.items()}
        ),
        "source_path_fingerprint": _path_binding(paths, contracts),
        "source_migration_history_fingerprint": _fingerprint(
            {key: value["ledger"] for key, value in contracts.items()}
        ),
        "launch_config_fingerprint": _launch_binding(instance, postgres),
        "postgres_target_fingerprint": _fingerprint(target),
    }
    return {
        "process_name": process_name,
        "service_key": "chaptarr",
        "instance_name": None,
        "supported": True,
        "ready": failures == 0,
        "running": running,
        "postgres_enabled": instance.get("postgres_enabled") is True,
        "service_version": identity.get("version") if identity else None,
        "service_source_commit": identity.get("source_commit") if identity else None,
        "source_schema_fingerprint": _fingerprint(
            {key: value["fingerprint"] for key, value in contracts.items()}
        ),
        "source_path_fingerprint": _path_binding(paths, contracts),
        "launch_config_fingerprint": _launch_binding(instance, postgres),
        "source_migration_history_fingerprint": _fingerprint(
            {key: value["ledger"] for key, value in contracts.items()}
        ),
        "source_database_contract_file_fingerprint": (
            identity.get("fingerprint") if identity else None
        ),
        "source_database_contract_file": {
            "status": "identified" if identity else "missing"
        },
        "database_contract": _CONTRACT,
        "binding": binding,
        "sqlite": stores,
        "postgres": {
            "enabled": bool(postgres.get("enabled")),
            **{role + "_database": names.get(role) for role in CHAPTARR_POSTGRES_ROLES},
            "target_fingerprint": _fingerprint(target),
            "physical_identity": target,
        },
        "checks": checks,
        "failure_count": failures,
        "warning_count": sum(item["status"] == "warn" for item in checks),
        "confirmation_text": "MIGRATE " + process_name,
        "migration_notice": "Chaptarr requires a validated rehearsal and three fresh PostgreSQL destinations. "
        "Main and existing cache data are preserved; logs are optional. Native staging remains local SQLite. "
        "Cutover takes a cold staging snapshot. Rollback discards subsequent database, configuration and local queue writes, "
        "restores the saved SQLite checkpoint, and retains PostgreSQL copies for inspection.",
        "rehearsal_required": True,
        "supports_log_migration": True,
        "supports_cache_migration": True,
        "cache_migration_required": True,
        "preserved_sqlite_stores": [str(paths["staging"])],
        "backup_root": str(backup_root),
    }


def _proof(manager, payload):
    core = _core()
    directory = core._validate_private_child_directory(
        manager.backups_dir, Path(payload.get("backup_dir") or "")
    )
    path = core._validate_private_backup_file(directory / _PROOF, directory)
    if path.stat().st_size > core.MAX_MIGRATION_JOB_BYTES:
        raise core.ArrPostgresMigrationError("Chaptarr recovery proof is oversized.")
    proof = json.loads(path.read_text())
    if (
        proof.get("contract") != _CONTRACT
        or proof.get("job_id") != payload["job_id"]
        or proof.get("binding") != payload.get("binding")
    ):
        raise core.ArrPostgresMigrationError(
            "Chaptarr recovery proof does not match this job."
        )
    for name, expected in proof["backup_hashes"].items():
        candidate = core._validate_private_backup_file(directory / name, directory)
        if _digest(candidate) != expected:
            raise core.ArrPostgresMigrationError(
                "A Chaptarr recovery backup changed; no restoration was authorized."
            )
    return directory, proof


def _wait_health(instance, provider):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        healthy, _ = validation.application_health(instance, expected_provider=provider)
        if healthy:
            return
        time.sleep(0.2)
    raise _core().ArrPostgresMigrationError(
        "Chaptarr did not confirm its selected database provider after restart."
    )


def _create_final(postgres, source, destination):
    """Atomic fail-if-exists publication: never DROP a destination database."""
    connection = _core()._pg_connect(postgres, "postgres")
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} WITH TEMPLATE {} OWNER {}").format(
                    sql.Identifier(destination),
                    sql.Identifier(source),
                    sql.Identifier(postgres.get("user", "DUMB")),
                )
            )
    finally:
        connection.close()


def _create_stage(postgres, name):
    connection = _core()._pg_connect(postgres, "postgres")
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(name), sql.Identifier(postgres.get("user", "DUMB"))
                )
            )
    finally:
        connection.close()


def _drop_owned_stage(postgres, name, expected_oid, expected_cluster):
    catalog = _catalog(postgres, {"stage": name})
    if catalog["system_identifier"] != expected_cluster:
        raise _core().ArrPostgresMigrationError(
            "PostgreSQL cluster changed; no staging database was deleted."
        )
    current = catalog["databases"]["stage"]
    if not current["exists"]:
        return
    if current["database_oid"] != expected_oid or not current["owned"]:
        raise _core().ArrPostgresMigrationError(
            "Staging database identity changed; it was retained rather than deleted."
        )
    _core()._drop_database(postgres, name)


def _verify_sources_unchanged(instance, paths, expected_fingerprint):
    current = _paths(instance)
    if (
        current != paths
        or sum(
            os.path.lexists(current["main"].parent / name)
            for name in ("chaptarr.db", "readarr.db", "audioarr.db")
        )
        > 1
    ):
        raise _core().ArrPostgresMigrationError(
            "Chaptarr native source selection changed after approval."
        )
    contracts = {
        label: validation.sqlite_contract(path)
        for label, path in current.items()
        if label != "config_xml"
    }
    if _path_binding(current, contracts) != expected_fingerprint:
        raise _core().ArrPostgresMigrationError(
            "A Chaptarr source store appeared, disappeared or was replaced after approval."
        )


def run_chaptarr_job(
    manager, payload, config_manager, process_handler, api_state, logger
):
    core = _core()
    name = payload["process_name"]
    instance = _instance(config_manager, name)
    original = copy.deepcopy(instance)
    postgres = copy.deepcopy(config_manager.get("postgres", {}) or {})
    original_postgres = copy.deepcopy(postgres)
    paths = _paths(instance)
    names = chaptarr_postgres_databases(instance)
    job_id = manager._normalize_job_id(payload["job_id"])
    if payload.get("mode") not in {"rehearsal", "cutover"}:
        raise core.ArrPostgresMigrationError("Chaptarr migration mode is invalid.")
    stages = {
        role: "dumb_stage_chaptarr_" + job_id[:16] + "_" + role
        for role in CHAPTARR_POSTGRES_ROLES
    }
    created_stages = {}
    scratch = None
    stopped = False
    switched = False
    directory = manager.backups_dir / ("chaptarr-" + job_id)
    payload.update(
        status="running",
        started_at=int(time.time()),
        worker_pid=os.getpid(),
        worker_id=manager._worker_id,
        backup_dir=str(directory),
    )
    manager._save(payload)
    try:
        current = build_chaptarr_preflight(
            config_manager, name, api_state, manager.root
        )
        current_binding = core._preflight_binding(current)
        current_binding["include_logs"] = bool(payload.get("include_logs"))
        if not current["ready"] or current_binding != payload.get("binding"):
            raise core.ArrPostgresMigrationError(
                "Chaptarr source, configuration or PostgreSQL approval changed; run rehearsal again."
            )
        if payload["mode"] == "cutover":
            if (
                _managed_identity(config_manager)
                != payload["binding"]["managed_identity"]
            ):
                raise core.ArrPostgresMigrationError(
                    "Chaptarr managed identity changed before cutover."
                )
            rehearsal = manager.get_job(payload.get("rehearsal_job_id") or "")
            if (
                not rehearsal
                or rehearsal.get("status") != "completed"
                or rehearsal.get("mode") != "rehearsal"
                or rehearsal.get("binding") != payload["binding"]
                or (rehearsal.get("result") or {}).get("validated") is not True
                or bool(rehearsal.get("include_logs"))
                != bool(payload.get("include_logs"))
            ):
                raise core.ArrPostgresMigrationError(
                    "Chaptarr cutover requires a successful rehearsal for the same identity and selected stores."
                )
            healthy, _ = validation.application_health(
                instance, expected_provider="sqlite"
            )
            if not healthy:
                raise core.ArrPostgresMigrationError(
                    "Chaptarr cutover requires a healthy running SQLite service."
                )
        core._ensure_private_child_directory(manager.root, manager.backups_dir)
        core._ensure_private_child_directory(manager.backups_dir, directory)
        config_file = Path(str(getattr(config_manager, "file_path", "")))
        if not core._is_regular_file_without_symlink(config_file):
            raise core.ArrPostgresMigrationError(
                "DUMB's current configuration cannot be backed up safely."
            )
        core._copy_private_file(config_file, directory / "dumb_config.json")
        saved_configuration = json.loads((directory / "dumb_config.json").read_text())
        if (
            saved_configuration.get("chaptarr") != original
            or saved_configuration.get("postgres", {}) != original_postgres
        ):
            raise core.ArrPostgresMigrationError(
                "DUMB's saved Chaptarr/database configuration differs from its active selection."
            )
        if payload["mode"] == "cutover":
            manager._progress(
                payload,
                "stopping",
                "Stopping the exact healthy Chaptarr process group for cold snapshots.",
                8,
            )
            validation.stop_service(process_handler, name, instance, required=True)
            stopped = True
        _verify_sources_unchanged(
            instance, paths, payload["binding"]["source_path_fingerprint"]
        )
        if not core._is_regular_file_without_symlink(paths["config_xml"]):
            raise core.ArrPostgresMigrationError(
                "Native Chaptarr XML must be a regular, non-linked file."
            )
        # A cutover's native credentials/auth stamp must match the cold database,
        # not an earlier hot configuration copy taken while requests could run.
        core._copy_private_file(paths["config_xml"], directory / "config.xml")
        snapshots = {}
        for index, label in enumerate(("main", "log", "cache", "staging")):
            if paths[label].exists():
                destination = directory / paths[label].name

                def snapshot_progress(done, total, store=label, step=index):
                    manager._progress(
                        payload,
                        "backup",
                        f"Backing up Chaptarr {store}: {done} of {total} pages.",
                        9 + 2 * step + int(2 * done / max(total, 1)),
                        store=store,
                        pages_done=done,
                        pages_total=total,
                    )

                snapshot_progress(0, 0)
                core._backup_sqlite(
                    paths[label],
                    destination,
                    progress=snapshot_progress,
                    require_direct_source=True,
                )
                snapshots[label] = destination
        if "main" not in snapshots or "staging" not in snapshots:
            raise core.ArrPostgresMigrationError(
                "Main and local staging snapshots are required."
            )
        _verify_sources_unchanged(
            instance, paths, payload["binding"]["source_path_fingerprint"]
        )
        proof = {
            "contract": _CONTRACT,
            "job_id": job_id,
            "binding": copy.deepcopy(payload["binding"]),
            "paths": {key: str(value) for key, value in paths.items()},
            "native_owner": [
                paths["config_xml"].stat().st_uid,
                paths["config_xml"].stat().st_gid,
            ],
            "native_parent_identity": [
                paths["config_xml"].parent.stat().st_dev,
                paths["config_xml"].parent.stat().st_ino,
            ],
            "source_identities": {
                key: validation.sqlite_contract(path)["physical_identity"]
                for key, path in paths.items()
                if key != "config_xml"
            },
            "snapshots": {key: path.name for key, path in snapshots.items()},
            "backup_hashes": {
                path.name: _digest(path)
                for path in directory.iterdir()
                if path.is_file()
            },
            "databases": names,
            "was_running": stopped or bool(current["running"]),
        }
        core._atomic_json(directory / _PROOF, proof)
        if stopped:
            payload["rollback_checkpoint"] = "cold_backup_verified"
            payload["rollback_available"] = True
            manager._save(payload)
        manager._progress(
            payload,
            "schema",
            "Qualifying native SQLite and three isolated PostgreSQL schemas.",
            20,
        )
        _require_fresh_targets(postgres, stages)
        for role, database in stages.items():
            _create_stage(postgres, database)
            record = _catalog(postgres, {role: database})["databases"][role]
            if not record["exists"] or not record["owned"]:
                raise core.ArrPostgresMigrationError(
                    "A staging database could not be bound to this job."
                )
            created_stages[database] = record["database_oid"]
            payload["staging_databases"] = copy.deepcopy(created_stages)
            manager._save(payload)
        with tempfile.TemporaryDirectory(prefix="dumb-chaptarr-schema-") as temporary:
            catalog = validation.bootstrap_schemas(
                instance,
                postgres,
                stages,
                Path(temporary),
                owner_uid=config_manager.config.get("puid", os.geteuid()),
                owner_gid=config_manager.config.get("pgid", os.getegid()),
            )
            imports = {}
            contracts = {}
            import_sources = {}
            normalization_directory = directory / "normalized-imports"
            core._ensure_private_child_directory(directory, normalization_directory)
            # /config may belong to the managed app UID. Keep disposable import
            # copies in a separate controller-only directory, never in the native
            # helper's work tree. Recovery snapshots and reports stay persistent.
            scratch = tempfile.TemporaryDirectory(prefix="dumb-chaptarr-import-")
            for role, database in stages.items():
                selected = role in snapshots and (
                    role != "log" or payload.get("include_logs")
                )
                source = (
                    snapshots[role]
                    if selected
                    else directory / ("canonical-" + role + ".db")
                )
                if not selected:
                    core._backup_sqlite(
                        Path(catalog["sqlite_paths"][role]),
                        source,
                        require_direct_source=True,
                    )
                contract = validation.validate_import_contract(
                    source,
                    catalog["sqlite_paths"][role],
                    postgres,
                    database,
                    normalized_destination=Path(scratch.name) / (role + "-import.db"),
                )
                normalization = contract.get("normalization") or {}
                source = Path(contract.get("import_source") or source)
                import_sources[role] = source
                if normalization:
                    core._atomic_json(
                        normalization_directory / (role + "-normalization.json"),
                        {
                            "policy": NORMALIZATION_POLICY,
                            "original_snapshot": (
                                snapshots[role].name
                                if selected
                                else "canonical-" + role + ".db"
                            ),
                            **{
                                key: value
                                for key, value in normalization.items()
                                if key != "path"
                            },
                        },
                    )
                for entry in normalization.get("normalizations", []):
                    manager._progress(
                        payload,
                        "normalization",
                        f"Quarantined {entry['count']} orphan rows from {entry['table']} "
                        "in the import copy; the original SQLite snapshot is preserved.",
                        30,
                        **entry,
                    )
                imported = core.import_sqlite_to_postgres(
                    source,
                    postgres,
                    database,
                    excluded_tables=set(contract["excluded_tables"]),
                    service_key="chaptarr",
                )
                imported.update(
                    validation.validate_import_result(
                        source, postgres, database, contract["excluded_tables"]
                    )
                )
                imported["source_selected"] = selected
                imported["normalizations"] = normalization.get(
                    "normalizations", []
                ) + imported.get("normalizations", [])
                imported["original_row_counts"] = normalization.get(
                    "original_row_counts", {}
                )
                imported["source_unchanged"] = normalization.get(
                    "source_unchanged", True
                )
                imports[role] = imported
                contracts[role] = {
                    "source": contract["source_contract"]["fingerprint"],
                    "target": contract["target_contract"]["fingerprint"],
                    "excluded_tables": contract["excluded_tables"],
                }
            if validation.runtime_identity(instance) != catalog["runtime"]:
                raise core.ArrPostgresMigrationError(
                    "Chaptarr runtime changed during import."
                )
        result = {
            "validated": True,
            "binding": copy.deepcopy(payload["binding"]),
            "imports": imports,
            "normalization_policy": NORMALIZATION_POLICY,
            "normalizations": [
                entry
                for imported in imports.values()
                for entry in imported.get("normalizations", [])
            ],
            "contracts": contracts,
            "runtime": catalog["runtime"],
            "mode": payload["mode"],
            "cutover_performed": False,
            "sqlite_backups": {key: str(path) for key, path in snapshots.items()},
        }
        if payload["mode"] == "cutover":
            if (
                _launch_binding(instance, config_manager.get("postgres", {}) or {})
                != payload["binding"]["launch_config_fingerprint"]
                or _managed_identity(config_manager)
                != payload["binding"]["managed_identity"]
            ):
                raise core.ArrPostgresMigrationError(
                    "Chaptarr launch/database configuration changed while staging; cutover was refused."
                )
            _require_fresh_targets(
                postgres, names, current["postgres"]["physical_identity"]
            )
            manager._progress(
                payload,
                "cutover",
                "Publishing validated copies to fresh destinations.",
                85,
            )
            for role, database in names.items():
                _create_final(postgres, stages[role], database)
                payload["created_postgres_targets"] = _catalog(postgres, names)
                manager._save(payload)
                # Clone validation includes the PostgreSQL-only foreign keys.
                validation.validate_import_result(
                    import_sources[role],
                    postgres,
                    database,
                    contracts[role]["excluded_tables"],
                )
                if (
                    validation.postgres_contract(postgres, database)["fingerprint"]
                    != contracts[role]["target"]
                ):
                    raise core.ArrPostgresMigrationError(
                        "A published Chaptarr database schema differs from its validated stage."
                    )
            final_identity = _catalog(postgres, names)
            proposed_instance = copy.deepcopy(instance)
            proposed_instance.update(
                postgres_enabled=True,
                **{
                    "postgres_" + role + "_db": database
                    for role, database in names.items()
                },
            )
            proposed_instance["env"] = chaptarr_postgres_environment(
                proposed_instance,
                postgres,
                databases=names,
                enabled=True,
                override_native=True,
            )
            payload["pending_cutover_launch_fingerprint"] = _launch_binding(
                proposed_instance, postgres
            )
            payload["configuration_switch_started"] = True
            manager._save(payload)
            switched = True
            instance.clear()
            instance.update(proposed_instance)
            config_manager.save_config(name)
            # Register final names only after CREATE/validation, avoiding the
            # controller's background database initializer racing publication.
            core._set_database_entries(config_manager, list(names.values()))
            payload["launch_attempted"] = True
            manager._save(payload)
            core._start_process(process_handler, name, instance)
            _wait_health(instance, "postgresql")
            if _catalog(postgres, names) != final_identity:
                raise core.ArrPostgresMigrationError(
                    "Chaptarr target identity changed during startup."
                )
            # Startup legitimately advances task/log/cache rows and local queue
            # handoffs. Exact content was checked on EVERY clone before startup.
            for role, database in names.items():
                if (
                    validation.postgres_contract(postgres, database)["fingerprint"]
                    != contracts[role]["target"]
                ):
                    raise core.ArrPostgresMigrationError(
                        "Chaptarr native schema or migration ledger changed during cutover startup."
                    )
            result.update(
                cutover_performed=True,
                application_health_verified=True,
                postgres_databases=list(names.values()),
                postgres_physical_identity=final_identity,
            )
            payload["cutover_launch_fingerprint"] = _launch_binding(instance, postgres)
            payload["rollback_available"] = True
        payload.update(status="completed", result=result, finished_at=int(time.time()))
        manager._progress(
            payload,
            "completed",
            (
                "Chaptarr PostgreSQL cutover completed."
                if switched
                else "Rehearsal validated all three stores; the original service was unchanged."
            ),
            100,
        )
    except Exception as error:
        restored = False
        if payload.get("launch_attempted"):
            # Startup owns new queue/cache/task writes. A MIGRATE confirmation
            # never authorizes silently rewinding those writes on a later error.
            try:
                validation.stop_service(process_handler, name, instance, required=False)
            except Exception:
                logger.error(
                    "Chaptarr's post-launch process/listener could not be safely quiesced; explicit recovery is required."
                )
        elif stopped:
            try:
                if not switched:
                    _verify_sources_unchanged(
                        instance, paths, payload["binding"]["source_path_fingerprint"]
                    )
                    if (
                        validation.runtime_identity(instance)
                        != payload["binding"]["runtime"]
                        or _managed_identity(config_manager)
                        != payload["binding"]["managed_identity"]
                    ):
                        raise core.ArrPostgresMigrationError(
                            "Source runtime or managed identity changed; resumption requires review."
                        )
                    if (
                        _launch_binding(
                            instance, config_manager.get("postgres", {}) or {}
                        )
                        != payload["binding"]["launch_config_fingerprint"]
                    ):
                        raise core.ArrPostgresMigrationError(
                            "Source launch configuration changed; restarting it requires review."
                        )
                    # Isolated schema/import work never opens the original
                    # queue or rewrites native settings. A foreign destination
                    # CREATE race must not prevent resuming untouched SQLite.
                    core._start_process(process_handler, name, original)
                    _wait_health(original, "sqlite")
                elif payload.get("rollback_checkpoint") == "cold_backup_verified":
                    restore_chaptarr_sqlite(
                        manager,
                        payload,
                        config_manager,
                        process_handler,
                        "chaptarr",
                        None,
                        instance,
                        paths,
                        (
                            directory / "config.xml"
                            if (directory / "config.xml").is_file()
                            else None
                        ),
                        postgres,
                        True,
                        api_state=api_state,
                        original_postgres_config=original_postgres,
                    )
                else:
                    # No original files or configuration changed before the cold
                    # checkpoint; restart the original instance, not a partial backup.
                    core._start_process(process_handler, name, original)
                    _wait_health(original, "sqlite")
                restored = True
            except Exception:
                logger.error(
                    "Chaptarr migration recovery requires operator review; private backups were retained."
                )
        payload.update(
            status="failed_rolled_back" if restored else "failed",
            finished_at=int(time.time()),
            error={
                "message": (
                    str(error)
                    if isinstance(
                        error,
                        (
                            core.ArrPostgresMigrationError,
                            validation.ChaptarrMigrationValidationError,
                            ChaptarrPostgresError,
                        ),
                    )
                    else "Chaptarr migration could not complete; private recovery evidence and PostgreSQL copies were retained."
                )
            },
            rollback_available=bool(
                stopped
                and not restored
                and payload.get("rollback_checkpoint") == "cold_backup_verified"
            ),
            rollback={
                "restored": restored,
                "service_unchanged": restored and not switched,
                "postgres_copies_retained": True,
            },
        )
        manager._progress(
            payload,
            "failed",
            (
                "Migration failed; SQLite was restored."
                if restored
                else (
                    "PostgreSQL startup was attempted. The service was held for explicit recovery; guarded rollback discards later database and local queue writes. PostgreSQL copies were retained."
                    if payload.get("launch_attempted")
                    else "Migration failed; no PostgreSQL destination was deleted. Review retained recovery evidence."
                )
            ),
            100,
        )
    finally:
        if scratch is not None:
            try:
                scratch.cleanup()
            except OSError:
                logger.warning("Chaptarr private import scratch cleanup failed.")
        for database, oid in created_stages.items():
            try:
                _drop_owned_stage(
                    postgres,
                    database,
                    oid,
                    payload["preflight"]["postgres"]["physical_identity"][
                        "system_identifier"
                    ],
                )
            except Exception:
                logger.warning(
                    "A Chaptarr staging database was retained because safe cleanup could not be verified."
                )
        try:
            manager._save(payload)
        finally:
            with manager._lock:
                manager._active_processes.discard(name)
            manager._last_progress_write.pop(job_id, None)


def _restore_snapshot(source, destination, contract, *, before_publish=None):
    """Publish a verified cold file without a root SQLite RW open in service state.

    The stopped store's preimage is backed up before this helper is called.
    Recovery deliberately replaces its inode, retains service ownership and
    removes only the old, checked SQLite sidecars. The private staging directory
    protects the candidate even when the parent is owned by an unprivileged UID.
    """
    error = _core().ArrPostgresMigrationError
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open(destination.parent.resolve(), flags)
    stage_name = ".dumb-chaptarr-sqlite-" + secrets.token_hex(16)
    stage = None
    original_fd = None
    candidate = "snapshot.db"
    stage_identity = None

    def identity(info):
        return [info.st_dev, info.st_ino]

    def destination_matches(info):
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and identity(info) == contract["physical_identity"]
            and [info.st_uid, info.st_gid] == contract["owner"]
        )

    def sidecar_identity(info):
        return [
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_nlink,
            info.st_uid,
            info.st_gid,
        ]

    def sidecars():
        found = {}
        for suffix in ("-wal", "-shm", "-journal"):
            name = destination.name + suffix
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                found[name] = None
                continue
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid not in {contract["owner"][0], os.geteuid()}
            ):
                raise error("A Chaptarr SQLite recovery sidecar is unsafe.")
            found[name] = sidecar_identity(info)
        return found

    try:
        if identity(os.fstat(parent)) != contract["parent_identity"]:
            raise error("The Chaptarr SQLite recovery directory changed.")
        # Pin the authorized inode so unlink/recreation cannot reuse its number
        # while the snapshot is copied into the private candidate directory.
        original_fd = os.open(
            destination.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent
        )
        original = os.fstat(original_fd)
        if not destination_matches(original):
            raise error("A Chaptarr SQLite recovery destination changed or is unsafe.")
        previous_sidecars = sidecars()
        os.mkdir(stage_name, mode=0o700, dir_fd=parent)
        stage = os.open(stage_name, flags, dir_fd=parent)
        stage_info = os.fstat(stage)
        stage_identity = identity(stage_info)
        if (
            stage_info.st_uid != os.geteuid()
            or stat.S_IMODE(stage_info.st_mode) != 0o700
        ):
            raise error("The Chaptarr SQLite recovery staging directory is unsafe.")
        digest = hashlib.sha256()
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            source_info = os.fstat(source_fd)
            if not stat.S_ISREG(source_info.st_mode) or source_info.st_nlink != 1:
                raise error("A Chaptarr SQLite recovery snapshot is unsafe.")
            with os.fdopen(
                os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=stage,
                ),
                "wb",
            ) as output:
                while block := os.read(source_fd, 1024 * 1024):
                    digest.update(block)
                    output.write(block)
                if digest.hexdigest() != contract["sha256"]:
                    raise error("A Chaptarr SQLite recovery snapshot changed.")
                output.flush()
                if tuple(contract["owner"]) != (os.geteuid(), os.getegid()):
                    os.fchown(output.fileno(), *contract["owner"])
                os.fsync(output.fileno())
        finally:
            os.close(source_fd)
        current = os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
        if (
            not destination_matches(current)
            or not destination_matches(os.fstat(original_fd))
            or sidecars() != previous_sidecars
        ):
            raise error("Chaptarr SQLite state changed during recovery.")
        candidate_identity = identity(
            os.stat(candidate, dir_fd=stage, follow_symlinks=False)
        )
        if before_publish is not None:
            # Persist both possible outcomes before the atomic rename. A crash
            # may leave either the old source or this controller-created inode.
            before_publish(candidate_identity)
        os.replace(candidate, destination.name, src_dir_fd=stage, dst_dir_fd=parent)
        for name, expected in previous_sidecars.items():
            if expected is not None:
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if sidecar_identity(current) != expected:
                    raise error("A Chaptarr SQLite sidecar changed during recovery.")
                os.unlink(name, dir_fd=parent)
        os.fsync(parent)
    finally:
        if original_fd is not None:
            os.close(original_fd)
        if stage is not None:
            try:
                os.unlink(candidate, dir_fd=stage)
            except FileNotFoundError:
                pass
            finally:
                os.close(stage)
        if stage_identity is not None:
            try:
                current = os.stat(stage_name, dir_fd=parent, follow_symlinks=False)
                if identity(current) == stage_identity:
                    os.rmdir(stage_name, dir_fd=parent)
            except FileNotFoundError:
                pass
        os.close(parent)


def _source_identity_matches(proof, label, identity):
    return identity == proof["source_identities"][label] or identity in proof.get(
        "restore_publications", {}
    ).get(label, [])


def _restore_native_xml(source, target, directory, proof, *, verify_only=False):
    """Restore secrets through held descriptors without claiming a service directory."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open(target.parent.resolve(), flags)
    temporary = ".dumb-chaptarr-restore-" + secrets.token_hex(16)
    descriptor = original = None
    stage = None
    stage_identity = None
    try:
        parent_info = os.fstat(parent)
        if [parent_info.st_dev, parent_info.st_ino] != proof["native_parent_identity"]:
            raise _core().ArrPostgresMigrationError(
                "Chaptarr native configuration directory changed."
            )
        original = os.open(
            target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent
        )
        info = os.fstat(original)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or [info.st_uid, info.st_gid] != proof["native_owner"]
            or info.st_size > 1024**2
        ):
            raise _core().ArrPostgresMigrationError(
                "Chaptarr native XML ownership or file identity is unsafe."
            )
        preimage = directory / (
            "native-before-rollback-" + str(time.time_ns()) + ".xml"
        )
        with os.fdopen(
            os.open(
                preimage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            ),
            "wb",
        ) as output:
            current = os.read(original, 1024**2 + 1)
            if len(current) > 1024**2:
                raise _core().ArrPostgresMigrationError(
                    "Native XML exceeds its recovery limit."
                )
            output.write(current)
            output.flush()
            os.fsync(output.fileno())
        if verify_only:
            return
        content = source.read_bytes()
        if len(content) > 1024**2:
            raise _core().ArrPostgresMigrationError(
                "Native XML backup exceeds its recovery limit."
            )
        os.mkdir(temporary, mode=0o700, dir_fd=parent)
        stage = os.open(temporary, flags, dir_fd=parent)
        stage_info = os.fstat(stage)
        stage_identity = (stage_info.st_dev, stage_info.st_ino)
        if (
            stage_info.st_uid != os.geteuid()
            or stat.S_IMODE(stage_info.st_mode) != 0o700
        ):
            raise _core().ArrPostgresMigrationError(
                "Chaptarr native XML recovery staging is unsafe."
            )
        descriptor = os.open(
            "config.xml",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=stage,
        )
        if tuple(proof["native_owner"]) != (os.geteuid(), os.getegid()):
            os.fchown(descriptor, *proof["native_owner"])
        with os.fdopen(descriptor, "wb") as output:
            descriptor = None
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        bound = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
        held = os.fstat(original)
        if any(
            not stat.S_ISREG(current.st_mode)
            or current.st_nlink != 1
            or [current.st_uid, current.st_gid] != proof["native_owner"]
            or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
            for current in (bound, held)
        ):
            raise _core().ArrPostgresMigrationError(
                "Chaptarr native XML changed during recovery."
            )
        os.replace("config.xml", target.name, src_dir_fd=stage, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if original is not None:
            os.close(original)
        if stage is not None:
            try:
                os.unlink("config.xml", dir_fd=stage)
            except FileNotFoundError:
                pass
            finally:
                os.close(stage)
        if stage_identity is not None:
            try:
                current = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == stage_identity:
                    os.rmdir(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
        os.close(parent)


def restore_chaptarr_sqlite(
    manager,
    payload,
    config_manager,
    process_handler,
    key,
    instance_name,
    instance,
    paths,
    config_backup,
    postgres_config,
    was_running,
    *,
    sqlite_backups=None,
    binding=None,
    api_state=None,
    original_postgres_config=None,
    rollback_state=None,
):
    del key, instance_name, config_backup, sqlite_backups, binding
    core = _core()
    directory, proof = _proof(manager, payload)
    saved = json.loads((directory / "dumb_config.json").read_text())
    original = saved.get("chaptarr")
    if not isinstance(original, dict) or _paths(original) != {
        key: Path(value) for key, value in proof["paths"].items()
    }:
        raise core.ArrPostgresMigrationError(
            "Chaptarr's saved source scope does not match recovery evidence."
        )
    if (
        validation.runtime_identity(instance)["fingerprint"]
        != payload["binding"]["runtime"]["fingerprint"]
    ):
        raise core.ArrPostgresMigrationError(
            "Chaptarr runtime changed after the cold snapshot; guarded rollback was refused."
        )
    current_paths = _paths(instance)
    if current_paths != {key: Path(value) for key, value in proof["paths"].items()}:
        raise core.ArrPostgresMigrationError(
            "Chaptarr source paths changed after migration."
        )
    _validate_recovery_selection(payload, config_manager, instance, proof)
    for label in proof["source_identities"]:
        identity = validation.sqlite_contract(current_paths[label])["physical_identity"]
        if not _source_identity_matches(proof, label, identity):
            raise core.ArrPostgresMigrationError(
                "A Chaptarr source file was replaced after migration; recovery was refused."
            )
    validation.stop_service(
        process_handler, payload["process_name"], instance, required=False
    )
    _restore_native_xml(
        directory / "config.xml",
        current_paths["config_xml"],
        directory,
        proof,
        verify_only=True,
    )
    for label, filename in proof["snapshots"].items():
        recovery = directory / (
            "before-rollback-" + label + "-" + str(time.time_ns()) + ".db"
        )
        core._backup_sqlite(current_paths[label], recovery, require_direct_source=True)
    if rollback_state is not None:
        rollback_state["mutation_started"] = True
    for label, filename in proof["snapshots"].items():
        current_identity = validation.sqlite_contract(current_paths[label])[
            "physical_identity"
        ]
        if not _source_identity_matches(proof, label, current_identity):
            raise core.ArrPostgresMigrationError(
                "A Chaptarr source changed while guarded rollback was running."
            )

        def record_publication(identity):
            receipts = proof.setdefault("restore_publications", {}).setdefault(
                label, []
            )
            if len(receipts) >= 64:
                raise core.ArrPostgresMigrationError(
                    "Chaptarr recovery retry limit reached; preserve its checkpoint for manual review."
                )
            receipts.append(identity)
            core._atomic_json(directory / _PROOF, proof)

        _restore_snapshot(
            directory / filename,
            current_paths[label],
            {
                "sha256": proof["backup_hashes"][filename],
                "physical_identity": current_identity,
                "parent_identity": proof["native_parent_identity"],
                "owner": proof["native_owner"],
            },
            before_publish=record_publication,
        )
    native = current_paths["config_xml"]
    if "config.xml" in proof["backup_hashes"]:
        _restore_native_xml(directory / "config.xml", native, directory, proof)
    elif native.exists():
        raise core.ArrPostgresMigrationError(
            "Native XML was created after the checkpoint; preserve it for explicit recovery."
        )
    instance.clear()
    instance.update(copy.deepcopy(original))
    config_manager.save_config(payload["process_name"])
    core._restore_database_entries(
        config_manager,
        list(proof["databases"].values()),
        (
            original_postgres_config
            if original_postgres_config is not None
            else saved.get("postgres", {})
        ),
    )
    if was_running:
        core._start_process(process_handler, payload["process_name"], instance)
        _wait_health(instance, "sqlite")
    return {
        "restored_config": str(native),
        "sqlite_preserved": True,
        "local_staging_restored": True,
        "service_restarted": bool(was_running),
        "postgres_copies_retained": True,
        "warning": "Post-cutover database, native configuration and local staging queue writes are not copied back.",
    }


def reserve_chaptarr_rollback(manager, payload, config_manager, api_state):
    core = _core()
    if (
        payload.get("service_key") != "chaptarr"
        or payload.get("mode") != "cutover"
        or payload.get("rollback_available") is not True
        or payload.get("rollback_checkpoint") != "cold_backup_verified"
        or payload.get("status")
        not in {"completed", "failed", "interrupted", "rollback_failed"}
    ):
        raise core.ArrPostgresMigrationError(
            "This Chaptarr job has no unused guarded cold rollback."
        )
    name = payload["process_name"]
    if name in manager._active_processes:
        raise core.ArrPostgresMigrationError(
            "A Chaptarr migration or rollback is already active."
        )
    instance = _instance(config_manager, name)
    directory, proof = _proof(manager, payload)
    if _paths(instance) != {key: Path(value) for key, value in proof["paths"].items()}:
        raise core.ArrPostgresMigrationError("Chaptarr recovery paths changed.")
    if (
        validation.runtime_identity(instance)["fingerprint"]
        != payload["binding"]["runtime"]["fingerprint"]
    ):
        raise core.ArrPostgresMigrationError(
            "Chaptarr runtime changed; restore the selected source before guarded rollback."
        )
    for label in proof["source_identities"]:
        if not _source_identity_matches(
            proof,
            label,
            validation.sqlite_contract(_paths(instance)[label])["physical_identity"],
        ):
            raise core.ArrPostgresMigrationError(
                "A Chaptarr source store appeared, disappeared or was replaced after its checkpoint."
            )
    _validate_recovery_selection(payload, config_manager, instance, proof)
    saved = json.loads((directory / "dumb_config.json").read_text())
    payload.update(
        status="rolling_back", worker_pid=os.getpid(), worker_id=manager._worker_id
    )
    manager._save(payload)
    manager._active_processes.add(name)
    return {
        "payload": payload,
        "process_name": name,
        "key": "chaptarr",
        "instance_name": None,
        "instance": instance,
        "paths": _paths(instance),
        "config_backup": (
            directory / "config.xml" if (directory / "config.xml").is_file() else None
        ),
        "original_postgres_config": saved.get("postgres", {}),
        "was_running": (
            api_state.get_status(name) == "running"
            if api_state
            else proof["was_running"]
        ),
        "sqlite_backups": {
            label: directory / filename
            for label, filename in proof["snapshots"].items()
        },
    }


def _validate_recovery_selection(payload, config_manager, instance, proof):
    if _managed_identity(config_manager) != payload["binding"]["managed_identity"]:
        raise _core().ArrPostgresMigrationError(
            "Chaptarr managed identity changed after migration."
        )
    postgres = config_manager.get("postgres", {}) or {}
    expected = (
        (payload.get("result") or {}).get("postgres_physical_identity")
        or payload.get("created_postgres_targets")
        or payload["preflight"]["postgres"]["physical_identity"]
    )
    if _catalog(postgres, proof["databases"]) != expected:
        raise _core().ArrPostgresMigrationError(
            "Chaptarr PostgreSQL physical targets changed after cutover."
        )
    allowed = {
        payload["binding"]["launch_config_fingerprint"],
        payload.get("pending_cutover_launch_fingerprint"),
        payload.get("cutover_launch_fingerprint"),
    }
    if payload.get("status") == "completed":
        allowed = {payload.get("cutover_launch_fingerprint")}
    if _launch_binding(instance, postgres) not in allowed:
        raise _core().ArrPostgresMigrationError(
            "Chaptarr launch/database configuration changed after migration; recovery scope must be reviewed."
        )
