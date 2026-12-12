"""Pure Chaptarr provider-selection tests; no live configuration imports."""

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import validate

from utils.chaptarr_postgres import (
    ChaptarrPostgresError,
    chaptarr_database_selection,
    chaptarr_postgres_databases,
    chaptarr_postgres_environment,
    chaptarr_sqlite_paths,
    configure_chaptarr_postgres_runtime,
)

# Capture the real producer before later router fixtures replace this module
# in sys.modules during full unittest discovery.
from utils.dependency_map import build_conditional_dependency_map

ROOT = Path(__file__).resolve().parents[1]


class ChaptarrPostgresTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chaptarr-pg-selection-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.service = {
            "enabled": True,
            "process_name": "Chaptarr",
            "config_dir": str(self.root),
            "postgres_enabled": False,
            "postgres_main_db": "",
            "postgres_log_db": "",
            "postgres_cache_db": "",
            "env": {},
        }
        self.pg = {
            "enabled": False,
            "host": "127.0.0.1",
            "port": 5432,
            "user": "DUMB",
            "password": "fixture secret",
            "databases": [{"name": "unrelated", "enabled": True, "custom": "preserve"}],
        }

    def xml(self, content):
        (self.root / "config.xml").write_text("<Config>" + content + "</Config>")

    def manager(self):
        config = {"chaptarr": self.service, "postgres": self.pg}
        return SimpleNamespace(config=config, get=lambda key: config.get(key))

    def test_default_sqlite_and_three_distinct_managed_names(self):
        selected = chaptarr_database_selection(self.service, self.pg)
        self.assertEqual(selected["provider"], "sqlite")
        self.assertFalse(selected["managed"])
        self.assertEqual(
            selected["databases"],
            {"main": "chaptarr-main", "log": "chaptarr-log", "cache": "chaptarr-cache"},
        )
        self.assertEqual(
            list(chaptarr_sqlite_paths(self.service)),
            ["main", "log", "cache", "staging"],
        )
        self.assertEqual(list(self.root.iterdir()), [])

    def test_native_main_filename_priority_and_missing_files_remain_absent(self):
        names = ("audioarr.db", "readarr.db", "chaptarr.db")
        for name in names:
            (self.root / name).touch()
            self.assertEqual(
                chaptarr_sqlite_paths(self.service)["main"], str(self.root / name)
            )
        for name in reversed(names):
            (self.root / name).unlink()
        self.assertEqual(
            chaptarr_sqlite_paths(self.service)["main"], str(self.root / "chaptarr.db")
        )
        self.assertEqual(list(self.root.iterdir()), [])

    def test_default_config_and_schema_preserve_sqlite_opt_in(self):
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        validate(defaults, schema)
        config = defaults["chaptarr"]
        self.assertFalse(config["postgres_enabled"])
        self.assertEqual(
            [
                config[key]
                for key in ("postgres_main_db", "postgres_log_db", "postgres_cache_db")
            ],
            ["", "", ""],
        )

    def test_explicit_native_xml_external_selection_and_credentials_are_preserved(self):
        self.xml(
            "<PostgresHost>database.example.invalid</PostgresHost><PostgresUser>operator</PostgresUser><PostgresPassword>private fixture</PostgresPassword><PostgresMainDb>books</PostgresMainDb><PostgresCacheDb>book_tags</PostgresCacheDb>"
        )
        before = (self.root / "config.xml").read_bytes()
        selected = chaptarr_database_selection(self.service, self.pg)
        self.assertEqual(selected["provider"], "postgresql")
        self.assertFalse(selected["managed"])
        self.assertEqual(selected["connection"]["user"], "operator")
        self.assertEqual(selected["databases"]["cache"], "book_tags")
        self.assertEqual(chaptarr_postgres_environment(self.service, self.pg), {})
        self.assertEqual((self.root / "config.xml").read_bytes(), before)

    def test_unmanaged_selection_does_not_relabel_actual_native_database_names(self):
        self.service.update(
            postgres_main_db="future_main",
            postgres_log_db="future_log",
            postgres_cache_db="future_cache",
        )
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "database.example.invalid",
            "Chaptarr__Postgres__MainDb": "actual_main",
            "Chaptarr__Postgres__LogDb": "actual_log",
            "Chaptarr__Postgres__CacheDb": "actual_cache",
        }
        selected = chaptarr_database_selection(self.service, self.pg)
        self.assertEqual(
            selected["databases"],
            {"main": "actual_main", "log": "actual_log", "cache": "actual_cache"},
        )
        self.assertEqual(
            chaptarr_postgres_databases(self.service),
            {"main": "future_main", "log": "future_log", "cache": "future_cache"},
        )

    def test_blank_primary_host_triggers_both_legacy_fieldwise_binds(self):
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "",
            "Chaptarr__Postgres__User": "primary_user",
            "Chaptarr__Postgres__MainDb": "native_main",
            "Readarr__Postgres__Host": "legacy.example.invalid",
            "Readarr__Postgres__Password": "first secret",
            "Audioarr__Postgres__Password": "last secret",
            "Audioarr__Postgres__CacheDb": "native_cache",
        }
        selected = chaptarr_database_selection(self.service)
        self.assertEqual(selected["connection"]["host"], "legacy.example.invalid")
        self.assertEqual(selected["connection"]["user"], "primary_user")
        self.assertEqual(selected["connection"]["password"], "last secret")
        self.assertEqual(selected["databases"]["main"], "native_main")
        self.assertEqual(selected["databases"]["cache"], "native_cache")
        self.service["env"]["Audioarr__Postgres__Host"] = ""
        self.assertEqual(
            chaptarr_database_selection(self.service)["provider"], "sqlite"
        )

    def test_nonblank_primary_host_does_not_bind_legacy_fields(self):
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "primary.example.invalid",
            "Chaptarr__Postgres__User": "primary_user",
            "Readarr__Postgres__Host": "other.example.invalid",
            "Audioarr__Postgres__User": "other_user",
        }
        selected = chaptarr_database_selection(self.service)
        self.assertEqual(selected["connection"]["host"], "primary.example.invalid")
        self.assertEqual(selected["connection"]["user"], "primary_user")

    def test_empty_env_host_overrides_xml_and_port_zero_falls_back_to_xml(self):
        self.xml(
            "<PostgresHost>database.example.invalid</PostgresHost><PostgresPort>5544</PostgresPort>"
        )
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "",
            "Chaptarr__Postgres__Port": "0",
        }
        selected = chaptarr_database_selection(self.service)
        self.assertEqual(selected["provider"], "sqlite")
        self.assertEqual(selected["connection"]["port"], 5544)

    def test_wrapped_xml_settings_are_not_native_direct_children(self):
        self.xml(
            "<Nested><PostgresHost>ignored.example.invalid</PostgresHost></Nested>"
        )
        self.assertEqual(
            chaptarr_database_selection(self.service)["provider"], "sqlite"
        )

    def test_invalid_duplicate_and_symlink_xml_are_refused_without_reading_targets(
        self,
    ):
        path = self.root / "config.xml"
        for content in (
            "<Config>",
            "<Config><PostgresHost>one</PostgresHost><PostgresHost>two</PostgresHost></Config>",
        ):
            path.write_text(content)
            with self.assertRaises(ChaptarrPostgresError):
                chaptarr_database_selection(self.service)
        path.unlink()
        target = self.root / "private.xml"
        target.write_text("private fixture")
        path.symlink_to(target)
        with self.assertRaises(ChaptarrPostgresError):
            chaptarr_database_selection(self.service)
        self.assertEqual(target.read_text(), "private fixture")

    def test_managed_env_sets_all_stores_and_preserves_unrelated_operator_secrets(self):
        self.service["postgres_enabled"] = True
        self.service["env"] = {
            "INDEXER_API_KEY": "retain indexer fixture",
            "DOWNLOAD_PASSWORD": "retain downloader fixture",
        }
        before = copy.deepcopy(self.service)
        env = chaptarr_postgres_environment(self.service, self.pg)
        self.assertEqual(env["Chaptarr__Postgres__Host"], "127.0.0.1")
        self.assertEqual(env["Chaptarr__Postgres__Password"], self.pg["password"])
        self.assertEqual(
            [
                env["Chaptarr__Postgres__" + role + "Db"]
                for role in ("Main", "Log", "Cache")
            ],
            ["chaptarr-main", "chaptarr-log", "chaptarr-cache"],
        )
        self.assertEqual(env["INDEXER_API_KEY"], self.service["env"]["INDEXER_API_KEY"])
        self.assertEqual(
            env["DOWNLOAD_PASSWORD"], self.service["env"]["DOWNLOAD_PASSWORD"]
        )
        self.assertEqual(self.service, before)

    def test_managed_mode_refuses_external_or_different_local_role_without_echoing_credentials(
        self,
    ):
        self.service["postgres_enabled"] = True
        for host, user in (
            ("database.example.invalid", "operator"),
            ("127.0.0.1", "another_role"),
        ):
            self.service["env"] = {
                "Chaptarr__Postgres__Host": host,
                "Chaptarr__Postgres__User": user,
                "Chaptarr__Postgres__Password": "do not expose fixture",
            }
            before = copy.deepcopy(self.service)
            with self.assertRaises(ChaptarrPostgresError) as caught:
                chaptarr_postgres_environment(self.service, self.pg)
            self.assertNotIn("do not expose fixture", str(caught.exception))
            self.assertEqual(self.service, before)

    def test_managed_global_server_must_be_local_and_valid(self):
        self.service["postgres_enabled"] = True
        for change in (
            {"host": "database.example.invalid"},
            {"port": 0},
            {"port": True},
            {"user": ""},
        ):
            with self.subTest(change=change), self.assertRaises(ChaptarrPostgresError):
                chaptarr_postgres_environment(self.service, {**self.pg, **change})

    def test_database_names_reject_reserved_shared_and_invalid_targets(self):
        for name in (
            "postgres",
            "template0",
            "PG_catalog",
            "dumb_stage_other_main",
            "dumb_sb_other",
            "bad.name",
            "a" * 64,
        ):
            with self.subTest(name=name), self.assertRaises(ChaptarrPostgresError):
                chaptarr_postgres_databases({**self.service, "postgres_cache_db": name})
        with self.assertRaises(ChaptarrPostgresError):
            chaptarr_postgres_databases(
                {**self.service, "postgres_cache_db": "chaptarr-main"}
            )

    def test_authorized_isolated_stage_overrides_native_only_on_copy(self):
        self.service["env"] = {
            "Readarr__Postgres__Host": "original.example.invalid",
            "Chaptarr:Postgres:Password": "original fixture",
            "CUSTOM": "keep",
        }
        before = copy.deepcopy(self.service)
        targets = {
            role: "dumb_stage_chaptarr_" + "a" * 16 + "_" + role
            for role in ("main", "log", "cache")
        }
        env = chaptarr_postgres_environment(
            self.service, self.pg, databases=targets, enabled=True, override_native=True
        )
        self.assertEqual(env["Chaptarr__Postgres__CacheDb"], targets["cache"])
        self.assertNotIn("Readarr__Postgres__Host", env)
        self.assertNotIn("Chaptarr:Postgres:Password", env)
        self.assertEqual(env["CUSTOM"], "keep")
        self.assertEqual(self.service, before)
        sqlite = chaptarr_postgres_environment(
            self.service, self.pg, enabled=False, override_native=True
        )
        self.assertEqual(sqlite, {"CUSTOM": "keep", "Chaptarr__Postgres__Host": ""})
        self.assertEqual(
            chaptarr_database_selection({**self.service, "env": sqlite})["provider"],
            "sqlite",
        )

    def test_inherited_native_external_selection_is_not_mistaken_for_sqlite(self):
        with patch.dict(
            os.environ,
            {
                "CHAPTARR__POSTGRES__HOST": "inherited.example.invalid",
                "CHAPTARR__POSTGRES__USER": "operator",
                "CHAPTARR__POSTGRES__PASSWORD": "ambient fixture",
            },
        ):
            selected = chaptarr_database_selection(self.service, self.pg)
            self.assertEqual(selected["provider"], "postgresql")
            self.assertFalse(selected["managed"])
            self.service["postgres_enabled"] = True
            with self.assertRaises(ChaptarrPostgresError):
                chaptarr_postgres_environment(self.service, self.pg)

    def test_explicit_stage_override_aligns_inherited_case_aliases(self):
        original = {
            "CHAPTARR__POSTGRES__HOST": "inherited.example.invalid",
            "CHAPTARR__POSTGRES__MAINDB": "original_main",
        }
        with patch.dict(os.environ, original):
            env = chaptarr_postgres_environment(
                self.service,
                self.pg,
                databases={
                    "main": "chaptarr-main",
                    "log": "chaptarr-log",
                    "cache": "chaptarr-cache",
                },
                enabled=True,
                override_native=True,
            )
            self.assertEqual(env["CHAPTARR__POSTGRES__HOST"], "127.0.0.1")
            self.assertEqual(env["Chaptarr__Postgres__Host"], "127.0.0.1")
            self.assertEqual(env["CHAPTARR__POSTGRES__MAINDB"], "chaptarr-main")
            self.assertEqual(
                os.environ["CHAPTARR__POSTGRES__HOST"],
                original["CHAPTARR__POSTGRES__HOST"],
            )

    def test_explicit_sqlite_override_clears_all_inherited_legacy_host_fallbacks(self):
        with patch.dict(
            os.environ,
            {
                "CHAPTARR__POSTGRES__HOST": "",
                "READARR__POSTGRES__HOST": "legacy.example.invalid",
                "AUDIOARR__POSTGRES__HOST": "last.example.invalid",
            },
        ):
            env = chaptarr_postgres_environment(
                self.service, self.pg, enabled=False, override_native=True
            )
            self.assertEqual(env["READARR__POSTGRES__HOST"], "")
            self.assertEqual(env["AUDIOARR__POSTGRES__HOST"], "")
            self.assertEqual(
                chaptarr_database_selection({**self.service, "env": env})["provider"],
                "sqlite",
            )

    def test_conflicting_case_insensitive_native_keys_are_rejected(self):
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "one",
            "CHAPTARR__POSTGRES__HOST": "two",
        }
        with self.assertRaises(ChaptarrPostgresError):
            chaptarr_database_selection(self.service)

    def test_disabled_or_sqlite_services_never_enable_postgres(self):
        manager = self.manager()
        for enabled, selected in ((False, True), (True, False)):
            self.service.update(enabled=enabled, postgres_enabled=selected)
            before = copy.deepcopy(manager.config)
            self.assertFalse(configure_chaptarr_postgres_runtime(manager))
            self.assertEqual(manager.config, before)

    def test_managed_registration_is_exact_idempotent_and_preserves_other_databases(
        self,
    ):
        self.service["postgres_enabled"] = True
        manager = self.manager()
        names = chaptarr_postgres_databases(self.service)
        inventory = SimpleNamespace(
            ServicePostgresError=ValueError,
            service_databases=Mock(
                return_value=[{"database": name} for name in names.values()]
            ),
        )
        original = copy.deepcopy(self.pg["databases"][0])
        with patch.dict(sys.modules, {"utils.service_backup_postgres": inventory}):
            self.assertTrue(configure_chaptarr_postgres_runtime(manager))
            self.assertFalse(configure_chaptarr_postgres_runtime(manager))
        self.assertTrue(self.pg["enabled"])
        self.assertEqual(self.pg["databases"][0], original)
        self.assertEqual(
            {item["name"] for item in self.pg["databases"]},
            {"unrelated", *names.values()},
        )

    def test_shared_ownership_refusal_does_not_mutate_pg_registry(self):
        self.service["postgres_enabled"] = True
        manager = self.manager()
        before = copy.deepcopy(manager.config)
        inventory = SimpleNamespace(
            ServicePostgresError=ValueError,
            service_databases=Mock(side_effect=ValueError("shared fixture")),
        )
        with (
            patch.dict(sys.modules, {"utils.service_backup_postgres": inventory}),
            self.assertRaises(ChaptarrPostgresError),
        ):
            configure_chaptarr_postgres_runtime(manager)
        self.assertEqual(manager.config, before)


