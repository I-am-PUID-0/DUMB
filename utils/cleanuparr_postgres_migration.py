"""Rehearsed native Cleanuparr migration using disposable SQLite import copies.

The upstream command upgrades its SQLite sources and may clean target schemas
on error. It is therefore never pointed at live files or an existing database.
All three stores are mandatory. Original files and PostgreSQL copies survive
cutover; rollback requires their exact retained identities and bytes.
"""

from __future__ import annotations

import copy
from datetime import datetime
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time
import traceback
import uuid

from psycopg2 import sql
import requests

from utils.cleanuparr_postgres import (
    SQLITE_FILES,
    POSTGRES_SCHEMAS,
    apply_cleanuparr_postgres_selection,
    cleanuparr_database_selection,
    cleanuparr_postgres_database,
    cleanuparr_sqlite_paths,
    read_cleanuparr_native_config,
    write_cleanuparr_native_config,
    _managed_values,
)

_CONTRACT = "cleanuparr-native-three-schema-v1"
_PROOF = "cleanuparr-recovery.json"
_LEDGERS = {
    "__efmigrationshistory",
    "__efmigrationslock",
    "__ef_migrations_history",
    "__ef_migrations_lock",
}


def _core():
    from utils import arr_postgres_migration

    return arr_postgres_migration


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _digest(path):
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _core().PostgresMigrationError(
                "A Cleanuparr source or recovery file is linked or unsafe."
            )
        result = hashlib.sha256()
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                result.update(block)
        return result.hexdigest()
    finally:
        os.close(descriptor)


def _instance(config_manager, name):
    key, instance_name, instance = _core()._resolve_instance(config_manager, name)
    if key != "cleanuparr" or instance_name is None:
        raise _core().PostgresMigrationError(
            "Select one configured Cleanuparr instance."
        )
    return instance_name, instance


def _runtime(instance, config_manager):
    from utils.cleanuparr_installer import (
        cleanuparr_runtime_ready,
        remember_cleanuparr_runtime,
    )
    from utils.runtime_install_state import RuntimeInstallState

    root = Path(instance.get("runtime_dir") or "/opt/cleanuparr/default")
    if not cleanuparr_runtime_ready(root):
        raise _core().PostgresMigrationError(
            "A source-identified controller-owned Cleanuparr runtime is required."
        )
    if not remember_cleanuparr_runtime(
        instance, install_state=RuntimeInstallState(config_manager.file_path)
    ):
        raise _core().PostgresMigrationError(
            "Cleanuparr migration requires an accepted full-payload runtime receipt; reinstall the selected native runtime first."
        )
    marker = json.loads((root / ".dumb-cleanuparr.json").read_text())
    _native_migration_contract(root)
    binary = root / "Cleanuparr"
    if not _core()._is_regular_file_without_symlink(binary) or not os.access(
        binary, os.X_OK
    ):
        raise _core().PostgresMigrationError(
            "The installed Cleanuparr executable is unavailable."
        )
    return {
        "path": str(root),
        "binary_sha256": _digest(binary),
        "source_commit": marker["commit_sha"],
        "version": marker.get("version"),
        "manifest_sha256": _digest(root / ".dumb-cleanuparr.json"),
    }


def _native_migration_contract(runtime):
    """Never send an unsupported CLI argument that could start a web server."""
    source = Path(runtime) / "source" / "code" / "backend" / "Cleanuparr.Api"
    command = source / "Commands" / "MigrateToPostgresCommand.cs"
    program = source / "Program.cs"
    if not all(
        _core()._is_regular_file_without_symlink(path)
        and path.stat().st_size <= 1024 * 1024
        for path in (command, program)
    ):
        raise _core().PostgresMigrationError(
            "This installed Cleanuparr source does not qualify the native PostgreSQL migration command."
        )
    command_text, program_text = command.read_text(), program.read_text()
    match = program_text.find("MigrateToPostgresCommand.Matches(args)")
    execute = program_text.find("MigrateToPostgresCommand.RunAsync(args)")
    server = program_text.find("WebApplication.CreateBuilder(args)")
    if (
        'Name = "migrate-to-postgres"' not in command_text
        or not 0 <= match < execute < server
    ):
        raise _core().PostgresMigrationError(
            "The installed native migration CLI contract is unsupported; no helper was executed."
        )


def _paths(instance):
    result = {
        key: Path(value) for key, value in cleanuparr_sqlite_paths(instance).items()
    }
    result["config_xml"] = result["main"].parent / "cleanuparr.json"
    result["config_dir"] = result["main"].parent
    return result


def _schema(path):
    _core()._direct_file_identity(path)
    connection = sqlite3.connect(
        path.absolute().as_uri() + "?mode=ro", uri=True, timeout=10
    )
    try:
        rows = connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
        ledger = []
        for (table,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ):
            if table.casefold() in _LEDGERS:
                escaped = table.replace('"', '""')
                ledger.extend(
                    connection.execute(
                        f'SELECT * FROM "{escaped}" ORDER BY 1'
                    ).fetchall()
                )
        return {"schema": _hash(rows), "ledger": _hash(ledger)}
    finally:
        connection.close()


