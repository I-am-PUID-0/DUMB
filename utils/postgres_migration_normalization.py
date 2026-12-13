"""Preserve source snapshots while quarantining relationally invalid import rows.

The complete original snapshot is the quarantine/recovery artifact. Only a new,
private derived SQLite copy is edited; summaries never contain row values.
This module does not load runtime configuration or contact a database server.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import UUID

NORMALIZATION_POLICY = "schema-foreign-key-quarantine-v1"


class PostgresMigrationNormalizationError(RuntimeError):
    """A source or target contract cannot be safely normalized."""


def _fail(message):
    raise PostgresMigrationNormalizationError(message)


def _quote(identifier):
    if not isinstance(identifier, str) or not identifier or "\x00" in identifier:
        _fail("Invalid migration schema identifier.")
    return '"' + identifier.replace('"', '""') + '"'


def _identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _digest_fd(descriptor):
    result = hashlib.sha256()
    offset = 0
    while block := os.pread(descriptor, 1024 * 1024, offset):
        result.update(block)
        offset += len(block)
    return result.hexdigest()


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _sidecars(source):
    result = {}
    for suffix in ("-wal", "-shm", "-journal"):
        path = Path(str(source) + suffix)
        if not os.path.lexists(path):
            continue
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if not _regular(info) or (suffix != "-shm" and info.st_size):
                _fail("Migration source has an active or unsafe SQLite sidecar.")
            result[suffix] = (_identity(info), _digest_fd(descriptor))
        finally:
            os.close(descriptor)
    return result


def _private_parent(destination):
    parent = destination.parent
    for path in (*reversed(parent.parents), parent):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            _fail("Migration copy parent must not contain symlinks.")
        if info.st_uid not in {0, os.geteuid()}:
            _fail("Migration copy parent has an untrusted owner.")
        if info.st_mode & 0o022 and not (
            info.st_uid == 0 and info.st_mode & stat.S_ISVTX
        ):
            _fail("Migration copy parent is writable by another identity.")
    info = parent.lstat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        _fail("Migration copy requires a private owner-controlled 0700 directory.")
    return os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _schema(connection):
    return connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()


def _integrity(connection):
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        _fail("Migration SQLite snapshot failed structural integrity validation.")


def _column_kind(metadata):
    if not isinstance(metadata, dict):
        _fail("Migration target column metadata is incomplete.")
    if metadata.get("domain_name"):
        _fail("Migration foreign-key equality uses an unsupported target domain.")
    collation = metadata.get("collation_name", metadata.get("collation"))
    collation_schema = metadata.get("collation_schema")
    deterministic = metadata.get(
        "collation_is_deterministic", metadata.get("collation_deterministic", True)
    )
    safe_collation = (
        (
            collation in {None, "", "default"}
            and collation_schema in {None, "pg_catalog"}
        )
        or (collation in {"C", "POSIX"} and collation_schema == "pg_catalog")
        or (
            collation in {"pg_catalog.C", "pg_catalog.POSIX"}
            and collation_schema in {None, "pg_catalog"}
        )
    )
    if deterministic is not True or not safe_collation:
        _fail("Migration foreign-key equality uses an unsupported target collation.")
    kind = str(metadata.get("data_type", "")).lower()
    if kind == "user-defined":
        kind = str(metadata.get("udt_name", "")).lower()
    kinds = {
        "smallint": ("integer", -(2**15), 2**15 - 1),
        "int2": ("integer", -(2**15), 2**15 - 1),
        "integer": ("integer", -(2**31), 2**31 - 1),
        "int": ("integer", -(2**31), 2**31 - 1),
        "int4": ("integer", -(2**31), 2**31 - 1),
        "bigint": ("integer", -(2**63), 2**63 - 1),
        "int8": ("integer", -(2**63), 2**63 - 1),
        "text": ("text",),
        "character varying": ("text",),
        "varchar": ("text",),
        "uuid": ("uuid",),
        "bytea": ("binary",),
        "boolean": ("boolean",),
        "bool": ("boolean",),
        "numeric": ("numeric",),
        "decimal": ("numeric",),
    }
    if kind not in kinds:
        _fail("Migration foreign-key equality uses an unsupported target type.")
    if kind in {"numeric", "decimal"} and (
        metadata.get("numeric_precision") is not None
        or metadata.get("numeric_scale") is not None
    ):
        _fail(
            "Migration foreign-key decimal precision/scale requires explicit qualification."
        )
    return kinds[kind]


def _value(value, kind):
    category = kind[0]
    if category == "integer":
        if isinstance(value, int) and not isinstance(value, bool):
            result = value
        elif isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value):
            try:
                result = int(value)
            except ValueError:
                _fail("Migration foreign-key integer representation is unsupported.")
        else:
            _fail("Migration foreign-key integer representation is not exact.")
        if not kind[1] <= result <= kind[2]:
            _fail("Migration foreign-key integer exceeds its target range.")
        return result
    if category == "text" and isinstance(value, str):
        return value
    if category == "uuid" and isinstance(value, str):
        if not re.fullmatch(
            r"\{?(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\}?",
            value,
        ) or value.startswith("{") != value.endswith("}"):
            _fail("Migration foreign-key UUID representation is unsupported.")
        try:
            return UUID(value).bytes
        except ValueError:
            _fail("Migration foreign-key UUID representation is invalid.")
    if category == "binary" and isinstance(value, bytes):
        return value
    if category == "boolean":
        if isinstance(value, int) and value in {0, 1}:
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1"}:
                return True
            if lowered in {"false", "0"}:
                return False
        _fail("Migration foreign-key boolean representation is not exact.")
    if category == "numeric":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            _fail("Migration foreign-key decimal representation is not exact.")
        if isinstance(value, str) and not re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?",
            value,
        ):
            _fail("Migration foreign-key decimal representation is unsupported.")
        try:
            result = Decimal(value)
        except InvalidOperation:
            _fail("Migration foreign-key decimal representation is invalid.")
        if not result.is_finite():
            _fail("Migration foreign-key decimal representation is not finite.")
        return result
    _fail("Migration foreign-key representation is unsupported.")


def _contracts(connection, foreign_keys, table_columns, excluded_tables):
    if not isinstance(table_columns, dict) or not isinstance(foreign_keys, list):
        _fail("Migration target relational metadata is incomplete.")
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"
        )
    } - excluded_tables
    if tables != set(table_columns) - excluded_tables:
        _fail("Migration source and target table sets differ.")
    columns = {}
    for table in tables:
        entries = connection.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
        names = [entry[1] for entry in entries]
        if not isinstance(table_columns[table], dict) or not set(names) <= set(
            table_columns[table]
        ):
            _fail("Migration source and target columns differ.")
        columns[table] = names
    result = []
    for foreign_key in foreign_keys:
        if not isinstance(foreign_key, dict):
            _fail("Migration foreign-key metadata is incomplete.")
        name = foreign_key.get("name")
        child, parent = foreign_key.get("child_table"), foreign_key.get("parent_table")
        child_columns, parent_columns = foreign_key.get(
            "child_columns"
        ), foreign_key.get("parent_columns")
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(child, str)
            or not isinstance(parent, str)
            or child not in tables
            or parent not in tables
            or foreign_key.get("parent_schema", "public") != "public"
            or not isinstance(child_columns, (list, tuple))
            or not isinstance(parent_columns, (list, tuple))
            or not child_columns
            or len(child_columns) != len(parent_columns)
            or any(not isinstance(c, str) for c in (*child_columns, *parent_columns))
            or len(set(child_columns)) != len(child_columns)
            or len(set(parent_columns)) != len(parent_columns)
            or not set(child_columns) <= set(columns[child])
            or not set(parent_columns) <= set(columns[parent])
        ):
            _fail("Migration foreign-key table/column layout is incomplete.")
        match = str(
            foreign_key.get("match_type", foreign_key.get("match", "SIMPLE"))
        ).upper()
        match = {"S": "SIMPLE", "F": "FULL"}.get(match, match)
        if match not in {"SIMPLE", "FULL"}:
            _fail("Migration foreign-key match mode is unsupported.")
        child_kinds = [_column_kind(table_columns[child][c]) for c in child_columns]
        parent_kinds = [_column_kind(table_columns[parent][c]) for c in parent_columns]
        if any(a[0] != b[0] for a, b in zip(child_kinds, parent_kinds)):
            _fail("Migration foreign-key target equality types are incompatible.")
        result.append(
            {
                "name": name,
                "child": child,
                "parent": parent,
                "child_indexes": [columns[child].index(c) for c in child_columns],
                "parent_indexes": [columns[parent].index(c) for c in parent_columns],
                "child_kinds": child_kinds,
                "parent_kinds": parent_kinds,
                "match": match,
            }
        )
    return tables, columns, result


def _rows(connection, table, columns, selected):
    info = connection.execute(f"PRAGMA table_list({_quote(table)})").fetchall()
    without_rowid = next(row[4] for row in info if row[1] == table)
    locator = next(
        (
            name
            for name in ("rowid", "_rowid_", "oid")
            if name not in {column.lower() for column in columns}
        ),
        None,
    )
    if not without_rowid and locator is not None:
        projection = ",".join(_quote(column) for column in [locator, *selected])
        rows = connection.execute(f"SELECT {projection} FROM {_quote(table)}")
        return [((row[0],), row[1:]) for row in rows], [locator]
    keys = [
        row[1]
        for row in sorted(
            connection.execute(f"PRAGMA table_info({_quote(table)})").fetchall(),
            key=lambda row: row[5],
        )
        if row[5]
    ]
    if not keys:
        _fail("Migration table has no unambiguous row locator.")
    projected = list(dict.fromkeys([*keys, *selected]))
    key_indexes = [projected.index(key) for key in keys]
    value_indexes = [projected.index(column) for column in selected]
    projection = ",".join(_quote(column) for column in projected)
    rows = connection.execute(f"SELECT {projection} FROM {_quote(table)}")
    return [
        (
            tuple(row[index] for index in key_indexes),
            tuple(row[index] for index in value_indexes),
        )
        for row in rows
    ], keys


def _quarantine(connection, tables, columns, contracts):
    before = {
        table: connection.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0]
        for table in tables
    }
    if not contracts:
        return before, dict(before), []
    required = defaultdict(set)
    for contract in contracts:
        for side in ("child", "parent"):
            table = contract[side]
            required[table].update(
                columns[table][i] for i in contract[f"{side}_indexes"]
            )
    projected = {
        table: [column for column in columns[table] if column in selected]
        for table, selected in required.items()
    }
    projected_contracts = []
    for contract in contracts:
        updated = dict(contract)
        for side in ("child", "parent"):
            table = contract[side]
            updated[f"{side}_indexes"] = [
                projected[table].index(columns[table][index])
                for index in contract[f"{side}_indexes"]
            ]
        projected_contracts.append(updated)
    rows, locators = {}, {}
    for table, selected in projected.items():
        rows[table], locators[table] = _rows(
            connection, table, columns[table], selected
        )
    removed = defaultdict(set)
    reasons = defaultdict(set)
    while True:
        pending = defaultdict(set)
        for contract in projected_contracts:
            parent_keys = set()
            for _, row in rows[contract["parent"]]:
                raw = [row[index] for index in contract["parent_indexes"]]
                if any(value is None for value in raw):
                    continue
                parent_keys.add(
                    tuple(
                        _value(value, kind)
                        for value, kind in zip(raw, contract["parent_kinds"])
                    )
                )
            for locator, row in rows[contract["child"]]:
                raw = [row[index] for index in contract["child_indexes"]]
                if all(value is None for value in raw):
                    continue
                if any(value is None for value in raw):
                    if contract["match"] == "SIMPLE":
                        continue
                    invalid = True
                else:
                    key = tuple(
                        _value(value, kind)
                        for value, kind in zip(raw, contract["child_kinds"])
                    )
                    invalid = key not in parent_keys
                if invalid:
                    pending[contract["child"]].add(locator)
                    reasons[contract["child"]].add(contract["name"])
        if not pending:
            break
        for table, invalid in pending.items():
            removed[table].update(invalid)
            rows[table] = [row for row in rows[table] if row[0] not in invalid]
    if not removed:
        return before, dict(before), []
    # Suppress native SQLite trigger side effects on this disposable copy. Restore
    # the exact trigger definitions before publishing it for normal validation.
    triggers = connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
    ).fetchall()
    with connection:
        for name, _ in triggers:
            connection.execute(f"DROP TRIGGER {_quote(name)}")
        for table, invalid in removed.items():
            predicate = " AND ".join(f"{_quote(c)} IS ?" for c in locators[table])
            cursor = connection.executemany(
                f"DELETE FROM {_quote(table)} WHERE {predicate}", list(invalid)
            )
            if cursor.rowcount != len(invalid):
                _fail("Migration quarantine row accounting differs from its plan.")
        for _, statement in triggers:
            connection.execute(statement)
    after = {
        table: connection.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0]
        for table in tables
    }
    if any(before[table] != after[table] + len(removed[table]) for table in tables):
        _fail("Migration quarantine row conservation failed.")
    summaries = [
        {
            "action": "quarantine_orphan_rows",
            "table": table,
            "count": len(invalid),
            "constraints": sorted(reasons[table]),
        }
        for table, invalid in sorted(removed.items())
        if invalid
    ]
    return before, after, summaries


def prepare_import_source(
    source: Path,
    destination: Path,
    *,
    foreign_keys: list[dict],
    table_columns: dict[str, dict],
    excluded_tables=(),
) -> dict:
    """Return a qualified import source, preserving the complete original.

    Inputs are immutable, checkpointed migration snapshots and native target
    relational metadata. Unrepresentable keys, schema ambiguity and unsupported
    equality fail closed rather than being mistaken for orphan records.
    """
    source = Path(os.path.abspath(source))
    destination = Path(os.path.abspath(destination))
    source_fd = destination_fd = parent_fd = None
    source_connection = destination_connection = None
    created = False
    keep = False
    try:
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
        original_identity = _identity(os.fstat(source_fd))
        if not _regular(os.fstat(source_fd)):
            _fail("Migration source must be a direct single-link regular snapshot.")
        original_sidecars = _sidecars(source)
        original_digest = _digest_fd(source_fd)
        parent_fd = _private_parent(destination)
        parent_identity = _identity(os.fstat(parent_fd))[:2]
        destination_fd = os.open(
            destination.name,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        created = True
        destination_identity = _identity(os.fstat(destination_fd))[:2]
        source_connection = sqlite3.connect(
            source.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        if _identity(source.lstat()) != original_identity:
            _fail("Migration source identity changed while opening.")
        _integrity(source_connection)
        original_schema = _schema(source_connection)
        tables, columns, contracts = _contracts(
            source_connection, foreign_keys, table_columns, set(excluded_tables)
        )
        if not contracts:
            before = {
                table: source_connection.execute(
                    f"SELECT COUNT(*) FROM {_quote(table)}"
                ).fetchone()[0]
                for table in tables
            }
            source_connection.close()
            source_connection = None
            if (
                _identity(source.lstat()) != original_identity
                or _identity(os.fstat(source_fd)) != original_identity
                or _digest_fd(source_fd) != original_digest
                or _sidecars(source) != original_sidecars
            ):
                _fail("Migration original snapshot changed during qualification.")
            return {
                "path": source,
                "normalizations": [],
                "source_unchanged": True,
                "normalization_policy": NORMALIZATION_POLICY,
                "original_snapshot_sha256": original_digest,
                "import_snapshot_sha256": original_digest,
                "original_row_counts": before,
                "import_row_counts": dict(before),
                "quarantined_row_count": 0,
            }
        source_connection.close()
        source_connection = None
        # Copy the held descriptor, not a second path open: path swaps cannot
        # substitute a different SQLite database while preserving the old inode.
        offset = 0
        while block := os.pread(source_fd, 1024 * 1024, offset):
            written = 0
            while written < len(block):
                written += os.pwrite(destination_fd, block[written:], offset + written)
            offset += len(block)
        os.fsync(destination_fd)
        if _digest_fd(destination_fd) != original_digest:
            _fail("Migration source changed while copying its snapshot.")
        destination_connection = sqlite3.connect(destination)
        destination_connection.execute("PRAGMA journal_mode=MEMORY")
        destination_connection.execute("PRAGMA foreign_keys=OFF")
        _integrity(destination_connection)
        if _schema(destination_connection) != original_schema:
            _fail("Migration backup schema differs from its source.")
        before, after, summaries = _quarantine(
            destination_connection, tables, columns, contracts
        )
        _integrity(destination_connection)
        if _schema(destination_connection) != original_schema:
            _fail("Migration normalization changed the source schema.")
        destination_connection.close()
        destination_connection = None
        os.fsync(destination_fd)
        import_digest = _digest_fd(destination_fd) if summaries else original_digest
        if (
            _identity(source.lstat()) != original_identity
            or _identity(os.fstat(source_fd)) != original_identity
            or _digest_fd(source_fd) != original_digest
            or _sidecars(source) != original_sidecars
        ):
            _fail("Migration original snapshot changed during normalization.")
        checked_parent = _private_parent(destination)
        try:
            if _identity(os.fstat(checked_parent))[:2] != parent_identity:
                _fail("Migration private copy directory identity changed.")
        finally:
            os.close(checked_parent)
        if (
            _identity(destination.parent.lstat())[:2] != parent_identity
            or _identity(destination.lstat())[:2] != destination_identity
            or not _regular(os.fstat(destination_fd))
            or not _regular(destination.lstat())
            or stat.S_IMODE(destination.lstat().st_mode) != 0o600
            or destination.lstat().st_uid != os.geteuid()
        ):
            _fail("Migration private import copy identity changed.")
        result = {
            "path": destination if summaries else source,
            "normalizations": summaries,
            "source_unchanged": True,
            "normalization_policy": NORMALIZATION_POLICY,
            "original_snapshot_sha256": original_digest,
            "import_snapshot_sha256": import_digest,
            "original_row_counts": before,
            "import_row_counts": after,
            "quarantined_row_count": sum(item["count"] for item in summaries),
        }
        keep = bool(summaries)
        return result
    except (OSError, sqlite3.Error) as error:
        raise PostgresMigrationNormalizationError(
            "Migration source/copy could not be safely qualified."
        ) from error
    finally:
        if destination_connection is not None:
            destination_connection.close()
        if source_connection is not None:
            source_connection.close()
        if created and not keep and parent_fd is not None:
            # Never unlink a replacement supplied by a competing actor.
            try:
                info = os.stat(
                    destination.name, dir_fd=parent_fd, follow_symlinks=False
                )
                if _identity(info)[:2] == destination_identity and _regular(info):
                    os.unlink(destination.name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        for descriptor in (source_fd, destination_fd, parent_fd):
            if descriptor is not None:
                os.close(descriptor)
