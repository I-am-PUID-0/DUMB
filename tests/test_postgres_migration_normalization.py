"""Source-preserving relational normalization against native target metadata."""

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

from utils import postgres_migration_normalization as normalization


def _foreign(child="Child", parent="Parent", columns=None, parents=None, **extra):
    return {
        "name": f"fk_{child}_{parent}",
        "child_table": child,
        "parent_table": parent,
        "child_columns": columns or ["ParentId"],
        "parent_columns": parents or ["Id"],
        **extra,
    }


class PostgresMigrationNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.root.chmod(0o700)
        self.source = self.root / "source?#.db"
        self.destination = self.root / "normalized.db"

    def database(self, schema, statements=()):
        with sqlite3.connect(self.source) as connection:
            connection.executescript(schema)
            for statement, parameters in statements:
                connection.executemany(statement, parameters)
        with sqlite3.connect(self.source) as connection:
            result = {}
            for (table,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ):
                result[table] = {
                    row[1]: {
                        "data_type": {
                            "INTEGER": "bigint",
                            "TEXT": "text",
                            "BLOB": "bytea",
                            "REAL": "double precision",
                        }.get(row[2], row[2].lower())
                    }
                    for row in connection.execute(f'PRAGMA table_info("{table}")')
                }
        self.columns = result
        self.before = self.source.read_bytes()

    def simple(self, child_type="INTEGER", parent_type="INTEGER", rows=None):
        self.database(
            f'CREATE TABLE "Parent" ("Id" {parent_type} PRIMARY KEY);'
            f'CREATE TABLE "Child" ("Id" INTEGER PRIMARY KEY, "ParentId" {child_type});',
            [
                ('INSERT INTO "Parent" VALUES (?)', [(1,)]),
                (
                    'INSERT INTO "Child" VALUES (?, ?)',
                    rows if rows is not None else [(1, 1), (2, 99)],
                ),
            ],
        )

    def prepare(self, foreign_keys=None, **kwargs):
        return normalization.prepare_import_source(
            self.source,
            self.destination,
            foreign_keys=foreign_keys if foreign_keys is not None else [_foreign()],
            table_columns=kwargs.pop("table_columns", self.columns),
            **kwargs,
        )

    def assert_preserved(self):
        self.assertEqual(self.before, self.source.read_bytes())

    def assert_refused(self, callback=None):
        with self.assertRaises(normalization.PostgresMigrationNormalizationError):
            (callback or self.prepare)()
        self.assert_preserved()
        self.assertFalse(self.destination.exists())

    def test_valid_source_returns_original_and_removes_unneeded_copy(self):
        self.simple(rows=[(1, 1), (2, None)])
        result = self.prepare()
        self.assertEqual(result["path"], self.source)
        self.assertEqual(result["normalizations"], [])
        self.assertTrue(result["source_unchanged"])
        self.assertEqual(result["quarantined_row_count"], 0)
        self.assertEqual(
            result["original_snapshot_sha256"],
            hashlib.sha256(self.before).hexdigest(),
        )
        self.assertEqual(
            result["original_snapshot_sha256"], result["import_snapshot_sha256"]
        )
        self.assertFalse(self.destination.exists())
        self.assert_preserved()

    def test_orphan_is_quarantined_in_private_copy_with_conservation(self):
        self.simple()
        result = self.prepare()
        self.assertEqual(result["path"], self.destination)
        self.assertEqual(
            result["normalization_policy"], normalization.NORMALIZATION_POLICY
        )
        self.assertEqual(
            result["normalizations"],
            [
                {
                    "action": "quarantine_orphan_rows",
                    "table": "Child",
                    "count": 1,
                    "constraints": ["fk_Child_Parent"],
                }
            ],
        )
        self.assertEqual(result["original_row_counts"]["Child"], 2)
        self.assertEqual(result["import_row_counts"]["Child"], 1)
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o600)
        self.assertEqual(
            result["import_snapshot_sha256"],
            hashlib.sha256(self.destination.read_bytes()).hexdigest(),
        )
        self.assert_preserved()

    def test_multiple_foreign_keys_count_same_row_once(self):
        self.database(
            "CREATE TABLE Parent(Id INTEGER PRIMARY KEY);"
            "CREATE TABLE Other(Id INTEGER PRIMARY KEY);"
            "CREATE TABLE Child(Id INTEGER PRIMARY KEY, ParentId INTEGER, OtherId INTEGER);",
            [
                ("INSERT INTO Parent VALUES (?)", [(1,)]),
                ("INSERT INTO Other VALUES (?)", [(1,)]),
                ("INSERT INTO Child VALUES (?,?,?)", [(1, 99, 99), (2, 1, 1)]),
            ],
        )
        result = self.prepare(
            [_foreign(), _foreign(parent="Other", columns=["OtherId"])]
        )
        self.assertEqual(result["quarantined_row_count"], 1)
        self.assertEqual(
            result["normalizations"][0]["constraints"],
            ["fk_Child_Other", "fk_Child_Parent"],
        )
        self.assert_preserved()

    def test_fixed_point_removes_dependent_chain_but_preserves_cycles_and_self_links(
        self,
    ):
        self.database(
            "CREATE TABLE Node(Id INTEGER PRIMARY KEY, ParentId INTEGER);",
            [
                (
                    "INSERT INTO Node VALUES (?,?)",
                    [(1, 99), (2, 1), (3, 4), (4, 3), (5, 5), (6, None)],
                )
            ],
        )
        result = self.prepare([_foreign(child="Node", parent="Node")])
        self.assertEqual(result["quarantined_row_count"], 2)
        with sqlite3.connect(result["path"]) as connection:
            self.assertEqual(
                connection.execute("SELECT Id FROM Node ORDER BY Id").fetchall(),
                [(3,), (4,), (5,), (6,)],
            )
        self.assert_preserved()

    def test_composite_match_simple_exempts_partial_nulls(self):
        self.database(
            "CREATE TABLE Parent(A INTEGER, B INTEGER, PRIMARY KEY(A,B));"
            "CREATE TABLE Child(Id INTEGER PRIMARY KEY,A INTEGER,B INTEGER);",
            [
                ("INSERT INTO Parent VALUES (?,?)", [(1, 2)]),
                (
                    "INSERT INTO Child VALUES (?,?,?)",
                    [(1, 1, 2), (2, None, 9), (3, None, None), (4, 1, 9)],
                ),
            ],
        )
        result = self.prepare([_foreign(columns=["A", "B"], parents=["A", "B"])])
        self.assertEqual(result["quarantined_row_count"], 1)
        self.assertEqual(result["import_row_counts"]["Child"], 3)
        self.assert_preserved()

    def test_composite_match_full_quarantines_partial_but_not_all_nulls(self):
        self.database(
            "CREATE TABLE Parent(A INTEGER, B INTEGER, PRIMARY KEY(A,B));"
            "CREATE TABLE Child(Id INTEGER PRIMARY KEY,A INTEGER,B INTEGER);",
            [
                ("INSERT INTO Parent VALUES (?,?)", [(1, 2)]),
                (
                    "INSERT INTO Child VALUES (?,?,?)",
                    [(1, 1, 2), (2, None, 9), (3, None, None), (4, 1, 9)],
                ),
            ],
        )
        result = self.prepare(
            [_foreign(columns=["A", "B"], parents=["A", "B"], match_type="f")]
        )
        self.assertEqual(result["quarantined_row_count"], 2)
        self.assertEqual(result["import_row_counts"]["Child"], 2)
        self.assert_preserved()

    def test_no_id_duplicate_rows_and_without_rowid_composite_keys(self):
        self.database(
            "CREATE TABLE Parent(Id INTEGER PRIMARY KEY);"
            "CREATE TABLE Child(ParentId INTEGER, Payload TEXT);"
            "CREATE TABLE Keyed(A TEXT,B INTEGER,ParentId INTEGER,PRIMARY KEY(A,B)) WITHOUT ROWID;",
            [
                ("INSERT INTO Parent VALUES (?)", [(1,)]),
                (
                    "INSERT INTO Child VALUES (?,?)",
                    [(1, "kept"), (99, "same"), (99, "same")],
                ),
                ("INSERT INTO Keyed VALUES (?,?,?)", [("a", 1, 99), ("b", 2, 1)]),
            ],
        )
        result = self.prepare([_foreign(), _foreign(child="Keyed")])
        self.assertEqual(result["quarantined_row_count"], 3)
        self.assertEqual(
            result["import_row_counts"], {"Parent": 1, "Child": 1, "Keyed": 1}
        )
        self.assert_preserved()

    def test_incomplete_schema_or_foreign_key_metadata_fails_closed(self):
        self.simple()
        variants = [
            {"child_columns": ["ParentId", "Id"]},
            {"parent_columns": []},
            {"child_columns": ["Absent"]},
            {"parent_table": "Absent"},
            {"child_columns": ["ParentId", "ParentId"], "parent_columns": ["Id", "Id"]},
            {"match_type": "PARTIAL"},
        ]
        for change in variants:
            with self.subTest(change=change):
                foreign_key = _foreign()
                foreign_key.update(change)
                self.assert_refused(lambda: self.prepare([foreign_key]))
        columns = deepcopy(self.columns)
        columns["Child"].pop("ParentId")
        self.assert_refused(lambda: self.prepare(table_columns=columns))
        columns = deepcopy(self.columns)
        columns["Absent"] = {}
        self.assert_refused(lambda: self.prepare(table_columns=columns))

    def test_source_sqlite_nocase_does_not_hide_postgres_text_orphans(self):
        self.database(
            "CREATE TABLE Parent(Id TEXT COLLATE NOCASE PRIMARY KEY);"
            "CREATE TABLE Child(Id INTEGER PRIMARY KEY,ParentId TEXT COLLATE NOCASE);",
            [
                ("INSERT INTO Parent VALUES (?)", [("Alpha",)]),
                ("INSERT INTO Child VALUES (?,?)", [(1, "Alpha"), (2, "alpha")]),
            ],
        )
        result = self.prepare()
        self.assertEqual(result["quarantined_row_count"], 1)
        self.assert_preserved()

    def test_target_integer_representation_equates_exact_numeric_strings_only(self):
        self.simple(child_type="TEXT", parent_type="TEXT", rows=[(1, "001")])
        self.columns["Child"]["ParentId"]["data_type"] = "bigint"
        self.columns["Parent"]["Id"]["data_type"] = "integer"
        result = self.prepare()
        self.assertEqual(result["quarantined_row_count"], 0)
        self.assert_preserved()

    def test_target_text_does_not_equate_numeric_looking_strings(self):
        self.simple(child_type="TEXT", parent_type="TEXT", rows=[(1, "001")])
        result = self.prepare()
        self.assertEqual(result["quarantined_row_count"], 1)
        self.assert_preserved()

    def test_float_integer_coercion_range_and_unsupported_equality_are_refused(self):
        self.simple(child_type="REAL", rows=[(1, 1.0)])
        self.columns["Child"]["ParentId"]["data_type"] = "bigint"
        self.assert_refused()
        for metadata in (
            {"data_type": "double precision"},
            {"data_type": "character"},
            {"data_type": "text", "collation_name": "custom_ci"},
            {"data_type": "text", "collation_is_deterministic": False},
            {"data_type": "text", "collation_name": "C", "collation_schema": "custom"},
            {"data_type": "bigint", "domain_name": "custom_domain"},
            {"data_type": "numeric", "numeric_precision": 10, "numeric_scale": 2},
        ):
            with self.subTest(metadata=metadata):
                columns = deepcopy(self.columns)
                columns["Child"]["ParentId"] = metadata
                self.assert_refused(lambda: self.prepare(table_columns=columns))

    def test_target_only_columns_and_no_foreign_keys_do_not_copy_payloads(self):
        self.simple()
        self.columns["Child"]["GeneratedExtra"] = {
            "data_type": "text",
            "is_generated": "ALWAYS",
        }
        with patch.object(normalization.os, "pwrite") as write:
            result = self.prepare([])
        write.assert_not_called()
        self.assertEqual(result["path"], self.source)
        self.assertFalse(self.destination.exists())
        self.assert_preserved()

    def test_only_foreign_key_columns_are_projected_not_payloads_or_unrelated_tables(
        self,
    ):
        self.simple()
        with sqlite3.connect(self.source) as connection:
            connection.executescript(
                "ALTER TABLE Child ADD COLUMN Payload BLOB;"
                "CREATE TABLE Unrelated(Payload BLOB);"
                "INSERT INTO Unrelated VALUES(zeroblob(100000));"
            )
        self.columns["Child"]["Payload"] = {"data_type": "bytea"}
        self.columns["Unrelated"] = {"Payload": {"data_type": "bytea"}}
        self.before = self.source.read_bytes()
        original = normalization._rows
        projected = {}

        def collect(connection, table, columns, selected):
            projected[table] = selected
            return original(connection, table, columns, selected)

        with patch.object(normalization, "_rows", side_effect=collect):
            result = self.prepare()
        self.assertEqual(projected, {"Child": ["ParentId"], "Parent": ["Id"]})
        self.assertEqual(result["import_row_counts"]["Unrelated"], 1)
        self.assert_preserved()

    def test_non_public_reference_is_not_treated_as_missing_source_parent(self):
        self.simple()
        self.assert_refused(lambda: self.prepare([_foreign(parent_schema="external")]))

    def test_out_of_range_integer_refused_instead_of_quarantined(self):
        self.simple(rows=[(1, 32768)])
        self.columns["Child"]["ParentId"]["data_type"] = "smallint"
        self.assert_refused()

    def test_uuid_boolean_exact_decimal_and_binary_keys(self):
        fixtures = [
            (
                "text",
                "uuid",
                "AA000000-0000-0000-0000-000000000001",
                "aa000000-0000-0000-0000-000000000001",
            ),
            ("text", "boolean", "true", "1"),
            ("text", "numeric", "1.000", "1e0"),
            ("blob", "bytea", b"\x00\x01", b"\x00\x01"),
        ]
        for sql_type, target_type, parent, child in fixtures:
            with self.subTest(target_type=target_type):
                if self.source.exists():
                    self.source.unlink()
                self.database(
                    f"CREATE TABLE Parent(Id {sql_type.upper()} PRIMARY KEY);"
                    f"CREATE TABLE Child(Id INTEGER PRIMARY KEY,ParentId {sql_type.upper()});",
                    [
                        ("INSERT INTO Parent VALUES (?)", [(parent,)]),
                        ("INSERT INTO Child VALUES (?,?)", [(1, child)]),
                    ],
                )
                self.columns["Parent"]["Id"]["data_type"] = target_type
                self.columns["Child"]["ParentId"]["data_type"] = target_type
                self.assertEqual(self.prepare()["quarantined_row_count"], 0)
                self.assert_preserved()

    def test_native_trigger_side_effects_are_suppressed_and_schema_restored(self):
        self.simple()
        with sqlite3.connect(self.source) as connection:
            connection.executescript(
                "CREATE TABLE Important(Id INTEGER PRIMARY KEY);"
                "INSERT INTO Important VALUES(1);"
                "CREATE TRIGGER unsafe_cleanup AFTER DELETE ON Child BEGIN DELETE FROM Important; END;"
            )
        self.columns["Important"] = {"Id": {"data_type": "bigint"}}
        self.before = self.source.read_bytes()
        result = self.prepare()
        self.assertEqual(result["import_row_counts"]["Important"], 1)
        with sqlite3.connect(result["path"]) as connection:
            self.assertIsNotNone(
                connection.execute(
                    "SELECT sql FROM sqlite_master WHERE name='unsafe_cleanup'"
                ).fetchone()
            )
        self.assert_preserved()

    def test_excluded_native_derived_tables_are_preserved_not_imported(self):
        self.simple()
        with sqlite3.connect(self.source) as connection:
            connection.executescript(
                "CREATE TABLE Derived(Value TEXT);INSERT INTO Derived VALUES('private');"
            )
        self.before = self.source.read_bytes()
        result = self.prepare(excluded_tables={"Derived"})
        self.assertNotIn("Derived", result["original_row_counts"])
        with sqlite3.connect(result["path"]) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM Derived").fetchone()[0], 1
            )
        self.assert_preserved()

    def test_existing_destination_symlink_and_hardlink_are_never_overwritten(self):
        self.simple()
        for kind in ("file", "symlink", "hardlink"):
            with self.subTest(kind=kind):
                if kind == "file":
                    self.destination.write_bytes(b"private-existing")
                elif kind == "symlink":
                    self.destination.symlink_to(self.source)
                else:
                    os.link(self.source, self.destination)
                with self.assertRaises(
                    normalization.PostgresMigrationNormalizationError
                ):
                    self.prepare()
                self.assertTrue(os.path.lexists(self.destination))
                self.assert_preserved()
                self.destination.unlink()

    def test_symlink_or_linked_source_is_refused(self):
        self.simple()
        actual = self.root / "actual.db"
        self.source.rename(actual)
        self.source.symlink_to(actual)
        self.assert_refused()
        self.source.unlink()
        os.link(actual, self.source)
        self.assert_refused()

    def test_destination_parent_requires_private_direct_directory(self):
        self.simple()
        self.root.chmod(0o755)
        self.assert_refused()
        self.root.chmod(0o700)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.destination = alias / "normalized.db"
        self.assert_refused()

    def test_empty_wal_and_safe_shm_are_preserved_but_active_wal_refused(self):
        self.simple()
        wal, shm = Path(str(self.source) + "-wal"), Path(str(self.source) + "-shm")
        wal.write_bytes(b"")
        shm.write_bytes(bytes(32768))
        result = self.prepare()
        self.assertEqual(result["quarantined_row_count"], 1)
        self.assertEqual(wal.read_bytes(), b"")
        self.assertEqual(shm.read_bytes(), bytes(32768))
        self.assert_preserved()
        self.destination.unlink()
        wal.write_bytes(b"active-writes")
        self.assert_refused()

    def test_source_change_during_normalization_fails_without_reverting_external_write(
        self,
    ):
        self.simple()
        original = normalization._quarantine

        def changed(*args):
            result = original(*args)
            with sqlite3.connect(self.source) as connection:
                connection.execute("INSERT INTO Parent VALUES (777)")
            return result

        with patch.object(normalization, "_quarantine", side_effect=changed):
            with self.assertRaises(normalization.PostgresMigrationNormalizationError):
                self.prepare()
        self.assertFalse(self.destination.exists())
        with sqlite3.connect(self.source) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM Parent").fetchone()[0], 2
            )

    def test_destination_swap_is_refused_and_replacement_is_not_unlinked(self):
        self.simple()
        original = normalization._quarantine

        def swapped(*args):
            result = original(*args)
            self.destination.unlink()
            self.destination.write_bytes(b"replacement-must-survive")
            return result

        with patch.object(normalization, "_quarantine", side_effect=swapped):
            with self.assertRaises(normalization.PostgresMigrationNormalizationError):
                self.prepare()
        self.assertEqual(self.destination.read_bytes(), b"replacement-must-survive")
        self.assert_preserved()

    def test_diagnostics_contain_no_row_values(self):
        self.simple(child_type="TEXT", rows=[(1, "private-invalid-integer")])
        self.columns["Child"]["ParentId"]["data_type"] = "bigint"
        with self.assertRaises(
            normalization.PostgresMigrationNormalizationError
        ) as raised:
            self.prepare()
        self.assertNotIn("private-invalid-integer", str(raised.exception))
        self.assert_preserved()


if __name__ == "__main__":
    unittest.main()