def _source_binding(instance):
    paths = _paths(instance)
    return {
        key: {
            "path": str(paths[key].absolute()),
            "identity": list(_core()._direct_file_identity(paths[key])),
            **_schema(paths[key]),
        }
        for key in SQLITE_FILES
    }


def _native_files(instance):
    """Inventory native authentication keys without following service-writable links."""
    root = _paths(instance)["config_dir"]
    native = root / "cleanuparr.json"
    result = [native] if os.path.lexists(native) else []
    jwt = root / "jwt-key.bin"
    if os.path.lexists(jwt):
        result.append(jwt)
    keys = root / "DataProtection-Keys"
    if os.path.lexists(keys):
        info = keys.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise _core().PostgresMigrationError(
                "Cleanuparr's key directory must be a direct directory."
            )
        children = sorted(keys.iterdir())
        if len(children) > 1024:
            raise _core().PostgresMigrationError(
                "Cleanuparr's key inventory exceeds the bounded migration scope."
            )
        result.extend(children)
    for path in result:
        if (
            not _core()._is_regular_file_without_symlink(path)
            or path.stat().st_size > 1024 * 1024
        ):
            raise _core().PostgresMigrationError(
                "Cleanuparr native configuration and key files must be bounded direct files."
            )
    return result


def _launch_binding(instance, postgres):
    return _hash(
        {
            "instance": instance,
            "postgres": {
                key: postgres.get(key)
                for key in ("host", "port", "user", "password", "config_dir")
            },
            "native": {str(path): _digest(path) for path in _native_files(instance)},
        }
    )


def _catalog(postgres, names):
    connection = _core()._pg_connect(postgres, "postgres")
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT system_identifier::text FROM pg_control_system()")
            cluster = str(cursor.fetchone()[0])
            databases = {}
            for name in names:
                cursor.execute(
                    "SELECT oid::text,datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user) FROM pg_database WHERE datname=%s",
                    [name],
                )
                row = cursor.fetchone()
                databases[name] = {
                    "exists": row is not None,
                    "oid": str(row[0]) if row else None,
                    "owned": bool(row and row[1]),
                }
            return {"cluster": cluster, "databases": databases}
    finally:
        connection.close()


def _create_database(postgres, name, template=None):
    connection = _core()._pg_connect(postgres, "postgres")
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            if template:
                command = sql.SQL(
                    "CREATE DATABASE {} WITH TEMPLATE {} OWNER {}"
                ).format(
                    sql.Identifier(name),
                    sql.Identifier(template),
                    sql.Identifier(postgres.get("user") or "DUMB"),
                )
            else:
                command = sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(name), sql.Identifier(postgres.get("user") or "DUMB")
                )
            cursor.execute(command)
    finally:
        connection.close()


def _listener(instance):
    try:
        with socket.create_connection(
            ("127.0.0.1", int(instance.get("port") or 11011)), timeout=1
        ):
            return True
    except OSError:
        return False


def _stop(process_handler, name, instance, required=True):
    identity = _core()._tracked_process_identity(
        process_handler, name, required=required
    )
    if identity:
        _core()._stop_exact_tracked_process(
            process_handler,
            name,
            *identity,
            failure_message="Cleanuparr's process group did not stop; no cold snapshot was authorized.",
        )
    if _listener(instance):
        raise _core().PostgresMigrationError(
            "Cleanuparr still has an active listener; no cold operation was authorized."
        )


