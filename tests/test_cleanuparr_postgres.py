import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils import cleanuparr_postgres as provider


class CleanuparrPostgresTests(unittest.TestCase):
    def test_targeted_sqlite_preparation_never_reconciles_postgres_siblings(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from unittest.mock import Mock

        configuration = {
            "postgres": {"enabled": False},
            "cleanuparr": {
                "instances": {
                    "Replacement": {"enabled": True, "postgres_enabled": False},
                    "Retained": {
                        "enabled": True,
                        "postgres_enabled": True,
                        "env": {"POSTGRES_DB": "custom-retained"},
                    },
                }
            },
        }
        before = deepcopy(configuration)
        manager = SimpleNamespace(config=configuration, save_config=Mock())
        with patch.object(provider, "prepare_cleanuparr_database_config") as prepare:
            self.assertFalse(
                provider.configure_cleanuparr_postgres_runtime(
                    manager, target_instance_name="Replacement"
                )
            )
        prepare.assert_not_called()
        manager.save_config.assert_not_called()
        self.assertEqual(configuration, before)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.instance = {"config_dir": str(self.root), "env": {}}
        self.postgres = {
            "host": "127.0.0.1",
            "port": 5432,
            "user": "test",
            "password": "test-only",
        }
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write_native(self, values):
        (self.root / "cleanuparr.json").write_text(json.dumps(values))

    def test_default_sqlite_does_not_create_any_files(self):
        self.assertEqual(
            provider.cleanuparr_database_selection(self.instance)["provider"], "sqlite"
        )
        self.assertEqual(list(self.root.iterdir()), [])

    def test_native_file_overrides_environment(self):
        self.instance["env"] = {
            "DATABASE_PROVIDER": "postgres",
            "POSTGRES_HOST": "db.example",
        }
        self.write_native({"database_provider": "sqlite"})
        self.assertEqual(
            provider.cleanuparr_database_selection(self.instance)["provider"], "sqlite"
        )

    def test_managed_environment_is_explicit_and_contains_all_native_fields(self):
        self.instance.update(postgres_enabled=True, postgres_database="cleanuparr_test")
        env = provider.cleanuparr_postgres_environment(self.instance, self.postgres)
        self.assertEqual(env["DATABASE_PROVIDER"], "postgres")
        self.assertEqual(env["POSTGRES_DB"], "cleanuparr_test")
        self.assertEqual(env["POSTGRES_PASS"], "test-only")
        self.assertNotIn("POSTGRES_PASSWORD", env)

    def test_checkbox_never_silently_migrates_existing_sqlite(self):
        self.instance.update(postgres_enabled=True)
        (self.root / "cleanuparr.db").write_bytes(b"retained")
        with self.assertRaisesRegex(provider.CleanuparrPostgresError, "rehearsal"):
            provider.prepare_cleanuparr_database_config(self.instance, self.postgres)
        self.assertEqual((self.root / "cleanuparr.db").read_bytes(), b"retained")

    def test_native_conflict_and_extra_connection_overrides_are_refused(self):
        self.instance.update(postgres_enabled=True)
        for values in (
            {"DATABASE_PROVIDER": "sqlite"},
            {"POSTGRES_HOST": "db.example"},
            {"POSTGRES_EXTRA_PARAMS": "Host=db.example"},
        ):
            with self.subTest(values=values):
                self.write_native(values)
                with self.assertRaises(provider.CleanuparrPostgresError):
                    provider.cleanuparr_database_selection(self.instance, self.postgres)

    def test_external_provider_is_preserved_without_exposing_password(self):
        self.write_native(
            {
                "DATABASE_PROVIDER": "postgres",
                "POSTGRES_HOST": "db.example",
                "POSTGRES_PASS": "private-placeholder",
                "POSTGRES_DB": "external",
            }
        )
        selection = provider.cleanuparr_database_selection(self.instance)
        self.assertFalse(selection["managed"])
        self.assertEqual(selection["database"], "external")
        self.assertNotIn("private-placeholder", json.dumps(selection))
        self.assertEqual(provider.cleanuparr_postgres_environment(self.instance), {})

    def test_symlink_hardlink_and_duplicate_native_keys_are_refused(self):
        native = self.root / "cleanuparr.json"
        source = self.root / "source.json"
        source.write_text("{}")
        native.symlink_to(source)
        with self.assertRaises(provider.CleanuparrPostgresError):
            provider.read_cleanuparr_native_config(self.instance)
        native.unlink()
        os.link(source, native)
        with self.assertRaises(provider.CleanuparrPostgresError):
            provider.read_cleanuparr_native_config(self.instance)
        native.unlink()
        native.write_text(
            '{"DATABASE_PROVIDER":"sqlite","database_provider":"postgres"}'
        )
        with self.assertRaises(provider.CleanuparrPostgresError):
            provider.read_cleanuparr_native_config(self.instance)

    def test_explicit_migration_updates_only_provider_preserving_native_settings(self):
        self.instance.update(postgres_database="cleanuparr_test")
        self.write_native(
            {"PORT": 11011, "BASE_PATH": "/cleanuparr", "DATABASE_PROVIDER": "sqlite"}
        )
        provider.apply_cleanuparr_postgres_selection(
            self.instance, self.postgres, enabled=True
        )
        native = provider.read_cleanuparr_native_config(self.instance)
        self.assertEqual(native["PORT"], 11011)
        self.assertEqual(native["BASE_PATH"], "/cleanuparr")
        self.assertEqual(native["DATABASE_PROVIDER"], "postgres")
        self.assertEqual((self.root / "cleanuparr.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            provider.cleanuparr_database_selection(self.instance, self.postgres)[
                "provider"
            ],
            "postgres",
        )

    def test_managed_password_whitespace_survives_native_roundtrip(self):
        self.instance.update(postgres_enabled=True)
        self.postgres["password"] = "  test-only  "
        self.instance["env"] = provider.cleanuparr_postgres_environment(
            self.instance, self.postgres
        )
        self.assertTrue(
            provider.cleanuparr_database_selection(self.instance, self.postgres)[
                "managed"
            ]
        )
        self.assertEqual(self.instance["env"]["POSTGRES_PASS"], "  test-only  ")

    def test_native_fifo_is_rejected_without_blocking(self):
        os.mkfifo(self.root / "cleanuparr.json")
        with self.assertRaises(provider.CleanuparrPostgresError):
            provider.read_cleanuparr_native_config(self.instance)

    def test_publication_never_changes_metadata_through_replaced_leaf(self):
        self.write_native({"PORT": 11011})
        protected = self.root / "protected"
        protected.write_bytes(b"untouched")
        protected.chmod(0o644)
        native = self.root / "cleanuparr.json"
        replace = os.replace

        def swap_after_publication(*args, **kwargs):
            replace(*args, **kwargs)
            native.unlink()
            native.symlink_to(protected)

        with patch.object(provider.os, "replace", side_effect=swap_after_publication):
            provider.write_cleanuparr_native_config(self.instance, {"PORT": 11011})
        self.assertEqual(protected.read_bytes(), b"untouched")
        self.assertEqual(protected.stat().st_mode & 0o777, 0o644)


if __name__ == "__main__":
    unittest.main()
