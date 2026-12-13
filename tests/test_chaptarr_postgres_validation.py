"""Read-only native-contract tests without controller, network or setup imports."""

import ast
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from email.message import Message
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from typing import Any
import unittest
from unittest.mock import MagicMock, Mock, call, patch
from urllib.request import HTTPHandler, Request, build_opener
from urllib.response import addinfourl

from utils import chaptarr_postgres_validation as validation


@contextmanager
def _module_stub(name, **attributes):
    """Restore both import caches: full discovery must not inherit these doubles."""
    module = ModuleType(name)
    module.__dict__.update(attributes)
    package_name, _, attribute = name.rpartition(".")
    package = sys.modules[package_name]
    with patch.dict(sys.modules, {name: module}):
        with patch.object(package, attribute, module, create=True):
            yield module


def _database(path, *, versions=(200, 100), fts=False, legacy_affinity=False):
    with sqlite3.connect(path) as connection:
        schema = (
            'CREATE TABLE "VersionInfo" ("Version" BIGINT NOT NULL, "AppliedOn" TEXT);'
            'CREATE TABLE "Parent" ("Key" TEXT PRIMARY KEY, "Name" TEXT NOT NULL);'
            'CREATE TABLE "Child" ("Token" TEXT PRIMARY KEY, "ParentKey" TEXT, "Payload" TEXT NOT NULL);'
            'CREATE TABLE "Pairs" ("LeftKey" TEXT, "RightKey" TEXT, PRIMARY KEY ("RightKey", "LeftKey"));'
            'CREATE TABLE "HttpResponse" ("CacheKey" TEXT, "ResponseBody" TEXT);'
        )
        if legacy_affinity:
            schema = schema.replace(
                '"Name" TEXT NOT NULL', '"Name" VARCHAR(255) NOT NULL'
            )
        connection.executescript(schema)
        connection.executemany(
            'INSERT INTO "VersionInfo" VALUES (?, ?)',
            [(value, "private-ledger-description") for value in versions],
        )
        connection.execute(
            'INSERT INTO "Parent" VALUES (?, ?)', ("parent", "private-parent-name")
        )
        connection.execute(
            'INSERT INTO "Child" VALUES (?, ?, ?)',
            ("child", "parent", "private-child-body"),
        )
        connection.execute('INSERT INTO "Pairs" VALUES (?, ?)', ("left", "right"))
        connection.execute(
            'INSERT INTO "HttpResponse" VALUES (?, ?)',
            ("private-cache-key", "private-http-body"),
        )
        if fts:
            connection.execute('CREATE VIRTUAL TABLE "BookSearch" USING fts5("Text")')
            connection.execute(
                'INSERT INTO "BookSearch" VALUES (?)', ("private-search-body",)
            )
    return path


def _target(contract):
    return {
        "tables": {
            name: {column["name"]: {"data_type": "text"} for column in table["columns"]}
            for name, table in contract["tables"].items()
        },
        "primary_keys": {
            name: [
                column["name"]
                for column in sorted(table["columns"], key=lambda value: value["pk"])
                if column["pk"]
            ]
            for name, table in contract["tables"].items()
        },
        "foreign_keys": [],
        "ledger": list(contract["ledger"]),
    }


class _CoreError(RuntimeError):
    pass


class _CatalogCursor:
    def __init__(self, contract):
        self.contract = contract
        self.executed = []
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement):
        self.executed.append(statement)
        if "information_schema.tables" in statement:
            self.rows = [(name,) for name in sorted(self.contract["tables"])]
        elif "FROM pg_index" in statement:
            self.rows = list(self.contract["primary_keys"].items())
        elif 'public."VersionInfo"' in statement:
            self.rows = [(version,) for version in self.contract["ledger"]]
        else:
            raise AssertionError("Unexpected PostgreSQL query in a read-only contract")

    def fetchall(self):
        return self.rows


class _CatalogConnection:
    def __init__(self, contract):
        self.catalog_cursor = _CatalogCursor(contract)
        self.closed = False

    def cursor(self):
        return self.catalog_cursor

    def close(self):
        self.closed = True


class _RecordedHttp(HTTPHandler):
    """Exercise urllib's real redirect processing without opening any socket."""

    def __init__(self, *, provider="Postgres", redirect=None, ping=None, status=None):
        super().__init__()
        self.provider = provider
        self.redirect = redirect
        self.ping = {"status": "OK"} if ping is None else ping
        self.status = {"databaseType": provider} if status is None else status
        self.requests = []

    def http_open(self, request):
        self.requests.append(request)
        headers = Message()
        headers["Content-Type"] = "application/json"
        is_ping = request.full_url.endswith("/chaptarr/ping")
        location = "http://example.invalid/credential-sink"
        if self.redirect == ("ping" if is_ping else "status"):
            headers["Location"] = location
            response = addinfourl(BytesIO(b"{}"), headers, request.full_url, 302)
            response.msg = "Found"
            return response
        payload = self.ping if is_ping else self.status
        response = addinfourl(
            BytesIO(json.dumps(payload).encode()), headers, request.full_url, 200
        )
        response.msg = "OK"
        return response


class ChaptarrPostgresValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-chaptarr-contract-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.paths = {
            name: str(self.state / filename)
            for name, filename in (
                ("main", "chaptarr.db"),
                ("log", "logs.db"),
                ("cache", "cache.db"),
                ("staging", "staging.db"),
            )
        }
        self.ready = Mock(return_value=True)
        # Do not patch shared stdlib module objects used by other suite threads.
        for name in ("os", "socket", "subprocess", "sqlite3", "time"):
            facade = ModuleType("chaptarr_test_" + name)
            facade.__dict__.update(vars(getattr(validation, name)))
            self.enterContext(patch.object(validation, name, facade))
        self.enterContext(
            _module_stub("utils.chaptarr_installer", chaptarr_runtime_ready=self.ready)
        )
        self.enterContext(
            _module_stub(
                "utils.chaptarr_postgres",
                chaptarr_sqlite_paths=lambda config: {
                    name: str(Path(config["config_dir"]) / Path(path).name)
                    for name, path in self.paths.items()
                },
                chaptarr_postgres_environment=Mock(return_value={}),
            )
        )
        # A missing test double must fail, never start the live controller/probe.
        for owner, name in (
            (validation, "_core"),
            (validation, "build_opener"),
            (validation.subprocess, "Popen"),
            (validation.os, "killpg"),
            (validation.socket, "socket"),
            (validation.socket, "create_connection"),
        ):
            self.enterContext(
                patch.object(
                    owner, name, side_effect=AssertionError("Unmocked live boundary")
                )
            )

    def source_pair(self, **options):
        source = _database(self.root / "source.sqlite", **options)
        canonical = _database(self.root / "canonical.sqlite", **options)
        return source, canonical, _target(validation.sqlite_contract(canonical))

    def check_contract(self, source, canonical, target):
        with patch.object(
            validation, "postgres_contract", return_value=deepcopy(target)
        ):
            return validation.validate_import_contract(
                source, canonical, {}, "fixture-db"
            )

    def runtime(self):
        runtime = self.root / "runtime"
        runtime.mkdir()
        (runtime / ".dumb-chaptarr.json").write_text(
            json.dumps({"version": "0.9.1000", "commit_sha": "a" * 40})
        )
        for name in (
            "Chaptarr.dll",
            "Chaptarr.Core.dll",
            "Chaptarr.runtimeconfig.json",
            "Chaptarr.deps.json",
            "libe_sqlite3.so",
            "dotnet/dotnet",
            "dotnet/shared/10.0/System.Private.CoreLib.dll",
            "dotnet/host/fxr/10.0/libhostfxr.so",
        ):
            path = runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"runtime-fixture")
        return runtime

    def health(
        self,
        recorder,
        *,
        key="fixture-native-api-key",
        expected="postgres",
        runtime=None,
        config_dir=None,
        bind_paths=True,
    ):
        runtime = runtime or self.root / "health-runtime"
        runtime.mkdir(exist_ok=True)
        config_dir = config_dir or self.state
        instance = {
            "config_dir": str(config_dir),
            "runtime_dir": str(runtime),
            "port": 8789,
            "env": {},
        }
        if bind_paths and isinstance(recorder.status, dict):
            recorder.status.setdefault("appData", str(config_dir.resolve()))
            recorder.status.setdefault("startupPath", str(runtime.resolve()))
        if key:
            instance["env"]["Chaptarr__Auth__ApiKey"] = key
        actual_builder = build_opener
        with patch.object(
            validation,
            "build_opener",
            side_effect=lambda *handlers: actual_builder(*handlers, recorder),
        ) as builder:
            result = validation.application_health(instance, expected_provider=expected)
        return result, builder

    def test_absent_store_has_no_fingerprint_and_is_never_created(self):
        absent = self.state / "missing.sqlite"
        with patch.object(validation.sqlite3, "connect") as connect:
            contract = validation.sqlite_contract(absent)
        connect.assert_not_called()
        self.assertFalse(absent.exists())
        self.assertFalse(contract["present"])
        self.assertIsNone(contract["physical_identity"])
        self.assertIsNone(contract["fingerprint"])

    def test_symlink_hardlink_and_directory_sources_are_refused_before_open(self):
        original = _database(self.root / "original.sqlite")
        linked = self.root / "linked.sqlite"
        linked.symlink_to(original)
        hardlink = self.root / "hardlink.sqlite"
        os.link(original, hardlink)
        for path in (linked, hardlink, original, self.state):
            with (
                self.subTest(path=path.name),
                patch.object(validation.sqlite3, "connect") as connect,
            ):
                with self.assertRaises(validation.ChaptarrMigrationValidationError):
                    validation.sqlite_contract(path)
                connect.assert_not_called()

    def test_contract_separates_fts_from_ordinary_tables_and_never_returns_row_bodies(
        self,
    ):
        source = _database(self.root / "search.sqlite", fts=True)
        before = source.read_bytes()
        contract = validation.sqlite_contract(source)
        self.assertEqual([100, 200], contract["ledger"])
        self.assertEqual(
            {"VersionInfo", "Parent", "Child", "Pairs", "HttpResponse"},
            set(contract["tables"]),
        )
        self.assertIn("BookSearch", contract["derived_tables"])
        self.assertIn("BookSearch_data", contract["derived_tables"])
        self.assertNotIn("BookSearch_data", contract["tables"])
        for value in (
            "private-child-body",
            "private-parent-name",
            "private-http-body",
            "private-search-body",
            "private-ledger-description",
        ):
            self.assertNotIn(value, json.dumps(contract))
        self.assertEqual(before, source.read_bytes())

    def test_reused_ledger_ids_do_not_hide_column_changes(self):
        source, canonical, target = self.source_pair()
        before = validation.sqlite_contract(source)
        with sqlite3.connect(source) as connection:
            connection.execute('ALTER TABLE "Child" ADD COLUMN "NewColumn" TEXT')
        after = validation.sqlite_contract(source)
        self.assertEqual(before["ledger"], after["ledger"])
        self.assertNotEqual(before["fingerprint"], after["fingerprint"])
        with self.assertRaisesRegex(
            validation.ChaptarrMigrationValidationError, "canonical schema"
        ):
            self.check_contract(source, canonical, target)

    def test_generated_ordinary_columns_are_refused_not_silently_omitted(self):
        for kind in ("VIRTUAL", "STORED"):
            path = self.root / ("generated-" + kind.lower() + ".sqlite")
            with sqlite3.connect(path) as connection:
                connection.execute(
                    'CREATE TABLE "Generated" ("Payload" TEXT, "Derived" TEXT '
                    'GENERATED ALWAYS AS (upper("Payload")) ' + kind + ")"
                )
            with (
                self.subTest(kind=kind),
                self.assertRaises(validation.ChaptarrMigrationValidationError),
            ):
                validation.sqlite_contract(path)

    def test_unknown_noninternal_trigger_changes_the_contract(self):
        source, canonical, target = self.source_pair()
        before = validation.sqlite_contract(source)["fingerprint"]
        with sqlite3.connect(source) as connection:
            connection.execute(
                'CREATE TRIGGER "UnknownBehavior" AFTER INSERT ON "Parent" BEGIN SELECT 1; END'
            )
        self.assertNotEqual(before, validation.sqlite_contract(source)["fingerprint"])
        with self.assertRaises(validation.ChaptarrMigrationValidationError):
            self.check_contract(source, canonical, target)

    def test_changed_trigger_index_or_view_definitions_are_not_qualified(self):
        definitions = (
            (
                "trigger",
                'CREATE TRIGGER "NativeBehavior" AFTER INSERT ON "Parent" BEGIN SELECT 1; END',
                'DROP TRIGGER "NativeBehavior"',
                'CREATE TRIGGER "NativeBehavior" AFTER INSERT ON "Parent" BEGIN SELECT 2; END',
            ),
            (
                "index",
                'CREATE INDEX "NativeNameIndex" ON "Parent" ("Name")',
                'DROP INDEX "NativeNameIndex"',
                'CREATE INDEX "NativeNameIndex" ON "Parent" ("Name" COLLATE NOCASE)',
            ),
            (
                "view",
                'CREATE VIEW "NativeNames" AS SELECT "Key", "Name" FROM "Parent"',
                'DROP VIEW "NativeNames"',
                'CREATE VIEW "NativeNames" AS SELECT "Key", lower("Name") AS "Name" FROM "Parent"',
            ),
        )
        for kind, original, remove, changed in definitions:
            source = _database(self.root / ("source-" + kind + ".sqlite"))
            canonical = _database(self.root / ("canonical-" + kind + ".sqlite"))
            for path in (source, canonical):
                with sqlite3.connect(path) as connection:
                    connection.execute(original)
            target = _target(validation.sqlite_contract(canonical))
            before = validation.sqlite_contract(source)
            self.check_contract(source, canonical, target)
            with sqlite3.connect(source) as connection:
                connection.execute(remove)
                connection.execute(changed)
            after = validation.sqlite_contract(source)
            with self.subTest(kind=kind):
                self.assertEqual(before["ledger"], after["ledger"])
                self.assertNotEqual(before["fingerprint"], after["fingerprint"])
                with self.assertRaises(validation.ChaptarrMigrationValidationError):
                    self.check_contract(source, canonical, target)

    def test_virtual_parent_definition_changes_are_detected_with_same_shadow_names(
        self,
    ):
        source, canonical, target = self.source_pair(fts=True)
        before = validation.sqlite_contract(source)
        with sqlite3.connect(source) as connection:
            connection.execute('DROP TABLE "BookSearch"')
            connection.execute(
                'CREATE VIRTUAL TABLE "BookSearch" USING fts5("Text", tokenize="porter")'
            )
        after = validation.sqlite_contract(source)
        self.assertEqual(before["derived_tables"], after["derived_tables"])
        self.assertNotEqual(before["fingerprint"], after["fingerprint"])
        with self.assertRaises(validation.ChaptarrMigrationValidationError):
            self.check_contract(source, canonical, target)

    def test_legacy_declared_types_retain_semantic_affinity_compatibility(self):
        source = _database(self.root / "legacy.sqlite", legacy_affinity=True)
        canonical = _database(self.root / "canonical.sqlite")
        contract = validation.sqlite_contract(canonical)
        self.assertEqual(
            contract["fingerprint"], validation.sqlite_contract(source)["fingerprint"]
        )
        self.check_contract(source, canonical, _target(contract))

    def test_invalid_ledger_values_fail_without_disclosing_the_value(self):
        source = _database(
            self.root / "invalid-ledger.sqlite", versions=("private-invalid-migration",)
        )
        with self.assertRaises(validation.ChaptarrMigrationValidationError) as raised:
            validation.sqlite_contract(source)
        self.assertNotIn("private-invalid-migration", str(raised.exception))

    def test_fractional_migration_ids_are_not_truncated_into_valid_ledger_ids(self):
        source = _database(
            self.root / "fractional-ledger.sqlite", versions=(100, 200.5)
        )
        with self.assertRaises(validation.ChaptarrMigrationValidationError):
            validation.sqlite_contract(source)

    def test_duplicate_migration_identifiers_are_refused(self):
        source = _database(self.root / "duplicate-ledger.sqlite", versions=(100, 100))
        with self.assertRaises(validation.ChaptarrMigrationValidationError):
            validation.sqlite_contract(source)

    def test_ordered_ledger_and_text_keys_preserve_non_id_tables(self):
        source, canonical, target = self.source_pair(fts=True)
        result = self.check_contract(source, canonical, target)
        self.assertIn("HttpResponse", result["source_contract"]["tables"])
        self.assertEqual(
            ["RightKey", "LeftKey"], result["target_contract"]["primary_keys"]["Pairs"]
        )
        self.assertIn("VersionInfo", result["excluded_tables"])
        self.assertIn("BookSearch_data", result["excluded_tables"])

    def test_table_column_primary_key_and_ledger_mismatches_are_refused(self):
        source, canonical, original = self.source_pair()
        variants = []
        target = deepcopy(original)
        target["tables"]["Unexpected"] = {}
        variants.append(("table sets", target))
        target = deepcopy(original)
        target["tables"]["Child"].pop("Payload")
        variants.append(("columns", target))
        target = deepcopy(original)
        target["primary_keys"]["Pairs"].reverse()
        variants.append(("primary keys", target))
        target = deepcopy(original)
        target["ledger"] = [100]
        variants.append(("ledgers", target))
        before = source.read_bytes()
        for reason, target in variants:
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(
                    validation.ChaptarrMigrationValidationError, reason
                ),
            ):
                self.check_contract(source, canonical, target)
        self.assertEqual(before, source.read_bytes())

    def test_postgres_only_foreign_keys_refuse_orphans_with_counts_not_bodies(self):
        source, canonical, target = self.source_pair()
        target["foreign_keys"] = [
            {
                "name": "fk_child_parent",
                "child_table": "Child",
                "parent_table": "Parent",
                "child_columns": ["ParentKey"],
                "parent_columns": ["Key"],
            }
        ]
        with sqlite3.connect(source) as connection:
            connection.executemany(
                'INSERT INTO "Child" VALUES (?, ?, ?)',
                [
                    ("orphan-1", "private-missing-parent", "private-orphan-body"),
                    ("orphan-2", "private-missing-parent", "private-orphan-body"),
                ],
            )
        before = source.read_bytes()
        with self.assertRaisesRegex(
            validation.ChaptarrMigrationValidationError, "2 rows"
        ) as raised:
            self.check_contract(source, canonical, target)
        self.assertNotIn("private-missing-parent", str(raised.exception))
        self.assertNotIn("private-orphan-body", str(raised.exception))
        self.assertEqual(before, source.read_bytes())

    def test_workflow_normalizes_all_target_references_on_a_private_copy(self):
        source, canonical, target = self.source_pair()
        target["foreign_keys"] = [
            {
                "name": "any_native_reference",
                "child_table": "Child",
                "parent_table": "Parent",
                "child_columns": ["ParentKey"],
                "parent_columns": ["Key"],
            }
        ]
        with sqlite3.connect(source) as connection:
            connection.execute(
                'INSERT INTO "Child" VALUES (?, ?, ?)',
                ("unrelated-orphan", "missing-parent", "private-body"),
            )
        before = source.read_bytes()
        destination = self.root / "normalized"
        destination.mkdir(mode=0o700)
        with patch.object(validation, "postgres_contract", return_value=target):
            result = validation.validate_import_contract(
                source,
                canonical,
                {},
                "fixture-db",
                normalized_destination=destination / "import.db",
            )
        self.assertEqual(source.read_bytes(), before)
        self.assertNotEqual(Path(result["import_source"]), source)
        with sqlite3.connect(result["import_source"]) as connection:
            self.assertEqual(
                connection.execute('SELECT "Token" FROM "Child"').fetchall(),
                [("child",)],
            )
        normalization = result["normalization"]
        self.assertEqual(normalization["quarantined_row_count"], 1)
        self.assertEqual(normalization["original_row_counts"]["Child"], 2)
        self.assertEqual(normalization["import_row_counts"]["Child"], 1)
        self.assertNotIn("private-body", json.dumps(normalization, default=str))

    def test_nullable_postgres_foreign_key_and_read_only_sqlite_handle(self):
        source, canonical, target = self.source_pair()
        target["foreign_keys"] = [
            {
                "name": "fk_child_parent",
                "child_table": "Child",
                "parent_table": "Parent",
                "child_columns": ["ParentKey"],
                "parent_columns": ["Key"],
            }
        ]
        with sqlite3.connect(source) as connection:
            connection.execute(
                'INSERT INTO "Child" VALUES (?, NULL, ?)',
                ("nullable", "private-null-body"),
            )
        self.check_contract(source, canonical, target)
        connection = validation._sqlite_open(source)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute('DELETE FROM "Parent"')
        finally:
            connection.close()

    def test_source_swap_during_open_is_refused_and_handle_closed(self):
        source = _database(self.root / "opening.sqlite")
        replacement = _database(self.root / "replacement.sqlite")
        real_connect = sqlite3.connect
        opened = []

        def swapped(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            opened.append(connection)
            os.replace(replacement, source)
            return connection

        with patch.object(validation.sqlite3, "connect", side_effect=swapped):
            with self.assertRaises(validation.ChaptarrMigrationValidationError):
                validation._sqlite_open(source)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_source_swap_during_inspection_cannot_return_a_contract(self):
        source = _database(self.root / "inspecting.sqlite")
        replacement = _database(self.root / "replacement.sqlite")
        real_open = validation._sqlite_open
        opened = []

        class SwapConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, statement):
                cursor = self.connection.execute(statement)
                if statement.startswith('SELECT "Version"'):
                    os.replace(replacement, source)
                return cursor

            def close(self):
                self.connection.close()

        def swapped(path):
            connection = real_open(path)
            opened.append(connection)
            return SwapConnection(connection)

        with patch.object(validation, "_sqlite_open", side_effect=swapped):
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError, "during inspection"
            ):
                validation.sqlite_contract(source)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_postgres_catalog_is_read_only_and_closes_connection(self):
        source = _database(self.root / "catalog.sqlite")
        target = _target(validation.sqlite_contract(source))
        connection = _CatalogConnection(target)
        core = SimpleNamespace(
            _pg_connect=Mock(return_value=connection),
            _postgres_table_columns=Mock(
                side_effect=lambda _connection, table: target["tables"][table]
            ),
            _postgres_foreign_key_specs=Mock(return_value=[]),
        )
        with patch.object(validation, "_core", return_value=core):
            result = validation.postgres_contract(
                {"password": "fixture-only-password"}, "fixture-db"
            )
        self.assertTrue(connection.closed)
        self.assertEqual([100, 200], result["ledger"])
        self.assertTrue(
            all(
                statement.lstrip().startswith("SELECT")
                for statement in connection.catalog_cursor.executed
            )
        )
        self.assertNotIn("fixture-only-password", json.dumps(result))

    def test_result_validation_includes_text_pk_and_no_id_tables(self):
        source = _database(self.root / "results.sqlite")
        target = Mock()
        tables = ["Child", "HttpResponse", "Pairs", "Parent"]
        core = SimpleNamespace(
            _pg_connect=Mock(return_value=target),
            _sqlite_tables=Mock(return_value=tables),
            _validate_primary_key_digests=Mock(
                return_value={name: "digest" for name in ("Child", "Pairs", "Parent")}
            ),
            _validate_full_row_digests=Mock(return_value=4),
            _validate_postgres_foreign_keys=Mock(return_value=[{}]),
            _validate_postgres_sequences=Mock(return_value=[]),
        )
        with patch.object(validation, "_core", return_value=core):
            result = validation.validate_import_result(
                source, {}, "fixture-db", ["VersionInfo"]
            )
        self.assertEqual(
            ["Child", "Pairs", "Parent"],
            core._validate_primary_key_digests.call_args.args[2],
        )
        self.assertEqual(tables, core._validate_full_row_digests.call_args.args[2])
        self.assertEqual(3, result["primary_key_tables"])
        self.assertEqual(4, result["full_row_digests_validated"])
        target.close.assert_called_once()

    def test_failed_postgres_connection_still_closes_the_sqlite_result_handle(self):
        source = _database(self.root / "failed-connect.sqlite")
        connection = validation._sqlite_open(source)
        self.addCleanup(connection.close)
        core = SimpleNamespace(
            _pg_connect=Mock(side_effect=OSError("connection unavailable"))
        )
        with (
            patch.object(validation, "_core", return_value=core),
            patch.object(validation, "_sqlite_open", return_value=connection),
        ):
            with self.assertRaises(OSError):
                validation.validate_import_result(source, {}, "fixture-db", [])
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_runtime_fingerprint_binds_commit_native_libraries_and_private_dotnet(self):
        runtime = self.runtime()
        instance = {"runtime_dir": str(runtime)}
        current = validation.runtime_identity(instance)
        self.assertEqual("a" * 40, current["source_commit"])
        for name in (
            "Chaptarr.Core.dll",
            "libe_sqlite3.so",
            "Chaptarr.deps.json",
            "dotnet/dotnet",
            "dotnet/shared/10.0/System.Private.CoreLib.dll",
            "dotnet/host/fxr/10.0/libhostfxr.so",
        ):
            with self.subTest(payload=name):
                path = runtime / name
                path.write_bytes(path.read_bytes() + b"changed")
                changed = validation.runtime_identity(instance)
                self.assertNotEqual(current["fingerprint"], changed["fingerprint"])
                current = changed
        (runtime / ".dumb-chaptarr.json").write_text(
            json.dumps({"version": "0.9.1000", "commit_sha": "b" * 40})
        )
        self.assertNotEqual(
            current["fingerprint"], validation.runtime_identity(instance)["fingerprint"]
        )

    def test_runtime_requires_complete_managed_identity(self):
        self.ready.return_value = False
        with self.assertRaisesRegex(
            validation.ChaptarrMigrationValidationError, "controller-managed"
        ):
            validation.runtime_identity({"runtime_dir": str(self.root / "absent")})
        self.ready.return_value = True
        runtime = self.runtime()
        for metadata in (
            {"commit_sha": "short", "version": "0.9.1000"},
            {"commit_sha": "a" * 40, "version": "private-invalid-version"},
        ):
            (runtime / ".dumb-chaptarr.json").write_text(json.dumps(metadata))
            with self.assertRaises(
                validation.ChaptarrMigrationValidationError
            ) as raised:
                validation.runtime_identity({"runtime_dir": str(runtime)})
            self.assertNotIn("private-invalid-version", str(raised.exception))

    def test_native_provider_health_uses_headers_not_urls_and_disables_proxies(self):
        recorder = _RecordedHttp(provider="PostgreSQL")
        result, builder = self.health(recorder)
        self.assertTrue(result[0])
        self.assertEqual(
            [
                "http://127.0.0.1:8789/chaptarr/ping",
                "http://127.0.0.1:8789/chaptarr/api/v1/system/status",
            ],
            [request.full_url for request in recorder.requests],
        )
        self.assertEqual(
            "fixture-native-api-key", recorder.requests[1].get_header("X-api-key")
        )
        self.assertTrue(
            all(
                "fixture-native-api-key" not in request.full_url
                for request in recorder.requests
            )
        )
        self.assertEqual({}, builder.call_args.args[0].proxies)
        self.assertIsInstance(builder.call_args.args[1], validation._NoRedirect)

    def test_native_health_refuses_provider_mismatch_and_missing_api_identity(self):
        self.assertFalse(self.health(_RecordedHttp(provider="SQLite"))[0][0])
        recorder = _RecordedHttp()
        result, _ = self.health(recorder, key="")
        self.assertFalse(result[0])
        self.assertEqual(1, len(recorder.requests))

    def test_native_health_binds_both_state_and_runtime_paths(self):
        self.assertFalse(self.health(_RecordedHttp(), bind_paths=False)[0][0])
        for field in ("appData", "startupPath"):
            recorder = _RecordedHttp()
            recorder.status[field] = str(self.root / "different-instance")
            with self.subTest(field=field):
                self.assertFalse(self.health(recorder)[0][0])
        alias = self.root / "state-alias"
        alias.symlink_to(self.state, target_is_directory=True)
        self.assertTrue(self.health(_RecordedHttp(), config_dir=alias)[0][0])

    def test_managed_native_health_binds_version_and_process_start_identity(self):
        runtime = self.runtime()
        payload = {
            "databaseType": "Postgres",
            "appData": str(self.state),
            "startupPath": str(runtime),
            "version": "0.9.1000.0",
            "startTime": datetime.now(timezone.utc).isoformat(),
        }
        self.assertTrue(
            self.health(_RecordedHttp(status=dict(payload)), runtime=runtime)[0][0]
        )
        for change in (
            {"version": "0.9.999.0"},
            {"startTime": None},
            {"startTime": "private-invalid-start"},
            {
                "startTime": (
                    datetime.now(timezone.utc) - timedelta(seconds=10)
                ).isoformat()
            },
        ):
            with self.subTest(field=next(iter(change))):
                result, _ = self.health(
                    _RecordedHttp(status={**payload, **change}), runtime=runtime
                )
                self.assertFalse(result[0])
                self.assertNotIn("private-invalid-start", result[1])

    def test_native_key_is_read_from_the_bounded_direct_xml_file(self):
        (self.state / "config.xml").write_text(
            "<Config><ApiKey> fixture-xml-key </ApiKey></Config>"
        )
        recorder = _RecordedHttp()
        result, _ = self.health(recorder, key="")
        self.assertTrue(result[0])
        self.assertEqual(
            "fixture-xml-key", recorder.requests[1].get_header("X-api-key")
        )
        self.assertTrue(
            all(
                "fixture-xml-key" not in request.full_url
                for request in recorder.requests
            )
        )

    def test_invalid_listener_identity_is_refused_without_network(self):
        for port in (True, False, 0, -1, 65536, "8789", None):
            instance = {
                "config_dir": str(self.state),
                "port": port,
                "env": {"Chaptarr__Auth__ApiKey": "fixture-native-api-key"},
            }
            with self.subTest(port_type=type(port).__name__):
                self.assertFalse(validation.application_health(instance, "postgres")[0])
                with self.assertRaises(validation.ChaptarrMigrationValidationError):
                    validation._listener_open(instance)

    def test_native_health_does_not_follow_ping_or_key_bearing_status_redirects(self):
        for endpoint, count in (("ping", 1), ("status", 2)):
            recorder = _RecordedHttp(redirect=endpoint)
            result, _ = self.health(recorder)
            self.assertFalse(result[0])
            self.assertEqual(count, len(recorder.requests))
            self.assertTrue(
                all(request.host == "127.0.0.1:8789" for request in recorder.requests)
            )

    def test_non_object_native_health_json_is_not_a_provider_proof(self):
        for recorder in (_RecordedHttp(ping=[]), _RecordedHttp(status=[])):
            with self.subTest(endpoint="ping" if recorder.ping == [] else "status"):
                self.assertFalse(self.health(recorder)[0][0])

    def test_native_key_xml_rejects_links_oversize_and_entities_without_a_request(self):
        config = self.state / "config.xml"
        original = self.root / "key.xml"
        original.write_text("<Config><ApiKey>fixture-xml-key</ApiKey></Config>")
        config.symlink_to(original)
        self.assertFalse(self.health(_RecordedHttp(), key="")[0][0])
        config.unlink()
        os.link(original, config)
        self.assertFalse(self.health(_RecordedHttp(), key="")[0][0])
        config.unlink()
        config.write_text("<Config>" + "x" * (64 * 1024) + "</Config>")
        self.assertFalse(self.health(_RecordedHttp(), key="")[0][0])
        config.write_text(
            '<!DOCTYPE Config [<!ENTITY unsafe "private-entity-body">]><Config><ApiKey>&unsafe;</ApiKey></Config>'
        )
        self.assertFalse(self.health(_RecordedHttp(), key="")[0][0])

    def test_native_key_config_swap_during_read_is_refused_without_network(self):
        config = self.state / "config.xml"
        config.write_text("<Config><ApiKey>fixture-old-key</ApiKey></Config>")
        replacement = self.state / "new.xml"
        replacement.write_text("<Config><ApiKey>fixture-new-key</ApiKey></Config>")
        real_read = os.read

        def swapped(descriptor, size):
            raw = real_read(descriptor, size)
            os.replace(replacement, config)
            return raw

        recorder = _RecordedHttp()
        with patch.object(validation.os, "read", side_effect=swapped):
            result, _ = self.health(recorder, key="")
        self.assertFalse(result[0])
        self.assertEqual([], recorder.requests)

    def test_stop_requires_exact_tracked_identity_and_closed_listener(self):
        process = SimpleNamespace(pid=48123)
        handler = Mock()
        core = SimpleNamespace(
            ArrPostgresMigrationError=_CoreError,
            _tracked_process_identity=Mock(return_value=(process, 48123)),
            _stop_exact_tracked_process=Mock(),
        )
        with (
            patch.object(validation, "_core", return_value=core),
            patch.object(validation, "_listener_open", return_value=False),
        ):
            receipt = validation.stop_service(
                handler, "Chaptarr", {"port": 8789}, required=True
            )
        self.assertEqual({"pid": 48123, "process_group": 48123}, receipt)
        core._tracked_process_identity.assert_called_once_with(
            handler, "Chaptarr", required=True
        )
        self.assertEqual(
            (handler, "Chaptarr", process, 48123),
            core._stop_exact_tracked_process.call_args.args,
        )
        handler.stop_process.assert_not_called()

    def test_untracked_or_still_listening_process_cannot_authorize_a_cold_copy(self):
        process = SimpleNamespace(pid=48123)
        core = SimpleNamespace(
            ArrPostgresMigrationError=_CoreError,
            _tracked_process_identity=Mock(return_value=None),
            _stop_exact_tracked_process=Mock(),
        )
        with (
            patch.object(validation, "_core", return_value=core),
            patch.object(validation, "_listener_open", return_value=True),
        ):
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError, "unbound listener"
            ):
                validation.stop_service(Mock(), "Chaptarr", {"port": 8789})
        core._stop_exact_tracked_process.assert_not_called()
        core._tracked_process_identity.return_value = (process, process.pid)
        with (
            patch.object(validation, "_core", return_value=core),
            patch.object(validation, "_listener_open", return_value=True),
            patch.object(validation.time, "monotonic", side_effect=[0, 6]),
        ):
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError, "remained open"
            ):
                validation.stop_service(Mock(), "Chaptarr", {"port": 8789})

    def test_stopped_service_and_identity_mismatch_have_no_fallback_stop(self):
        handler = Mock()
        core = SimpleNamespace(
            ArrPostgresMigrationError=_CoreError,
            _tracked_process_identity=Mock(return_value=None),
            _stop_exact_tracked_process=Mock(),
        )
        with (
            patch.object(validation, "_core", return_value=core),
            patch.object(validation, "_listener_open", return_value=False),
        ):
            self.assertIsNone(
                validation.stop_service(handler, "Chaptarr", {"port": 8789})
            )
        core._tracked_process_identity.side_effect = _CoreError(
            "InfiniDysk PID identity changed"
        )
        with (
            patch.object(validation, "_core", return_value=core),
            patch.object(validation, "_listener_open", return_value=False),
        ):
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError,
                "Chaptarr PID identity changed",
            ):
                validation.stop_service(
                    handler, "Chaptarr", {"port": 8789}, required=True
                )
        core._stop_exact_tracked_process.assert_not_called()
        handler.stop_process.assert_not_called()

    def test_helper_termination_is_scoped_to_its_created_process_group(self):
        child = Mock(pid=48123)
        child.wait.side_effect = [subprocess.TimeoutExpired("fixture-child", 10), 0]
        with patch.object(validation.os, "killpg") as kill:
            validation._stop_helper(child)
        self.assertEqual(
            [call(child.pid, signal.SIGTERM), call(child.pid, signal.SIGKILL)],
            kill.call_args_list,
        )
        self.assertEqual([call(timeout=10), call()], child.wait.call_args_list)

    def test_native_schema_workspace_rejects_symlink_or_wrong_owner_before_spawn(self):
        runtime = self.runtime()
        instance = {"runtime_dir": str(runtime), "config_dir": str(self.state)}
        workspace = self.root / "workspace"
        workspace.mkdir()
        linked = self.root / "linked-workspace"
        linked.symlink_to(workspace, target_is_directory=True)
        with patch.object(validation.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError, "controller-owned"
            ):
                validation.bootstrap_schemas(instance, {}, {}, linked)
            with patch.object(validation.os, "geteuid", return_value=os.geteuid() + 1):
                with self.assertRaisesRegex(
                    validation.ChaptarrMigrationValidationError, "controller-owned"
                ):
                    validation.bootstrap_schemas(instance, {}, {}, workspace)
        spawn.assert_not_called()

    def test_failed_native_schema_child_is_stopped_without_using_original_appdata(self):
        runtime = self.runtime()
        instance = {
            "runtime_dir": str(runtime),
            "config_dir": str(self.state),
            "env": {"UNRELATED_TOKEN": "source-private-token"},
        }
        original = self.state / "operator-state"
        original.write_bytes(b"preserve-native-state")
        workspace = self.root / "workspace"
        workspace.mkdir()
        listener = MagicMock()
        listener.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 43789)
        child = Mock(pid=48123)
        child.poll.return_value = 1
        with (
            patch.object(validation.socket, "socket", return_value=listener),
            patch.object(validation.subprocess, "Popen", return_value=child) as spawn,
            patch.object(validation, "_stop_helper") as stop,
        ):
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError, "isolated schema"
            ):
                validation.bootstrap_schemas(instance, {}, {}, workspace)
        stop.assert_called_once_with(child)
        kwargs = spawn.call_args.kwargs
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(0o077, kwargs["umask"])
        self.assertEqual(
            "/usr/bin/false", kwargs["env"]["Chaptarr__Update__ScriptPath"]
        )
        self.assertNotIn("UNRELATED_TOKEN", kwargs["env"])
        self.assertIn(
            "-data=" + str(workspace / "schema-sqlite"), spawn.call_args.args[0]
        )
        self.assertEqual(b"preserve-native-state", original.read_bytes())

    def test_runtime_change_after_two_schema_helpers_refuses_the_qualification(self):
        runtime = self.runtime()
        instance = {"runtime_dir": str(runtime), "config_dir": str(self.state)}
        identity = validation.runtime_identity(instance)
        workspace = self.root / "workspace"
        workspace.mkdir()
        listener = MagicMock()
        listener.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 43789)
        children = [Mock(pid=48123), Mock(pid=48124)]
        for child in children:
            child.poll.return_value = None
        databases = {role: "fixture-" + role for role in ("main", "log", "cache")}
        with (
            patch.object(
                validation,
                "runtime_identity",
                side_effect=[identity, {**identity, "fingerprint": "changed"}],
            ),
            patch.object(validation.socket, "socket", return_value=listener),
            patch.object(validation.subprocess, "Popen", side_effect=children),
            patch.object(
                validation, "application_health", return_value=(True, "verified")
            ) as health,
            patch.object(validation, "_stop_helper") as stop,
            patch.object(validation, "sqlite_contract", return_value={"present": True}),
            patch.object(
                validation, "postgres_contract", return_value={"tables": {}}
            ) as postgres,
        ):
            with self.assertRaisesRegex(
                validation.ChaptarrMigrationValidationError, "runtime changed"
            ):
                validation.bootstrap_schemas(instance, {}, databases, workspace)
        self.assertEqual([call(child) for child in children], stop.call_args_list)
        self.assertEqual(
            ["sqlite", "postgres"],
            [entry.kwargs["expected_provider"] for entry in health.call_args_list],
        )
        self.assertEqual(3, postgres.call_count)


class ChaptarrNumericDigestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Load the exact pure function/class, not the controller's live imports.
        path = Path(__file__).parents[1] / "utils/arr_postgres_migration.py"
        tree = ast.parse(path.read_text(), filename=str(path))
        names = {
            "ArrPostgresMigrationError",
            "_normalize_digest_value",
            "_sqlite_quick_check",
            "_sqlite_tables",
            "_sqlite_row_counts",
        }
        nodes = [
            node
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names
        ]
        if {node.name for node in nodes} != names:
            raise AssertionError("The numeric validation interface changed")
        namespace = {
            "Any": Any,
            "Decimal": Decimal,
            "InvalidOperation": InvalidOperation,
            "Path": Path,
            "sqlite3": sqlite3,
            "math": math,
        }
        exec(  # noqa: S102 - Exact checked-in pure AST nodes, not caller input.
            compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"),
            namespace,
        )
        cls.normalize = staticmethod(namespace["_normalize_digest_value"])
        cls.error = namespace["ArrPostgresMigrationError"]
        cls.quick_check = staticmethod(namespace["_sqlite_quick_check"])
        cls.row_counts = staticmethod(namespace["_sqlite_row_counts"])

    def test_sqlite_float_and_postgres_decimal_scales_have_equal_digests(self):
        self.assertEqual(
            self.normalize(0.5, "numeric"),
            self.normalize(Decimal("0.50000"), "numeric"),
        )
        self.assertEqual(
            self.normalize("1000.000", "decimal"),
            self.normalize(Decimal("1E3"), "decimal"),
        )
        self.assertEqual(
            self.normalize(Decimal("-0.0000"), "numeric"), self.normalize(0, "numeric")
        )

    def test_low_decimal_context_does_not_collapse_large_distinct_values(self):
        with localcontext() as context:
            context.prec = 6
            first = Decimal("123456789012345678901234567890.123450000")
            same = Decimal("123456789012345678901234567890.12345")
            different = Decimal("123456789012345678901234567890.12346")
            self.assertEqual(
                self.normalize(first, "numeric"), self.normalize(same, "numeric")
            )
            self.assertNotEqual(
                self.normalize(first, "numeric"), self.normalize(different, "numeric")
            )
        self.assertNotEqual(
            self.normalize(0.123456, "numeric"),
            self.normalize(Decimal("0.12346"), "numeric"),
        )

    def test_shared_readonly_sqlite_helpers_use_literal_question_and_fragment_names(
        self,
    ):
        with tempfile.TemporaryDirectory(prefix="dumb-chaptarr-uri-") as directory:
            root = Path(directory)
            source = _database(root / "source?mode=rw#fragment.sqlite")
            decoy = root / "source"
            decoy.write_bytes(b"not-a-sqlite-database")
            before = hashlib.sha256(source.read_bytes()).hexdigest()
            self.assertEqual((True, "ok"), self.quick_check(source))
            self.assertEqual(2, self.row_counts(source)["VersionInfo"])
            self.assertEqual(before, hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual(b"not-a-sqlite-database", decoy.read_bytes())

    def test_nonfinite_or_invalid_numeric_values_fail_without_echoing_data(self):
        for value in (
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            float("inf"),
            "private-invalid-number",
        ):
            with (
                self.subTest(kind=type(value).__name__),
                self.assertRaises(self.error) as raised,
            ):
                self.normalize(value, "numeric")
            self.assertNotIn("private-invalid-number", str(raised.exception))

    def test_double_precision_integer_float_and_signed_zero_are_equivalent(self):
        self.assertEqual(
            self.normalize(0, "double precision"),
            self.normalize(0.0, "double precision"),
        )
        self.assertEqual(
            self.normalize(-0.0, "double precision"),
            self.normalize(0, "double precision"),
        )
        self.assertEqual(
            self.normalize(2**53 + 2, "double precision"),
            self.normalize(float(2**53 + 2), "double precision"),
        )

    def test_double_precision_neighbors_are_distinct_and_lossy_integers_refused(self):
        value = 0.5
        neighbor = math.nextafter(value, math.inf)
        self.assertNotEqual(
            self.normalize(value, "double precision"),
            self.normalize(neighbor, "double precision"),
        )
        for value in (2**53 + 1, -(2**53 + 1)):
            with self.assertRaises(self.error):
                self.normalize(value, "double precision")

    def test_double_precision_nonfinite_and_invalid_data_are_refused(self):
        for value in (float("nan"), math.inf, -math.inf, "private-invalid-float"):
            with (
                self.subTest(kind=type(value).__name__),
                self.assertRaises(self.error) as raised,
            ):
                self.normalize(value, "double precision")
            self.assertNotIn("private-invalid-float", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