def build_cleanuparr_preflight(config_manager, process_name, api_state=None, root=None):
    core = _core()
    instance_name, instance = _instance(config_manager, process_name)
    postgres = config_manager.get("postgres") or {}
    paths = _paths(instance)
    checks = []

    def check(key, ok, message):
        checks.append(
            {"id": key, "status": "pass" if ok else "fail", "message": message}
        )

    check(
        "service_enabled",
        instance.get("enabled") is True,
        "The selected Cleanuparr instance must be enabled.",
    )
    source, runtime, target, native, database = None, None, None, None, None
    stores = {}
    try:
        native = _launch_binding(instance, postgres)
        check(
            "native_configuration",
            True,
            "Native configuration and authentication key files are bounded direct files.",
        )
    except (OSError, ValueError, RuntimeError):
        check(
            "native_configuration",
            False,
            "Initialized native configuration and safe authentication key files are required.",
        )
    try:
        source = _source_binding(instance)
        for key in SQLITE_FILES:
            size = paths[key].stat().st_size
            stores[key] = {
                "path": str(paths[key]),
                "exists": True,
                "bytes": size,
                "display_size": core._format_bytes(size),
                "schema_fingerprint": source[key]["schema"],
            }
        check(
            "sqlite_stores",
            True,
            "Data, events and users SQLite stores are all present and source-bound.",
        )
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        check(
            "sqlite_stores",
            False,
            "All three initialized, direct SQLite stores are required.",
        )
    try:
        runtime = _runtime(instance, config_manager)
        check("runtime", True, "The exact installed native runtime is identified.")
    except (OSError, ValueError, RuntimeError):
        check(
            "runtime",
            False,
            "A controller-owned, complete installed native runtime is required.",
        )
    try:
        selection = cleanuparr_database_selection(instance, postgres)
        check(
            "sqlite_mode",
            selection["provider"] == "sqlite" and not selection["managed"],
            "Migration starts from SQLite; existing PostgreSQL selections are preserved.",
        )
        _managed_values(instance, postgres)
        database = cleanuparr_postgres_database(instance)
        target = _catalog(postgres, [database])
        check(
            "fresh_target",
            not target["databases"][database]["exists"],
            "The final PostgreSQL database must be absent; existing databases are never overwritten.",
        )
        role = core._postgres_role_summary(postgres)
        check(
            "postgres_role",
            role["superuser"] and role["createdb"],
            "Managed PostgreSQL privileges must support isolated native migration and fresh database publication.",
        )
        from utils.service_backup_postgres import (
            _entries,
            _specifications,
            _unqualified_local_names,
            ServicePostgresError,
        )

        owners = []
        for other_key, other_name, other in _entries(config_manager.config):
            if (other_key, other_name) == ("cleanuparr", instance_name):
                continue
            try:
                candidates = [
                    item["database"]
                    for item in _specifications(
                        config_manager.config, other_key, other_name, other
                    )
                ]
            except ServicePostgresError:
                candidates = _unqualified_local_names(
                    config_manager.config, other_key, other_name, other
                )
            if database in candidates:
                owners.append((other_key, other_name))
        check(
            "exclusive_target",
            not owners,
            "The destination belongs exclusively to the selected Cleanuparr instance.",
        )
    except Exception:
        check(
            "postgres_selection",
            False,
            "The managed PostgreSQL endpoint, ownership or target identity could not be verified.",
        )
    running = api_state.get_status(process_name) == "running" if api_state else False
    backup_root = Path(root or core.DEFAULT_ROOT)
    probe = backup_root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    needed = max(sum(store["bytes"] for store in stores.values()) * 4, 1024**3)
    check(
        "backup_space",
        shutil.disk_usage(probe).free >= needed,
        "Local backup storage must have room for retained source snapshots and isolated import copies.",
    )
    failures = sum(row["status"] == "fail" for row in checks)
    binding = {
        "contract": _CONTRACT,
        "process_name": process_name,
        "service_key": "cleanuparr",
        "instance_name": instance_name,
        "runtime": runtime,
        "source": source,
        "launch_config_fingerprint": native,
        "postgres_target_fingerprint": _hash(target),
        "managed_identity": [
            config_manager.config.get("puid", os.geteuid()),
            config_manager.config.get("pgid", os.getegid()),
        ],
    }
    return {
        "process_name": process_name,
        "service_key": "cleanuparr",
        "instance_name": instance_name,
        "supported": True,
        "ready": failures == 0,
        "running": running,
        "postgres_enabled": instance.get("postgres_enabled") is True,
        "service_version": (runtime or {}).get("version"),
        "service_source_commit": (runtime or {}).get("source_commit"),
        "source_schema_fingerprint": _hash(source),
        "source_path_fingerprint": _hash(source),
        "launch_config_fingerprint": native,
        "binding": binding,
        "sqlite": stores,
        "postgres": {
            "enabled": bool(postgres.get("enabled")),
            "main_database": database,
            "schemas": list(POSTGRES_SCHEMAS),
            "target_fingerprint": _hash(target),
            "physical_identity": target,
        },
        "checks": checks,
        "failure_count": failures,
        "warning_count": 0,
        "confirmation_text": "MIGRATE " + process_name,
        "rehearsal_required": True,
        "supports_log_migration": False,
        "supports_events_migration": True,
        "supports_users_migration": True,
        "database_contract": _CONTRACT,
        "backup_root": str(backup_root),
        "migration_notice": "All three SQLite stores (data, events and users), native configuration and authentication keys are preserved. Rehearsal runs the installed upstream migrator only on isolated copies. Cutover requires one fresh PostgreSQL database with data/events/users schemas. Rollback retains PostgreSQL and returns to the unchanged cold SQLite checkpoint; later PostgreSQL writes are not copied back.",
    }


