"""Native Chaptarr database contracts and isolated schema qualification.

The migration worker imports these helpers lazily. Nothing here loads runtime
configuration, contacts a provider, or creates a database during preflight.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import xml.etree.ElementTree as StdET

import defusedxml.ElementTree as ET


class ChaptarrMigrationValidationError(RuntimeError):
    """A native source, schema or process could not be safely qualified."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _core():
    # Avoid the migration-manager/adapter import cycle and controller imports
    # when a caller only needs read-only SQLite contract inspection.
    from utils import arr_postgres_migration

    return arr_postgres_migration


def _fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _file_digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def runtime_identity(instance):
    from utils.chaptarr_installer import chaptarr_runtime_ready

    runtime = Path(str(instance.get("runtime_dir") or "/opt/chaptarr"))
    if not chaptarr_runtime_ready(runtime):
        raise ChaptarrMigrationValidationError(
            "Chaptarr migration requires a complete controller-managed runtime."
        )
    marker = runtime / ".dumb-chaptarr.json"
    metadata = json.loads(marker.read_text())
    commit = str(metadata.get("commit_sha") or "")
    version = str(metadata.get("version") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not re.fullmatch(
        r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version
    ):
        raise ChaptarrMigrationValidationError("Chaptarr source identity is missing.")
    payload = [marker, runtime / "dotnet/dotnet"]
    payload.extend(
        path
        for path in runtime.rglob("*")
        if path.is_file()
        and (
            path.suffix == ".dll"
            or ".so" in path.name
            or path.name.endswith((".runtimeconfig.json", ".deps.json"))
        )
    )
    if len(payload) > 10000:
        raise ChaptarrMigrationValidationError(
            "Chaptarr runtime payload is unexpectedly large."
        )
    files = {str(path.relative_to(runtime)): _file_digest(path) for path in payload}
    return {
        "version": version,
        "source_commit": commit,
        "runtime_dir": str(runtime.resolve()),
        "fingerprint": _fingerprint(files),
    }


def _direct_identity(path):
    info = Path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ChaptarrMigrationValidationError(
            "Chaptarr source must be a regular, non-linked file."
        )
    return info.st_dev, info.st_ino


def _sqlite_open(path):
    path = Path(path)
    before = _direct_identity(path)
    connection = sqlite3.connect(
        (path.parent.resolve() / path.name).as_uri() + "?mode=ro", uri=True, timeout=30
    )
    try:
        if _direct_identity(path) != before:
            raise ChaptarrMigrationValidationError(
                "Chaptarr SQLite source changed during opening."
            )
    except BaseException:
        connection.close()
        raise
    return connection


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _affinity(value):
    value = str(value).upper()
    if "INT" in value:
        return "INTEGER"
    if any(item in value for item in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if "BLOB" in value or not value:
        return "BLOB"
    if any(item in value for item in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _versions(rows):
    values = [row[0] for row in rows]
    if any(type(value) is not int or value < 0 for value in values) or len(
        set(values)
    ) != len(values):
        raise ChaptarrMigrationValidationError(
            "Chaptarr migration history contains invalid or duplicate version identifiers."
        )
    return values


def sqlite_contract(path):
    """Return only structural evidence; never initialize an absent SQLite store."""
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {
            "present": False,
            "path": str(path),
            "physical_identity": None,
            "fingerprint": None,
            "ledger": [],
            "tables": {},
            "derived_tables": [],
            "schema_objects": {},
        }
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ChaptarrMigrationValidationError(
            "Chaptarr SQLite sources must be regular, non-linked files."
        )
    connection = _sqlite_open(path)
    try:
        if _direct_identity(path) != (info.st_dev, info.st_ino):
            raise ChaptarrMigrationValidationError(
                "Chaptarr SQLite source changed before inspection."
            )
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ChaptarrMigrationValidationError(
                "Chaptarr SQLite integrity check failed."
            )
        tables = {}
        derived = []
        for schema, name, kind, *_ in connection.execute("PRAGMA table_list"):
            if schema != "main" or name.startswith("sqlite_") or kind == "view":
                continue
            if kind in {"virtual", "shadow"}:
                derived.append(name)
                continue
            columns = [
                {
                    "name": str(row[1]),
                    "type": str(row[2]),
                    "affinity": _affinity(row[2]),
                    "notnull": bool(row[3]),
                    "pk": int(row[5]),
                    "hidden": int(row[6]),
                }
                for row in connection.execute(f"PRAGMA table_xinfo({_quote(name)})")
            ]
            if any(column["hidden"] for column in columns):
                raise ChaptarrMigrationValidationError(
                    f"Chaptarr table {name} contains unsupported hidden or generated columns."
                )
            tables[name] = {
                "columns": columns,
                "foreign_keys": [
                    list(row)
                    for row in connection.execute(
                        f"PRAGMA foreign_key_list({_quote(name)})"
                    )
                ],
            }
        ledger = []
        if "VersionInfo" in tables:
            ledger = _versions(
                connection.execute(
                    'SELECT "Version" FROM "VersionInfo" ORDER BY "Version"'
                )
            )

        schema_objects = {}
        for kind, name, definition in connection.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' AND sql IS NOT NULL ORDER BY type,name"
        ):
            if kind in {"index", "trigger", "view"} or (
                kind == "table"
                and definition.lstrip().upper().startswith("CREATE VIRTUAL TABLE")
            ):
                schema_objects[kind + ":" + name] = definition.strip()
        signature = {
            table: {
                "columns": sorted(
                    [
                        {key: col[key] for key in ("name", "affinity", "notnull", "pk")}
                        for col in data["columns"]
                    ],
                    key=lambda col: col["name"],
                ),
                "foreign_keys": sorted(data["foreign_keys"]),
            }
            for table, data in sorted(tables.items())
        }
        if _direct_identity(path) != (info.st_dev, info.st_ino):
            raise ChaptarrMigrationValidationError(
                "Chaptarr SQLite source changed during inspection."
            )
        return {
            "present": True,
            "path": str(path),
            "physical_identity": [info.st_dev, info.st_ino],
            "fingerprint": _fingerprint(
                {
                    "tables": signature,
                    "derived": sorted(derived),
                    "ledger": ledger,
                    "objects": schema_objects,
                }
            ),
            "ledger": ledger,
            "tables": tables,
            "signature": signature,
            "schema_objects": schema_objects,
            "derived_tables": sorted(derived),
        }
    finally:
        connection.close()


def postgres_contract(postgres_config, database):
    core = _core()
    connection = core._pg_connect(postgres_config, database)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY table_name"
            )
            names = [str(row[0]) for row in cursor.fetchall()]
            cursor.execute(
                "SELECT table_entry.relname, ARRAY(SELECT attribute.attname "
                "FROM unnest(index_entry.indkey) WITH ORDINALITY AS key_entry(attnum,position) "
                "JOIN pg_attribute attribute ON attribute.attrelid=table_entry.oid "
                "AND attribute.attnum=key_entry.attnum ORDER BY key_entry.position) "
                "FROM pg_index index_entry JOIN pg_class table_entry ON table_entry.oid=index_entry.indrelid "
                "JOIN pg_namespace namespace_entry ON namespace_entry.oid=table_entry.relnamespace "
                "WHERE namespace_entry.nspname='public' AND index_entry.indisprimary"
            )
            keys = {str(row[0]): list(row[1]) for row in cursor.fetchall()}
            ledger = []
            if "VersionInfo" in names:
                cursor.execute(
                    'SELECT "Version" FROM public."VersionInfo" ORDER BY "Version"'
                )
                ledger = _versions(cursor.fetchall())
        tables = {
            name: core._postgres_table_columns(connection, name) for name in names
        }
        foreign_keys = core._postgres_foreign_key_specs(connection)
        contract = {
            "tables": tables,
            "primary_keys": keys,
            "foreign_keys": foreign_keys,
            "ledger": ledger,
        }
        return {**contract, "fingerprint": _fingerprint(contract)}
    finally:
        connection.close()


def validate_import_contract(
    snapshot,
    canonical_sqlite,
    postgres_config,
    database,
    *,
    normalized_destination=None,
):
    source = sqlite_contract(snapshot)
    canonical = sqlite_contract(canonical_sqlite)
    target = postgres_contract(postgres_config, database)
    if not source["present"] or not canonical["present"]:
        raise ChaptarrMigrationValidationError(
            "A required Chaptarr source/schema store is absent."
        )
    if (
        source["signature"] != canonical["signature"]
        or source["derived_tables"] != canonical["derived_tables"]
        or source.get("schema_objects", {}) != canonical.get("schema_objects", {})
    ):
        raise ChaptarrMigrationValidationError(
            "Chaptarr SQLite schema differs from the exact installed runtime's canonical schema. "
            "Preserve the source and start its selected SQLite runtime to finish native upgrades first."
        )
    if source["ledger"] != canonical["ledger"] or source["ledger"] != target["ledger"]:
        raise ChaptarrMigrationValidationError(
            "Chaptarr native migration ledgers differ between source and target."
        )
    tables = sorted(set(source["tables"]) - {"VersionInfo"})
    if set(tables) != set(target["tables"]) - {"VersionInfo"}:
        raise ChaptarrMigrationValidationError(
            "Chaptarr SQLite and PostgreSQL application table sets differ."
        )
    for table in tables:
        columns = source["tables"][table]["columns"]
        if {row["name"] for row in columns} != set(target["tables"][table]):
            raise ChaptarrMigrationValidationError(
                f"Chaptarr columns differ for {table}."
            )
        keys = [
            row["name"]
            for row in sorted(columns, key=lambda col: col["pk"])
            if row["pk"]
        ]
        if keys != target["primary_keys"].get(table, []):
            raise ChaptarrMigrationValidationError(
                f"Chaptarr primary keys differ for {table}."
            )
    normalization = None
    if normalized_destination is not None:
        from utils.postgres_migration_normalization import prepare_import_source

        normalization = prepare_import_source(
            Path(snapshot),
            Path(normalized_destination),
            foreign_keys=target["foreign_keys"],
            table_columns=target["tables"],
            excluded_tables={"VersionInfo", *canonical["derived_tables"]},
        )
        snapshot = normalization["path"]
    connection = _sqlite_open(snapshot)
    try:
        for foreign_key in target["foreign_keys"] if normalization is None else []:
            child, parent = foreign_key["child_table"], foreign_key["parent_table"]
            pairs = list(
                zip(foreign_key["child_columns"], foreign_key["parent_columns"])
            )
            if child not in tables or parent not in tables or not pairs:
                raise ChaptarrMigrationValidationError(
                    "Unexpected Chaptarr foreign-key layout."
                )
            joins = " AND ".join(f"c.{_quote(a)}=p.{_quote(b)}" for a, b in pairs)
            nonnull = " AND ".join(f"c.{_quote(a)} IS NOT NULL" for a, _ in pairs)
            count = connection.execute(
                f"SELECT COUNT(*) FROM {_quote(child)} c WHERE {nonnull} AND NOT EXISTS "
                f"(SELECT 1 FROM {_quote(parent)} p WHERE {joins})"
            ).fetchone()[0]
            if count:
                raise ChaptarrMigrationValidationError(
                    f"Chaptarr source violates {foreign_key['name']} ({int(count)} rows); no rows were discarded."
                )
    finally:
        connection.close()
    return {
        "excluded_tables": sorted({"VersionInfo", *canonical["derived_tables"]}),
        "source_contract": source,
        "target_contract": target,
        "import_source": str(snapshot),
        "normalization": normalization,
    }


def validate_import_result(snapshot, postgres_config, database, excluded_tables):
    core = _core()
    source = _sqlite_open(snapshot)
    target = None
    try:
        target = core._pg_connect(postgres_config, database)
        tables = core._sqlite_tables(source, set(excluded_tables))
        with_keys = []
        for table in tables:
            if any(
                row[5] for row in source.execute(f"PRAGMA table_info({_quote(table)})")
            ):
                with_keys.append(table)
        primary = core._validate_primary_key_digests(source, target, with_keys)
        full = core._validate_full_row_digests(source, target, tables)
        foreign = core._validate_postgres_foreign_keys(target)
        sequences = core._validate_postgres_sequences(target)
        return {
            "validated": True,
            "tables": len(tables),
            "primary_key_tables": len(with_keys),
            "primary_key_digests_validated": len(primary),
            "full_row_digests_validated": full,
            "foreign_keys_validated": len(foreign),
            "sequences_validated": len(sequences),
        }
    finally:
        source.close()
        if target is not None:
            target.close()


def application_health(instance, expected_provider=None):
    from utils.chaptarr_postgres import chaptarr_sqlite_paths

    paths = chaptarr_sqlite_paths(instance)
    env = instance.get("env") or {}
    key = ""
    known = "chaptarr:auth:apikey"
    values = {}
    for mapping in (os.environ, env):
        for name in mapping:
            if str(name).replace("__", ":").casefold() == known:
                values[str(name)] = str(mapping[name] or "")
    distinct = set(values.values())
    if len(distinct) > 1:
        return (
            False,
            "Chaptarr native API environment aliases conflict; review them before migration.",
        )
    if distinct:
        key = distinct.pop()
    config = Path(paths["main"]).parent / "config.xml"
    if not key and config.is_file():
        try:
            before = _direct_identity(config)
            descriptor = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                info = os.fstat(descriptor)
                if (info.st_dev, info.st_ino) != before or info.st_size > 64 * 1024:
                    return False, "Chaptarr native configuration identity is invalid."
                raw = os.read(descriptor, 64 * 1024 + 1)
                if len(raw) > 64 * 1024 or _direct_identity(config) != before:
                    return (
                        False,
                        "Chaptarr native configuration changed during reading.",
                    )
                key = ET.fromstring(raw).findtext("ApiKey", "").strip()
            finally:
                os.close(descriptor)
        except (OSError, ValueError, ET.ParseError, ChaptarrMigrationValidationError):
            return False, "Chaptarr native API identity could not be read."
    port = instance.get("port", 8789)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return False, "Chaptarr listener identity is invalid."
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(
            f"http://127.0.0.1:{port}/chaptarr/ping", timeout=3
        ) as response:
            payload = json.loads(response.read(4096))
            if not isinstance(payload, dict) or payload.get("status") != "OK":
                return False, "Chaptarr native database ping failed."
        if expected_provider is not None:
            if not key:
                return (
                    False,
                    "Chaptarr provider health requires its native API identity.",
                )
            request = Request(
                f"http://127.0.0.1:{port}/chaptarr/api/v1/system/status",
                headers={"X-Api-Key": key},
            )
            with opener.open(request, timeout=3) as response:
                payload = json.loads(response.read(64 * 1024))
                if not isinstance(payload, dict):
                    return False, "Chaptarr provider health response was invalid."
                provider = str(payload.get("databaseType") or "").lower()
                app_data = payload.get("appData")
                startup = payload.get("startupPath")
                expected_data = str(instance.get("config_dir") or "/chaptarr/config")
                expected_runtime = Path(instance.get("runtime_dir") or "/opt/chaptarr")
                if (
                    not isinstance(app_data, str)
                    or not isinstance(startup, str)
                    or os.path.realpath(app_data) != os.path.realpath(expected_data)
                    or os.path.realpath(startup) != str(expected_runtime.resolve())
                ):
                    return (
                        False,
                        "Chaptarr is running from different state or runtime paths; restart the intended source before migration.",
                    )
                marker = expected_runtime / ".dumb-chaptarr.json"
                if marker.is_file():
                    if marker.is_symlink() or marker.stat().st_size > 1024 * 1024:
                        return False, "Chaptarr runtime identity is invalid."
                    expected_version = str(
                        json.loads(marker.read_text()).get("version") or ""
                    )
                    reported = str(payload.get("version") or "")
                    if reported not in {expected_version, expected_version + ".0"}:
                        return (
                            False,
                            "Chaptarr's running version differs from the selected runtime.",
                        )
                    started = payload.get("startTime")
                    if not isinstance(started, str):
                        return (
                            False,
                            "Chaptarr did not report a running process start identity.",
                        )
                    when = datetime.fromisoformat(started.replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    latest = max(
                        path.stat().st_ctime
                        for path in [marker, *expected_runtime.glob("*.dll")]
                    )
                    if latest > when.timestamp() + 1:
                        return (
                            False,
                            "Chaptarr runtime files changed after its process started; restart before migration.",
                        )
            expected = str(expected_provider).lower()
            if provider.replace("postgresql", "postgres") != expected.replace(
                "postgresql", "postgres"
            ):
                return False, "Chaptarr did not confirm the selected database provider."
        return True, "Chaptarr native application/database checks passed."
    except (OSError, URLError, ValueError):
        return False, "Chaptarr native application/database checks did not pass."


def _listener_open(instance):
    port = instance.get("port", 8789)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ChaptarrMigrationValidationError(
            "Chaptarr has no valid listener identity."
        )
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def stop_service(process_handler, process_name, instance, *, required=False):
    core = _core()
    try:
        identity = core._tracked_process_identity(
            process_handler, process_name, required=required
        )
        if identity is None:
            if _listener_open(instance):
                raise ChaptarrMigrationValidationError(
                    "An unbound listener is still active; a cold snapshot was refused."
                )
            return None
        process, group = identity
        core._stop_exact_tracked_process(
            process_handler,
            process_name,
            process,
            group,
            failure_message="Chaptarr's process group did not stop; no cold backup was authorized.",
        )
        deadline = time.monotonic() + 5
        while _listener_open(instance):
            if time.monotonic() >= deadline:
                raise ChaptarrMigrationValidationError(
                    "Chaptarr's listener remained open after shutdown; no cold snapshot was authorized."
                )
            time.sleep(0.05)
        return {"pid": process.pid, "process_group": group}
    except core.ArrPostgresMigrationError as error:
        raise ChaptarrMigrationValidationError(
            str(error).replace("InfiniDysk", "Chaptarr")
        ) from error


def _stop_helper(child):
    try:
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def bootstrap_schemas(
    instance, postgres_config, databases, workspace, *, owner_uid=None, owner_gid=None
):
    """Create canonical SQLite and staged PostgreSQL using only the pinned app."""
    from utils.chaptarr_postgres import (
        chaptarr_postgres_environment,
        chaptarr_sqlite_paths,
    )

    identity = runtime_identity(instance)
    root = Path(workspace)
    if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.geteuid():
        raise ChaptarrMigrationValidationError(
            "Schema workspace must be controller-owned."
        )
    root.chmod(0o711)
    uid = os.geteuid() if owner_uid is None else int(owner_uid)
    gid = os.getegid() if owner_gid is None else int(owner_gid)
    if os.geteuid() not in {0, uid}:
        raise ChaptarrMigrationValidationError(
            "Cannot run the native schema helper as its managed identity."
        )
    result = {"runtime": identity}
    for provider in ("sqlite", "postgres"):
        data = root / ("schema-" + provider)
        data.mkdir(mode=0o700)
        if os.geteuid() == 0:
            os.chown(data, uid, gid)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        key = secrets.token_hex(16)
        config = StdET.Element("Config")
        for name, value in {
            "BindAddress": "127.0.0.1",
            "Port": str(port),
            "UrlBase": "/chaptarr",
            "ApiKey": key,
            "LaunchBrowser": "False",
        }.items():
            StdET.SubElement(config, name).text = value
        config_file = data / "config.xml"
        StdET.ElementTree(config).write(
            config_file, encoding="utf-8", xml_declaration=True
        )
        config_file.chmod(0o600)
        if os.geteuid() == 0:
            os.chown(config_file, uid, gid)
        helper = {
            "config_dir": str(data),
            "runtime_dir": identity["runtime_dir"],
            "port": port,
            "env": {},
        }
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(data),
            "TMPDIR": str(data),
            "DOTNET_ROOT": str(Path(identity["runtime_dir"]) / "dotnet"),
            "DOTNET_MULTILEVEL_LOOKUP": "0",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "Chaptarr__Server__BindAddress": "127.0.0.1",
            "Chaptarr__Server__Port": str(port),
            "Chaptarr__Server__UrlBase": "/chaptarr",
            "Chaptarr__Auth__ApiKey": key,
            "Chaptarr__App__LaunchBrowser": "false",
            "Chaptarr__Update__Automatically": "false",
            "Chaptarr__Update__Mechanism": "Script",
            "Chaptarr__Update__ScriptPath": "/usr/bin/false",
        }
        helper["env"] = chaptarr_postgres_environment(
            helper,
            postgres_config,
            databases=databases,
            enabled=provider == "postgres",
            override_native=True,
        )
        env.update(helper["env"])
        helper["env"] = env
        command = [
            str(Path(identity["runtime_dir"]) / "dotnet/dotnet"),
            str(Path(identity["runtime_dir"]) / "Chaptarr.dll"),
            "-nobrowser",
            "-data=" + str(data),
        ]
        kwargs = (
            {"user": uid, "group": gid, "extra_groups": []} if os.geteuid() == 0 else {}
        )
        with tempfile.TemporaryFile() as output:
            child = subprocess.Popen(
                command,
                cwd=identity["runtime_dir"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                umask=0o077,
                **kwargs,
            )
            try:
                deadline = time.monotonic() + 90
                healthy = False
                while child.poll() is None and time.monotonic() < deadline:
                    healthy, _ = application_health(helper, expected_provider=provider)
                    if healthy:
                        break
                    time.sleep(0.2)
                if not healthy or child.poll() is not None:
                    raise ChaptarrMigrationValidationError(
                        "Chaptarr isolated schema initialization failed; original service configuration was not changed."
                    )
            finally:
                _stop_helper(child)
        if provider == "sqlite":
            paths = chaptarr_sqlite_paths(helper)
            result["sqlite_paths"] = paths
            result["sqlite_contracts"] = {
                label: sqlite_contract(path) for label, path in paths.items()
            }
        else:
            result["postgres_contracts"] = {
                label: postgres_contract(postgres_config, name)
                for label, name in databases.items()
            }
    if runtime_identity(instance) != identity:
        raise ChaptarrMigrationValidationError(
            "Chaptarr runtime changed during schema qualification."
        )
    return result