class ChaptarrPostgresIntegrationTests(unittest.TestCase):
    setUp = ChaptarrPostgresTests.setUp
    xml = ChaptarrPostgresTests.xml
    manager = ChaptarrPostgresTests.manager
    """Runtime consumers are exercised only in the isolated project test gate."""

    def test_real_registration_and_backup_inventory_cover_all_three_stores(self):
        from utils.service_backup_postgres import service_databases

        self.service["postgres_enabled"] = True
        manager = self.manager()
        self.assertTrue(configure_chaptarr_postgres_runtime(manager))
        self.assertEqual(
            service_databases(manager.config, "chaptarr"),
            [
                {"database": "chaptarr-main", "role": "main"},
                {"database": "chaptarr-log", "role": "logs"},
                {"database": "chaptarr-cache", "role": "cache"},
            ],
        )
        self.assertFalse(configure_chaptarr_postgres_runtime(manager))

    def test_real_default_inventory_can_register_the_optional_single_service(self):
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        self.service["postgres_enabled"] = True
        defaults.update(chaptarr=self.service, postgres=self.pg)
        manager = SimpleNamespace(config=defaults, get=lambda key: defaults.get(key))
        self.assertTrue(configure_chaptarr_postgres_runtime(manager))
        self.assertEqual(
            {item["name"] for item in self.pg["databases"]},
            {"unrelated", "chaptarr-main", "chaptarr-log", "chaptarr-cache"},
        )

    def test_disabled_other_arr_retains_database_ownership_and_blocks_collision(self):
        self.service["postgres_enabled"] = True
        manager = self.manager()
        manager.config["sonarr"] = {
            "instances": {
                "Retained": {
                    "enabled": False,
                    "postgres_enabled": True,
                    "process_name": "Retained Sonarr",
                    "postgres_main_db": "chaptarr-main",
                    "postgres_log_db": "retained-log",
                }
            }
        }
        before = copy.deepcopy(manager.config)
        with self.assertRaises(ChaptarrPostgresError):
            configure_chaptarr_postgres_runtime(manager)
        self.assertEqual(manager.config, before)

    def test_external_native_pg_never_becomes_a_local_service_backup(self):
        from utils.service_backup_postgres import (
            ServicePostgresError,
            service_databases,
        )

        self.service["env"] = {
            "Chaptarr__Postgres__Host": "database.example.invalid",
            "Chaptarr__Postgres__User": "operator",
            "Chaptarr__Postgres__Password": "preserved fixture",
        }
        manager = self.manager()
        self.pg["enabled"] = True
        before = copy.deepcopy(manager.config)
        with self.assertRaisesRegex(ServicePostgresError, "External native"):
            service_databases(manager.config, "chaptarr")
        self.assertFalse(configure_chaptarr_postgres_runtime(manager))
        self.assertEqual(manager.config, before)

    def test_external_local_native_ownership_cannot_be_hidden_by_future_target_overrides(
        self,
    ):
        from utils.service_backup_postgres import (
            ServicePostgresError,
            service_databases,
        )

        self.pg["enabled"] = True
        self.service.update(
            postgres_main_db="future_main",
            postgres_log_db="future_log",
            postgres_cache_db="future_cache",
        )
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "127.0.0.1",
            "Chaptarr__Postgres__User": "operator",
            "Chaptarr__Postgres__Password": "unmanaged fixture",
            "Chaptarr__Postgres__MainDb": "shared_main",
            "Chaptarr__Postgres__LogDb": "actual_log",
            "Chaptarr__Postgres__CacheDb": "actual_cache",
        }
        manager = self.manager()
        manager.config["sonarr"] = {
            "instances": {
                "Default": {
                    "enabled": False,
                    "postgres_enabled": True,
                    "process_name": "Sonarr",
                    "postgres_main_db": "shared_main",
                    "postgres_log_db": "sonarr-log",
                }
            }
        }
        with self.assertRaisesRegex(ServicePostgresError, "shared with another"):
            service_databases(manager.config, "sonarr", "Default")

    def test_managed_health_is_three_pg_databases_plus_only_local_staging_sqlite(self):
        from utils.database_health import DatabaseHealthCollector

        self.service["postgres_enabled"] = True
        self.pg["enabled"] = True
        collector = DatabaseHealthCollector()
        candidate = collector._candidate("chaptarr", self.service, None)

        def database(service_id, role, name, config, connection_settings=None):
            return {"role": role, "name": name, "exists": True, "enhanced_probe": True}

        with patch.object(
            collector, "_collect_postgres_database", side_effect=database
        ) as query:
            result = collector._collect_service(
                candidate, self.manager().config, "enhanced", False, 16384, 1
            )
        self.assertEqual(query.call_count, 3)
        self.assertEqual(
            [item["role"] for item in result["databases"]],
            ["main", "logs", "cache", "staging"],
        )
        self.assertEqual(result["databases"][-1]["path"], str(self.root / "staging.db"))
        self.assertNotIn(self.pg["password"], repr(result))
        self.assertFalse((self.root / "staging.db").exists())

    def test_external_health_keeps_unknown_pg_state_and_never_queries_operator_server(
        self,
    ):
        from utils.database_health import DatabaseHealthCollector

        self.service["env"] = {
            "Chaptarr__Postgres__Host": "database.example.invalid",
            "Chaptarr__Postgres__User": "operator",
            "Chaptarr__Postgres__Password": "retained external fixture",
        }
        collector = DatabaseHealthCollector()
        candidate = collector._candidate("chaptarr", self.service, None)
        with patch.object(collector, "_collect_postgres_database") as query:
            result = collector._collect_service(
                candidate, self.manager().config, "enhanced", False, 16384, 1
            )
        query.assert_not_called()
        self.assertEqual(result["pressure"], "unknown")
        self.assertIsNone(result["score"])
        self.assertEqual(
            [item["role"] for item in result["databases"]],
            ["main", "logs", "cache", "staging"],
        )
        self.assertTrue(all(item["exists"] is None for item in result["databases"][:3]))
        self.assertNotIn("retained external fixture", repr(result))

    def test_conflicting_native_managed_selection_is_unknown_not_a_global_health_error(
        self,
    ):
        from utils.database_health import DatabaseHealthCollector

        self.service["postgres_enabled"] = True
        self.service["env"] = {
            "Chaptarr__Postgres__Host": "external.example.invalid",
            "Chaptarr__Postgres__Password": "retained conflict fixture",
        }
        collector = DatabaseHealthCollector()
        candidate = collector._candidate("chaptarr", self.service, None)
        with patch.object(collector, "_collect_postgres_database") as query:
            result = collector._collect_service(
                candidate, self.manager().config, "enhanced", False, 16384, 1
            )
        query.assert_not_called()
        self.assertEqual(result["provider"], "unknown")
        self.assertEqual(result["pressure"], "unknown")
        self.assertIsNone(result["score"])
        self.assertEqual([item["role"] for item in result["databases"]], ["staging"])
        self.assertNotIn("retained conflict fixture", repr(result))

    def test_dependency_is_only_explicit_enabled_compatible_managed_mode(self):
        manager = self.manager()
        for enabled, managed, external, expected in (
            (True, False, False, False),
            (False, True, False, False),
            (True, True, False, True),
            (True, True, True, False),
        ):
            self.service.update(enabled=enabled, postgres_enabled=managed)
            self.service["env"] = (
                {"Chaptarr__Postgres__Host": "database.example.invalid"}
                if external
                else {}
            )
            deps = build_conditional_dependency_map(
                lambda key: manager.config.get(key, {})
            )
            self.assertEqual(deps.get("chaptarr") == {"postgres"}, expected)