def _snapshot_sources(instance):
    result = {}
    for path in [
        *_native_files(instance),
        *[Path(value) for value in cleanuparr_sqlite_paths(instance).values()],
    ]:
        info = path.lstat()
        result[str(path)] = {
            "identity": [info.st_dev, info.st_ino],
            "owner": [info.st_uid, info.st_gid],
            "mode": stat.S_IMODE(info.st_mode),
            "hash": _digest(path),
        }
        if path.suffix == ".db":
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(str(path) + suffix)
                if os.path.lexists(sidecar):
                    side = sidecar.lstat()
                    result[str(sidecar)] = {
                        "identity": [side.st_dev, side.st_ino],
                        "owner": [side.st_uid, side.st_gid],
                        "mode": stat.S_IMODE(side.st_mode),
                        "hash": _digest(sidecar),
                    }
    return result


def _verify_retained(proof, instance, *, native_config_changed=False):
    current = _snapshot_sources(instance)
    expected = proof["retained_sources"]
    if native_config_changed:
        native_path = str(_paths(instance)["config_xml"])
        current.pop(native_path, None)
        expected = {key: value for key, value in expected.items() if key != native_path}
    if current != expected:
        raise _core().PostgresMigrationError(
            "Retained Cleanuparr source files or keys changed; no restoration was authorized."
        )


def _native_migrate(instance, postgres, database, snapshots, directory, identity):
    """Execute only the installed migrator, as the managed service identity."""
    uid, gid = identity
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in (uid, gid)
    ):
        raise _core().PostgresMigrationError(
            "Cleanuparr's managed process identity is invalid."
        )
    with tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-import-") as temporary:
        root = Path(temporary)
        root.chmod(0o711)
        copied = root / "config"
        copied.mkdir(mode=0o700)
        for key, source in snapshots.items():
            shutil.copyfile(source, copied / SQLITE_FILES[key])
        (copied / "cleanuparr.json").write_text("{}\n")
        for entry in [copied, *copied.iterdir()]:
            if os.geteuid() == 0:
                os.chown(entry, uid, gid)
            elif os.geteuid() != uid:
                raise _core().PostgresMigrationError(
                    "The migration cannot assume Cleanuparr's managed identity."
                )
            entry.chmod(0o700 if entry.is_dir() else 0o600)
        env = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "DOTNET_ROOT"}
        }
        env.update(
            _managed_values({**instance, "postgres_database": database}, postgres)
        )
        env.update(
            DOTNET_RUNNING_IN_CONTAINER="false",
            CLEANUPARR_CONFIG_PATH=str(copied),
            CLEANUPARR_LOGS_PATH=str(copied / "logs"),
            HOME=str(copied),
            DATABASE_PROVIDER="sqlite",
            BIND_ADDRESS="127.0.0.1",
            PORT="0",
            ASPNETCORE_ENVIRONMENT="Production",
        )
        runtime = Path(instance["runtime_dir"])
        options = (
            {"user": uid, "group": gid, "extra_groups": []} if os.geteuid() == 0 else {}
        )
        log = directory / "native-import.log"
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            child = subprocess.Popen(
                [str(runtime / "Cleanuparr"), "migrate-to-postgres"],
                cwd=runtime,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                **options,
            )
            try:
                result = child.wait(timeout=1800)
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
                    try:
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait(timeout=10)
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if result != 0:
            raise _core().PostgresMigrationError(
                "The native Cleanuparr migration failed; its private diagnostic log and original snapshots were retained."
            )
        return _validate_import(copied, postgres, database)


def _validate_import(directory, postgres, database):
    """Compare all model-table contents, keys and native identity sequences."""
    core = _core()
    connection = core._pg_connect(postgres, database)
    summary = {}
    try:
        with connection.cursor() as cursor:
            for role, schema in zip(SQLITE_FILES, POSTGRES_SCHEMAS):
                source = sqlite3.connect(
                    (directory / SQLITE_FILES[role]).as_uri() + "?mode=ro", uri=True
                )
                try:
                    tables = {
                        row[0]
                        for row in source.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        )
                        if row[0].casefold() not in _LEDGERS
                    }
                    cursor.execute(
                        "SELECT table_name FROM information_schema.tables WHERE table_schema=%s AND table_type='BASE TABLE'",
                        [schema],
                    )
                    target_tables = {
                        row[0]
                        for row in cursor.fetchall()
                        if row[0].casefold() not in _LEDGERS
                    }
                    if tables != target_tables:
                        raise core.PostgresMigrationError(
                            "Cleanuparr source and target model table inventories differ."
                        )
                    for table in sorted(tables):
                        cursor.execute(
                            "SELECT column_name,data_type,udt_schema,udt_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                            [schema, table],
                        )
                        columns = cursor.fetchall()
                        names, types = [row[0] for row in columns], [
                            row[1] for row in columns
                        ]
                        if any(
                            kind == "ARRAY"
                            and (namespace, udt) != ("pg_catalog", "_text")
                            for _, kind, namespace, udt in columns
                        ):
                            raise core.PostgresMigrationError(
                                "Unsupported Cleanuparr array column type."
                            )
                        escaped_table = table.replace('"', '""')
                        escaped_columns = ",".join(
                            '"' + value.replace('"', '""') + '"' for value in names
                        )
                        native_columns = {
                            row[1]
                            for row in source.execute(
                                f'PRAGMA table_info("{escaped_table}")'
                            )
                        }
                        if native_columns != set(names):
                            raise core.PostgresMigrationError(
                                "Cleanuparr source and target model columns differ."
                            )
                        rows = source.execute(
                            f'SELECT {escaped_columns} FROM "{escaped_table}"'
                        )

                        def normalized_rows():
                            for row in rows:
                                yield tuple(
                                    (_native_source_value(value, kind))
                                    for value, kind in zip(row, types)
                                )

                        expected = core._digest_rows(
                            normalized_rows(), types, source_values=True
                        )
                        cursor.execute(
                            sql.SQL("SELECT {} FROM {}.{}").format(
                                sql.SQL(",").join(map(sql.Identifier, names)),
                                sql.Identifier(schema),
                                sql.Identifier(table),
                            )
                        )
                        actual = core._digest_rows(cursor, types, source_values=False)
                        if expected != actual:
                            raise core.PostgresMigrationError(
                                f"Cleanuparr full table-content validation failed for {schema}.{table}; source snapshots remain unchanged."
                            )
                        summary[schema + "." + table] = actual
                    cursor.execute(
                        "SELECT column_name,table_name FROM information_schema.columns WHERE table_schema=%s AND (is_identity='YES' OR column_default LIKE 'nextval%%')",
                        [schema],
                    )
                    for column, table in cursor.fetchall():
                        qualified = sql.Identifier(schema, table).as_string(connection)
                        cursor.execute(
                            "SELECT pg_get_serial_sequence(%s,%s)", [qualified, column]
                        )
                        sequence = cursor.fetchone()[0]
                        if not sequence:
                            raise core.PostgresMigrationError(
                                "Cleanuparr target identity sequence is missing."
                            )
                        cursor.execute(
                            sql.SQL("SELECT max({}) FROM {}.{}").format(
                                sql.Identifier(column),
                                sql.Identifier(schema),
                                sql.Identifier(table),
                            )
                        )
                        maximum = cursor.fetchone()[0]
                        cursor.execute(
                            sql.SQL("SELECT last_value,is_called FROM {}").format(
                                sql.Identifier(*sequence.replace('"', "").split("."))
                            )
                        )
                        last, called = cursor.fetchone()
                        if maximum is not None and (
                            last < maximum or (last == maximum and not called)
                        ):
                            raise core.PostgresMigrationError(
                                "Cleanuparr target identity sequence is behind retained rows."
                            )
                    cursor.execute(
                        "SELECT count(*) FROM pg_constraint WHERE connamespace=(SELECT oid FROM pg_namespace WHERE nspname=%s) AND contype='f' AND NOT convalidated",
                        [schema],
                    )
                    if cursor.fetchone()[0]:
                        raise core.PostgresMigrationError(
                            "Cleanuparr has an unvalidated target foreign key."
                        )
                finally:
                    source.close()
        return {
            "validated": True,
            "tables": summary,
            "content_fingerprint": _hash(summary),
        }
    finally:
        connection.close()


def _public_failure(error):
    # Only disclose our own bounded validation diagnostic, never native output,
    # connection strings, SQL, or arbitrary identifiers from a source database.
    if isinstance(error, _core().PostgresMigrationError) and re.fullmatch(
        r"Cleanuparr full table-content validation failed for (?:data|events|users)\.[a-z_][a-z0-9_]{0,62}; source snapshots remain unchanged\.",
        str(error),
    ):
        return str(error)
    return "Cleanuparr PostgreSQL migration did not complete. Original SQLite and private recovery evidence were retained."


def _native_source_value(value, kind):
    if value is None:
        return None
    if kind == "ARRAY":
        # EF stores string collections as JSON in SQLite. psycopg2 returns
        # PostgreSQL text[] as a list. Preserve order, duplicates and whitespace.
        try:
            items = json.loads(value) if isinstance(value, str) else None
        except (ValueError, RecursionError):
            items = None
        if not isinstance(items, list) or not all(
            isinstance(item, str) for item in items
        ):
            raise _core().PostgresMigrationError(
                "Invalid Cleanuparr SQLite text array; source snapshots remain unchanged."
            )
        return items
    if kind == "uuid":
        return str(uuid.UUID(str(value)))
    if kind.startswith("timestamp") and isinstance(value, str):
        # Npgsql encodes .NET ticks at PostgreSQL's microsecond precision by
        # truncation, not the generic importer SQL-cast rounding convention.
        # Keep the original 100ns text in the retained SQLite snapshots.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


def _proof(manager, payload):
    core = _core()
    directory = core._validate_private_child_directory(
        manager.backups_dir, Path(payload.get("backup_dir") or "")
    )
    source = core._validate_private_backup_file(directory / _PROOF, directory)
    if source.stat().st_size > core.MAX_MIGRATION_JOB_BYTES:
        raise core.PostgresMigrationError(
            "Cleanuparr recovery evidence exceeds its size limit."
        )
    proof = json.loads(source.read_text())
    if (
        proof.get("contract") != _CONTRACT
        or proof.get("job_id") != payload["job_id"]
        or proof.get("binding") != payload.get("binding")
    ):
        raise core.PostgresMigrationError(
            "Cleanuparr recovery evidence does not match this job."
        )
    for name, digest in proof["backup_hashes"].items():
        path = core._validate_private_backup_file(directory / name, directory)
        if _digest(path) != digest:
            raise core.PostgresMigrationError(
                "Cleanuparr recovery evidence changed; no rollback was authorized."
            )
    return directory, proof


def _validate_published_copy(postgres, database, expected):
    connection = _core()._pg_connect(postgres, database)
    try:
        with connection.cursor() as cursor:
            for qualified, digest in expected.items():
                schema, table = qualified.split(".", 1)
                cursor.execute(
                    "SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                    [schema, table],
                )
                columns = cursor.fetchall()
                cursor.execute(
                    sql.SQL("SELECT {} FROM {}.{}").format(
                        sql.SQL(",").join(sql.Identifier(row[0]) for row in columns),
                        sql.Identifier(schema),
                        sql.Identifier(table),
                    )
                )
                if (
                    _core()._digest_rows(
                        cursor, [row[1] for row in columns], source_values=False
                    )
                    != digest
                ):
                    raise _core().PostgresMigrationError(
                        "Published Cleanuparr database differs from its validated stage."
                    )
    finally:
        connection.close()


def _wait_native_readiness(instance, postgres=None, database=None):
    base = str(instance.get("url_base") or "/cleanuparr").rstrip("/")
    url = (
        "http://127.0.0.1:"
        + str(int(instance.get("port") or 11011))
        + base
        + "/health/ready"
    )
    session = requests.Session()
    session.trust_env = False
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                response = session.get(url, timeout=2, allow_redirects=False)
                if response.status_code == 200:
                    if database is None:
                        return
                    connection = _core()._pg_connect(postgres, database)
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT count(*) FROM pg_stat_activity WHERE datname=%s AND pid<>pg_backend_pid()",
                                [database],
                            )
                            if cursor.fetchone()[0] > 0:
                                return
                    finally:
                        connection.close()
            except (OSError, requests.RequestException):
                pass
            time.sleep(0.2)
    finally:
        session.close()
    raise _core().PostgresMigrationError(
        "Cleanuparr did not confirm native readiness with an active connection to its selected PostgreSQL database."
    )


def run_cleanuparr_job(
    manager, payload, config_manager, process_handler, api_state, logger
):
    core = _core()
    name = payload["process_name"]
    instance_name, instance = _instance(config_manager, name)
    original = copy.deepcopy(instance)
    postgres = copy.deepcopy(config_manager.get("postgres") or {})
    database = cleanuparr_postgres_database(instance)
    stage = "dumb_stage_cleanuparr_" + payload["job_id"][:20]
    directory = manager.backups_dir / ("cleanuparr-" + payload["job_id"])
    stopped = switched = attempted_launch = False
    configuration_conflict = False
    stage_identity = None
    payload.update(
        status="running", started_at=int(time.time()), backup_dir=str(directory)
    )
    manager._save(payload)
    try:
        current = build_cleanuparr_preflight(
            config_manager, name, api_state, manager.root
        )
        if not current["ready"] or current["binding"] != payload["binding"]:
            raise core.PostgresMigrationError(
                "Cleanuparr source, runtime or target approval changed; run a fresh rehearsal."
            )
        if payload["mode"] == "cutover":
            rehearsal = manager.get_job(payload.get("rehearsal_job_id") or "")
            if (
                not rehearsal
                or rehearsal.get("status") != "completed"
                or rehearsal.get("binding") != payload["binding"]
                or not (rehearsal.get("result") or {}).get("validated")
            ):
                raise core.PostgresMigrationError(
                    "Cleanuparr cutover requires a matching successful rehearsal."
                )
            _stop(process_handler, name, instance)
            stopped = True
        core._ensure_private_child_directory(manager.backups_dir, directory)
        paths = _paths(instance)
        snapshots = {}
        for role in SQLITE_FILES:
            snapshots[role] = directory / SQLITE_FILES[role]
            core._backup_sqlite(
                paths[role], snapshots[role], require_direct_source=True
            )
        for index, path in enumerate(_native_files(instance)):
            core._copy_private_file(path, directory / ("native-" + str(index)))
        config_file = Path(config_manager.file_path)
        core._copy_private_file(config_file, directory / "dumb_config.json")
        saved = json.loads((directory / "dumb_config.json").read_text())
        if (
            saved.get("cleanuparr", {}).get("instances", {}).get(instance_name)
            != original
            or saved.get("postgres", {}) != postgres
        ):
            raise core.PostgresMigrationError(
                "Saved and active Cleanuparr database configuration differ."
            )
        proof = {
            "contract": _CONTRACT,
            "job_id": payload["job_id"],
            "binding": copy.deepcopy(payload["binding"]),
            "original_instance": original,
            "original_postgres": postgres,
            "retained_sources": _snapshot_sources(instance),
            "original_native": read_cleanuparr_native_config(instance),
            "database": database,
            "was_running": bool(stopped or current["running"]),
            "backup_hashes": {
                path.name: _digest(path)
                for path in directory.iterdir()
                if path.is_file()
            },
        }
        core._atomic_json(directory / _PROOF, proof)
        if stopped:
            payload.update(
                rollback_available=True, rollback_checkpoint="cold_backup_verified"
            )
            manager._save(payload)
        if _catalog(postgres, [database]) != current["postgres"]["physical_identity"]:
            raise core.PostgresMigrationError(
                "The Cleanuparr PostgreSQL target identity changed."
            )
        _create_database(postgres, stage)
        stage_identity = _catalog(postgres, [stage])
        manager._progress(
            payload,
            "native_import",
            "Migrating isolated copies of data, events and users with the installed native runtime.",
            25,
        )
        result = _native_migrate(
            instance,
            postgres,
            stage,
            snapshots,
            directory,
            payload["binding"]["managed_identity"],
        )
        try:
            runtime_matches = (
                _runtime(instance, config_manager) == payload["binding"]["runtime"]
            )
        except Exception:
            configuration_conflict = True
            raise
        if not runtime_matches:
            configuration_conflict = True
            raise core.PostgresMigrationError(
                "The installed Cleanuparr runtime changed while migrating."
            )
        result.update(
            mode=payload["mode"],
            binding=copy.deepcopy(payload["binding"]),
            sqlite_backups={role: str(path) for role, path in snapshots.items()},
            cutover_performed=False,
        )
        if payload["mode"] == "cutover":
            _, live_instance = _instance(config_manager, name)
            live_postgres = config_manager.get("postgres") or {}
            if (
                _launch_binding(live_instance, live_postgres)
                != payload["binding"]["launch_config_fingerprint"]
            ):
                configuration_conflict = True
                raise core.PostgresMigrationError(
                    "Cleanuparr launch or managed PostgreSQL configuration changed during import; publication was refused."
                )
            instance = live_instance
            _verify_retained(proof, instance)
            if (
                _launch_binding(instance, postgres)
                != payload["binding"]["launch_config_fingerprint"]
            ):
                raise core.PostgresMigrationError(
                    "Cleanuparr launch configuration changed before publication."
                )
            if (
                _catalog(postgres, [database])
                != current["postgres"]["physical_identity"]
            ):
                raise core.PostgresMigrationError(
                    "The final database appeared before publication; it was not overwritten."
                )
            _create_database(postgres, database, template=stage)
            _validate_published_copy(postgres, database, result["tables"])
            proof["final_identity"] = _catalog(postgres, [database])
            core._atomic_json(directory / _PROOF, proof)
            # Rebind after the potentially long final content scan, immediately
            # before any native/provider mutation.
            _, live_instance = _instance(config_manager, name)
            live_postgres = config_manager.get("postgres") or {}
            try:
                same_launch = (
                    _launch_binding(live_instance, live_postgres)
                    == payload["binding"]["launch_config_fingerprint"]
                )
                same_runtime = (
                    _runtime(live_instance, config_manager)
                    == payload["binding"]["runtime"]
                )
                if not same_launch or not same_runtime:
                    raise core.PostgresMigrationError(
                        "Cleanuparr runtime, instance or PostgreSQL configuration changed before activation; source and final PostgreSQL copy were retained."
                    )
            except Exception:
                configuration_conflict = True
                raise
            instance = live_instance
            _verify_retained(proof, instance)
            payload["configuration_switch_started"] = True
            manager._save(payload)
            switched = True
            apply_cleanuparr_postgres_selection(instance, postgres, enabled=True)
            core._set_database_entries(config_manager, [database])
            config_manager.save_config(name)
            proof["cutover_launch_binding"] = _launch_binding(
                instance, config_manager.get("postgres") or {}
            )
            core._atomic_json(directory / _PROOF, proof)
            payload["application_launch_attempted"] = True
            manager._save(payload)
            attempted_launch = True
            core._start_process(process_handler, name, instance)
            core._wait_for_running_service(api_state, name, timeout=60)
            _wait_native_readiness(instance, postgres, database)
            result.update(
                cutover_performed=True,
                postgres_database=database,
                schemas=list(POSTGRES_SCHEMAS),
            )
        payload.update(
            status="completed",
            result=result,
            finished_at=int(time.time()),
            rollback_available=payload["mode"] == "cutover",
        )
        manager._progress(
            payload,
            "completed",
            "Cleanuparr native three-store migration validated; original SQLite files and backups retained.",
            100,
        )
    except Exception as error:
        if directory.is_dir():
            try:
                core._atomic_json(
                    directory / "failure-location.json",
                    {
                        "exception_type": type(error).__name__,
                        "message": (
                            str(error)
                            if isinstance(error, core.PostgresMigrationError)
                            else "Native migration operation failed."
                        ),
                        "frames": [
                            {
                                "file": frame.filename,
                                "line": frame.lineno,
                                "function": frame.name,
                            }
                            for frame in traceback.extract_tb(error.__traceback__)
                        ],
                    },
                )
            except OSError:
                pass
        payload.update(
            status="failed",
            finished_at=int(time.time()),
            error={"message": _public_failure(error)},
        )
        if stopped and not attempted_launch and not configuration_conflict:
            try:
                if switched:
                    _restore_configuration(
                        config_manager,
                        instance,
                        original,
                        proof["original_native"],
                        name,
                    )
                core._start_process(process_handler, name, original)
                _wait_native_readiness(original)
                payload.update(status="failed_rolled_back", rollback_available=False)
            except Exception:
                payload["rollback_available"] = True
        elif attempted_launch:
            try:
                _stop(process_handler, name, instance, required=False)
            except Exception:
                pass
            payload["rollback_available"] = True
        manager._save(payload)
        logger.error(
            "Cleanuparr PostgreSQL migration failed; recovery evidence retained for %s.",
            name,
        )
    finally:
        if stage_identity:
            try:
                if _catalog(postgres, [stage]) == stage_identity:
                    core._drop_database(postgres, stage)
            except Exception:
                logger.warning(
                    "Cleanuparr's migration stage was retained because its identity or cleanup could not be verified."
                )
        with manager._lock:
            manager._active_processes.discard(name)
        manager._last_progress_write.pop(payload["job_id"], None)


def _restore_configuration(config_manager, instance, original, native, name):
    path = _paths(instance)["config_xml"]
    if path.exists():
        write_cleanuparr_native_config(instance, native)
    instance.clear()
    instance.update(copy.deepcopy(original))
    config_manager.save_config(name)


def reserve_cleanuparr_rollback(manager, payload, config_manager, api_state):
    name = payload["process_name"]
    instance_name, instance = _instance(config_manager, name)
    directory, proof = _proof(manager, payload)
    _verify_retained(
        proof,
        instance,
        native_config_changed=bool(payload.get("configuration_switch_started")),
    )
    if (
        proof.get("final_identity")
        and _catalog(config_manager.get("postgres") or {}, [proof["database"]])
        != proof["final_identity"]
    ):
        raise _core().PostgresMigrationError(
            "Cleanuparr's PostgreSQL target identity changed; rollback was refused."
        )
    expected_launch = (
        proof.get("cutover_launch_binding")
        or payload["binding"]["launch_config_fingerprint"]
    )
    if (
        _launch_binding(instance, config_manager.get("postgres") or {})
        != expected_launch
    ):
        raise _core().PostgresMigrationError(
            "Cleanuparr configuration changed after cutover; review recovery before rollback."
        )
    payload["status"] = "rolling_back"
    manager._active_processes.add(name)
    manager._save(payload)
    return {
        "payload": payload,
        "process_name": name,
        "key": "cleanuparr",
        "instance_name": instance_name,
        "instance": instance,
        "paths": _paths(instance),
        "config_backup": directory / "dumb_config.json",
        "original_postgres_config": proof["original_postgres"],
        "was_running": proof["was_running"],
        "sqlite_backups": {
            role: directory / filename for role, filename in SQLITE_FILES.items()
        },
    }


def restore_cleanuparr_sqlite(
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
    rollback_state=None,
    **kwargs,
):
    del key, instance_name, paths, config_backup, postgres_config, kwargs
    directory, proof = _proof(manager, payload)
    _stop(process_handler, payload["process_name"], instance, required=False)
    _verify_retained(
        proof,
        instance,
        native_config_changed=bool(payload.get("configuration_switch_started")),
    )
    if rollback_state is not None:
        rollback_state["mutation_started"] = True
    _restore_configuration(
        config_manager,
        instance,
        proof["original_instance"],
        proof["original_native"],
        payload["process_name"],
    )
    if was_running:
        _core()._start_process(process_handler, payload["process_name"], instance)
        _wait_native_readiness(instance)
    return {
        "restored": True,
        "sqlite_preserved": True,
        "postgres_preserved": True,
        "service_restarted": bool(was_running),
        "backup_dir": str(directory),
    }
