import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import chaptarr_postgres_migration as migration


class MigrationError(RuntimeError):
    pass


class Configuration:
    def __init__(self, root):
        self.file_path = root / "dumb_config.json"
        self.config = {
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "chaptarr": {
                "enabled": True,
                "process_name": "Chaptarr",
                "config_dir": str(root / "state"),
                "runtime_dir": str(root / "runtime"),
                "postgres_enabled": False,
                "env": {
                    "Chaptarr__Auth__ApiKey": "private-native-key",
                    "CUSTOM": "preserve",
                },
            },
            "postgres": {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 5432,
                "user": "fixture-role",
                "password": "private-postgres-secret",
                "config_dir": str(root / "postgres"),
                "databases": [],
            },
        }
        self.saves = 0
        self.file_path.write_text(json.dumps(self.config))
        self.file_path.chmod(0o600)

    def get(self, key, default=None):
        return self.config.get(key, default)

    def find_key_for_process(self, name):
        return ("chaptarr", None) if name == "Chaptarr" else (None, None)

    def save_config(self, *args):
        self.saves += 1
        self.file_path.write_text(json.dumps(self.config))


class Manager:
    def __init__(self, root):
        self.root = root / "jobs-root"
        self.root.mkdir(mode=0o700)
        self.backups_dir = self.root / "backups"
        self._worker_id = "fixture-worker"
        self._lock = threading.Lock()
        self._active_processes = {"Chaptarr"}
        self._last_progress_write = {}
        self.jobs = {}
        self.events = []

    def _normalize_job_id(self, value):
        if len(value) != 32:
            raise MigrationError("bad fixture job")
        return value

    def _save(self, payload):
        self.jobs[payload["job_id"]] = copy.deepcopy(payload)

    def _progress(self, payload, stage, message, percent, **details):
        self.events.append(stage)
        self._save(payload)

    def get_job(self, identifier):
        return copy.deepcopy(self.jobs.get(identifier))


class ChaptarrPostgresMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-chaptarr-migrate-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = Configuration(self.root)
        self.state = self.root / "state"
        self.state.mkdir()
        self.native_xml = self.state / "config.xml"
        self.native_xml.write_text(
            "<Config><ApiKey>private-native-key</ApiKey></Config>"
        )
        self.native_xml.chmod(0o600)
        for name in ("chaptarr.db", "logs.db", "cache.db", "staging.db"):
            self._database(self.state / name, "cold-" + name)
        self.identity = {
            "version": "0.9.1000",
            "source_commit": "a" * 40,
            "runtime_dir": str(self.root / "runtime"),
            "fingerprint": "runtime-proof",
        }
        self.manager = Manager(self.root)
        self.api_state = SimpleNamespace(get_status=lambda name: "running")
        self.handler = SimpleNamespace(provider="sqlite", running=True)
        self.logger = Mock()
        self.operations = []
        self.pg_databases = {}
        self.counter = 100
        self.core = SimpleNamespace(
            ArrPostgresMigrationError=MigrationError,
            DEFAULT_ROOT=str(self.manager.root),
            MAX_MIGRATION_JOB_BYTES=1024**2,
            _format_bytes=lambda size: str(size) + " bytes",
            _is_regular_file_without_symlink=lambda p: Path(p).is_file()
            and not Path(p).is_symlink(),
            _postgres_role_summary=lambda config: {"superuser": True, "createdb": True},
            _preflight_binding=lambda value: copy.deepcopy(value["binding"]),
            _ensure_private_child_directory=self._private_directory,
            _copy_private_file=self._copy_private,
            _backup_sqlite=self._backup,
            _atomic_json=self._atomic_json,
            _validate_private_child_directory=self._validate_directory,
            _validate_private_backup_file=self._validate_file,
            import_sqlite_to_postgres=self._import,
            _start_process=self._start,
            _set_database_entries=self._register,
            _restore_database_entries=self._restore_registry,
            _drop_database=self._drop,
        )
        self.enterContext(patch.object(migration, "_core", return_value=self.core))
        self.enterContext(
            patch.object(migration, "_catalog", side_effect=self._catalog)
        )
        self.enterContext(
            patch.object(migration, "_create_stage", side_effect=self._create_stage)
        )
        self.enterContext(
            patch.object(migration, "_create_final", side_effect=self._create_final)
        )
        self.enterContext(
            patch.object(
                migration.validation, "runtime_identity", return_value=self.identity
            )
        )
        self.health = self.enterContext(
            patch.object(
                migration.validation,
                "application_health",
                return_value=(True, "healthy"),
            )
        )
        self.stop = self.enterContext(
            patch.object(migration.validation, "stop_service", side_effect=self._stop)
        )
        self.enterContext(
            patch.object(
                migration.validation, "bootstrap_schemas", side_effect=self._bootstrap
            )
        )
        self.enterContext(
            patch.object(
                migration.validation,
                "validate_import_contract",
                side_effect=self._contract,
            )
        )
        self.validate_result = self.enterContext(
            patch.object(
                migration.validation,
                "validate_import_result",
                side_effect=self._validate_result,
            )
        )
        self.enterContext(
            patch.object(
                migration.validation,
                "postgres_contract",
                side_effect=lambda p, db: {"fingerprint": "schema-" + self._role(db)},
            )
        )
        self.wait = self.enterContext(patch.object(migration, "_wait_health"))
        self.enterContext(
            patch(
                "utils.service_backup_postgres.service_databases",
                side_effect=lambda cfg, key: [
                    {"database": "chaptarr-" + role}
                    for role in ("main", "log", "cache")
                ],
            )
        )

    @staticmethod
    def _database(path, value=None):
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                'CREATE TABLE "VersionInfo"("Version" INTEGER PRIMARY KEY,"Description" TEXT)'
            )
            connection.execute(
                "INSERT INTO \"VersionInfo\" VALUES(128,'native fixture')"
            )
            connection.execute(
                'CREATE TABLE "Records"("Id" INTEGER PRIMARY KEY,"Value" TEXT)'
            )
            if value is not None:
                connection.execute('INSERT INTO "Records" VALUES(501,?)', [value])
            connection.commit()
        finally:
            connection.close()

    def _private_directory(self, root, path):
        self.assertTrue(Path(path).is_relative_to(Path(root)))
        Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)

    @staticmethod
    def _copy_private(source, destination):
        shutil.copy2(source, destination)
        Path(destination).chmod(0o600)

    def _backup(self, source, destination, **kwargs):
        self.operations.append(("backup", Path(source).name, self.handler.running))
        self.assertTrue(kwargs.get("require_direct_source"))
        src, dst = sqlite3.connect(source), sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        Path(destination).chmod(0o600)

    @staticmethod
    def _atomic_json(path, value):
        Path(path).write_text(json.dumps(value))
        Path(path).chmod(0o600)

    def _validate_directory(self, root, path):
        path = Path(path)
        if (
            not path.is_relative_to(Path(root))
            or path.is_symlink()
            or not path.is_dir()
        ):
            raise MigrationError("unsafe private directory")
        return path

    def _validate_file(self, path, directory):
        path = Path(path)
        if path.parent != Path(directory) or path.is_symlink() or not path.is_file():
            raise MigrationError("unsafe backup file")
        return path

    @staticmethod
    def _role(database):
        return (
            database.rsplit("_", 1)[-1]
            if database.startswith("dumb_stage_")
            else database.rsplit("-", 1)[-1]
        )

    def _catalog(self, postgres, names):
        return {
            "system_identifier": "cluster-fixture",
            "databases": {
                role: {
                    "name": name,
                    "exists": name in self.pg_databases,
                    "database_oid": self.pg_databases.get(name),
                    "owned": name in self.pg_databases,
                }
                for role, name in names.items()
            },
        }

    def _create_stage(self, postgres, name):
        self.assertNotIn(name, self.pg_databases)
        self.counter += 1
        self.pg_databases[name] = str(self.counter)
        self.operations.append(("stage", name))

    def _create_final(self, postgres, source, destination):
        self.assertNotIn(destination, self.pg_databases)
        self.assertIn(source, self.pg_databases)
        self.counter += 1
        self.pg_databases[destination] = str(self.counter)
        self.operations.append(("publish", destination))

    def _drop(self, postgres, database):
        self.assertTrue(database.startswith("dumb_stage_chaptarr_"))
        self.operations.append(("drop", database))
        self.pg_databases.pop(database)

    def _stop(self, handler, name, instance, *, required=False):
        self.operations.append(("stop", required))
        handler.running = False
        return {"pid": 321, "process_group": 321}

    def _start(self, handler, name, instance):
        handler.running = True
        handler.provider = (
            "postgresql" if instance.get("postgres_enabled") else "sqlite"
        )
        self.operations.append(("start", handler.provider))
        if handler.provider == "postgresql":
            connection = sqlite3.connect(self.state / "staging.db")
            try:
                connection.execute(
                    "INSERT INTO \"Records\" VALUES(777,'new local queue write')"
                )
                connection.commit()
            finally:
                connection.close()

    def _register(self, manager, names):
        self.assertTrue(set(names).issubset(self.pg_databases))
        self.operations.append(("register", tuple(names)))
        manager.config["postgres"]["databases"].extend(
            {"name": name, "enabled": True} for name in names
        )
        manager.save_config()

    def _restore_registry(self, manager, names, original):
        manager.config["postgres"]["databases"] = copy.deepcopy(
            original.get("databases", [])
        )
        manager.save_config()

    def _bootstrap(self, instance, postgres, stages, workspace, **kwargs):
        paths = {}
        for role in ("main", "log", "cache", "staging"):
            path = workspace / (role + ".db")
            self._database(path)
            paths[role] = str(path)
        return {"runtime": self.identity, "sqlite_paths": paths}

    def _contract(self, source, canonical, postgres, database, **kwargs):
        return {
            "source_contract": {"fingerprint": "source-" + self._role(database)},
            "target_contract": {"fingerprint": "schema-" + self._role(database)},
            "excluded_tables": ["VersionInfo"],
        }

    def _import(self, source, postgres, database, **kwargs):
        self.assertEqual({"VersionInfo"}, kwargs["excluded_tables"])
        self.assertEqual("chaptarr", kwargs["service_key"])
        self.operations.append(("import", self._role(database), Path(source).name))
        return {"validated": True, "tables": 1, "rows": 1}

    def _validate_result(self, source, postgres, database, excluded):
        self.assertNotEqual(
            "postgresql",
            self.handler.provider,
            "exact row comparison must precede native startup writes",
        )
        self.assertTrue(
            Path(source).is_file(),
            "canonical empty stores must survive helper workspace cleanup",
        )
        self.operations.append(("validate", database))
        return {
            "validated": True,
            "tables": 1,
            "primary_key_tables": 1,
            "primary_key_digests_validated": 1,
            "full_row_digests_validated": 1,
            "foreign_keys_validated": 0,
            "sequences_validated": 1,
        }

    def _payload(self, mode="rehearsal", include_logs=False, identifier="a" * 32):
        preflight = migration.build_chaptarr_preflight(
            self.config, "Chaptarr", self.api_state, self.manager.root
        )
        self.assertTrue(preflight["ready"], preflight["checks"])
        binding = copy.deepcopy(preflight["binding"])
        binding["include_logs"] = include_logs
        payload = {
            "job_id": identifier,
            "process_name": "Chaptarr",
            "service_key": "chaptarr",
            "instance_name": None,
            "mode": mode,
            "include_logs": include_logs,
            "preflight": preflight,
            "binding": binding,
            "rollback_available": False,
            "rehearsal_job_id": "f" * 32,
        }
        if mode == "cutover":
            self.manager.jobs["f" * 32] = {
                "status": "completed",
                "mode": "rehearsal",
                "binding": copy.deepcopy(binding),
                "include_logs": include_logs,
                "result": {"validated": True, "binding": copy.deepcopy(binding)},
            }
        return payload

    def _run(self, payload):
        migration.run_chaptarr_job(
            self.manager,
            payload,
            self.config,
            self.handler,
            self.api_state,
            self.logger,
        )

    def test_preflight_binds_three_targets_four_sources_and_no_credential_values(self):
        preflight = migration.build_chaptarr_preflight(
            self.config, "Chaptarr", self.api_state, self.manager.root
        )
        self.assertTrue(preflight["ready"])
        self.assertEqual({"main", "log", "cache", "staging"}, set(preflight["sqlite"]))
        self.assertTrue(preflight["rehearsal_required"])
        self.assertTrue(preflight["cache_migration_required"])
        self.assertEqual(
            [str(self.state / "staging.db")], preflight["preserved_sqlite_stores"]
        )
        self.assertEqual(
            3, len(preflight["postgres"]["physical_identity"]["databases"])
        )
        public = json.dumps(preflight)
        self.assertNotIn("private-native-key", public)
        self.assertNotIn("private-postgres-secret", public)

    def test_existing_even_empty_target_is_blocking_and_never_reset(self):
        self.pg_databases["chaptarr-cache"] = "foreign-oid"
        preflight = migration.build_chaptarr_preflight(
            self.config, "Chaptarr", self.api_state, self.manager.root
        )
        self.assertFalse(preflight["ready"])
        self.assertIn(
            "fresh_destinations",
            [row["id"] for row in preflight["checks"] if row["status"] == "fail"],
        )
        with self.assertRaisesRegex(MigrationError, "absent destination"):
            migration._require_fresh_targets(
                self.config.get("postgres"),
                migration.chaptarr_postgres_databases(self.config.get("chaptarr")),
            )
        self.assertEqual("foreign-oid", self.pg_databases["chaptarr-cache"])

    def test_source_replacement_native_xml_drift_and_runtime_changes_invalidate_binding(
        self,
    ):
        original = migration.build_chaptarr_preflight(
            self.config, "Chaptarr", self.api_state, self.manager.root
        )["binding"]
        self.native_xml.write_text(
            "<Config><ApiKey>rotated-private-key</ApiKey></Config>"
        )
        self.assertNotEqual(
            original["launch_config_fingerprint"],
            migration.build_chaptarr_preflight(
                self.config, "Chaptarr", self.api_state, self.manager.root
            )["binding"]["launch_config_fingerprint"],
        )
        source = self.state / "cache.db"
        source.rename(self.state / "old-cache.db")
        self._database(source, "replacement")
        self.assertNotEqual(
            original["source_path_fingerprint"],
            migration.build_chaptarr_preflight(
                self.config, "Chaptarr", self.api_state, self.manager.root
            )["binding"]["source_path_fingerprint"],
        )

    def test_rehearsal_preserves_original_pid_config_xml_and_native_environment(self):
        payload = self._payload()
        original = copy.deepcopy(self.config.config)
        native = self.native_xml.read_bytes()
        self._run(payload)
        self.assertEqual("completed", payload["status"])
        self.assertFalse(payload["result"]["cutover_performed"])
        self.assertEqual(original, self.config.config)
        self.assertEqual(native, self.native_xml.read_bytes())
        self.assertEqual(0, self.config.saves)
        self.stop.assert_not_called()
        self.assertTrue(all(row[2] for row in self.operations if row[0] == "backup"))
        self.assertEqual({}, self.pg_databases)
        self.assertEqual({"main", "log", "cache"}, set(payload["result"]["imports"]))

    def test_normalized_copy_is_imported_and_original_rollback_snapshots_survive(self):
        payload = self._payload()
        original = (self.state / "chaptarr.db").read_bytes()

        def normalized_contract(source, canonical, postgres, database, **kwargs):
            result = self._contract(source, canonical, postgres, database)
            if self._role(database) != "main":
                return result
            destination = kwargs["normalized_destination"]
            self.assertFalse(destination.is_relative_to(self.manager.backups_dir))
            self.assertEqual(destination.parent.stat().st_mode & 0o777, 0o700)
            self._backup(source, destination, require_direct_source=True)
            with sqlite3.connect(destination) as connection:
                connection.execute('DELETE FROM "Records"')
            result.update(
                import_source=str(destination),
                normalization={
                    "source_unchanged": True,
                    "original_row_counts": {"Records": 1},
                    "normalizations": [
                        {
                            "action": "quarantine_orphan_rows",
                            "table": "Records",
                            "count": 1,
                            "constraints": ["any_native_reference"],
                        }
                    ],
                },
            )
            return result

        with patch.object(
            migration.validation,
            "validate_import_contract",
            side_effect=normalized_contract,
        ):
            self._run(payload)
        self.assertEqual(payload["status"], "completed", payload.get("error"))
        self.assertEqual((self.state / "chaptarr.db").read_bytes(), original)
        snapshot = Path(payload["result"]["sqlite_backups"]["main"])
        proof = json.loads((snapshot.parent / "chaptarr-recovery.json").read_text())
        self.assertEqual(
            hashlib.sha256(snapshot.read_bytes()).hexdigest(),
            proof["backup_hashes"][snapshot.name],
        )
        with sqlite3.connect(snapshot) as connection:
            self.assertEqual(
                connection.execute('SELECT COUNT(*) FROM "Records"').fetchone()[0], 1
            )
        self.assertEqual(payload["result"]["normalizations"][0]["count"], 1)
        self.assertIn(("import", "main", "main-import.db"), self.operations)
        self.stop.assert_not_called()

    def test_existing_cache_is_always_imported_even_when_logs_are_not_selected(self):
        payload = self._payload(include_logs=False)
        self._run(payload)
        imported = {row[1]: row[2] for row in self.operations if row[0] == "import"}
        self.assertEqual("cache.db", imported["cache"])
        self.assertEqual("canonical-log.db", imported["log"])
        self.assertFalse(payload["result"]["imports"]["log"]["source_selected"])
        self.assertTrue(payload["result"]["imports"]["cache"]["source_selected"])

    def test_optional_missing_cache_uses_verified_native_empty_schema(self):
        (self.state / "cache.db").unlink()
        payload = self._payload()
        self._run(payload)
        self.assertEqual("completed", payload["status"])
        self.assertFalse(payload["result"]["imports"]["cache"]["source_selected"])
        self.assertFalse((self.state / "cache.db").exists())

    def test_cutover_without_matching_selected_store_rehearsal_does_not_stop(self):
        payload = self._payload(mode="cutover")
        self.manager.jobs["f" * 32]["include_logs"] = True
        self._run(payload)
        self.assertEqual("failed", payload["status"])
        self.stop.assert_not_called()
        self.assertEqual({}, self.pg_databases)

    def test_cold_backups_precede_publication_all_clones_validate_before_start(self):
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.assertEqual("completed", payload["status"], payload.get("error"))
        self.assertTrue(payload["rollback_available"])
        backup = [
            row
            for row in self.operations
            if row[0] == "backup"
            and row[1] in {"chaptarr.db", "logs.db", "cache.db", "staging.db"}
        ]
        self.assertEqual(4, len(backup))
        self.assertTrue(all(not row[2] for row in backup))
        publish = [i for i, row in enumerate(self.operations) if row[0] == "publish"]
        imported = [i for i, row in enumerate(self.operations) if row[0] == "import"]
        self.assertLess(max(imported), min(publish))
        final_validations = [
            i
            for i, row in enumerate(self.operations)
            if row[0] == "validate" and not row[1].startswith("dumb_stage_")
        ]
        start = next(
            i for i, row in enumerate(self.operations) if row == ("start", "postgresql")
        )
        self.assertEqual(3, len(final_validations))
        self.assertLess(max(final_validations), start)
        self.assertEqual(
            {"chaptarr-main", "chaptarr-log", "chaptarr-cache"}, set(self.pg_databases)
        )
        self.assertNotIn("private-native-key", json.dumps(payload))
        self.assertNotIn("private-postgres-secret", json.dumps(payload))

    def test_import_failure_before_clone_restores_sqlite_and_keeps_destinations_absent(
        self,
    ):
        payload = self._payload(mode="cutover")
        with patch.object(
            migration.validation,
            "validate_import_contract",
            side_effect=MigrationError("schema mismatch"),
        ):
            self._run(payload)
        self.assertEqual("failed_rolled_back", payload["status"], payload.get("error"))
        self.assertFalse(self.config.get("chaptarr")["postgres_enabled"])
        self.assertEqual({}, self.pg_databases)
        self.assertFalse(any(row[0] == "publish" for row in self.operations))
        self.assertIn(("start", "sqlite"), self.operations)

    def test_pre_checkpoint_backup_failure_restarts_untouched_sqlite_source(self):
        payload = self._payload(mode="cutover")
        with patch.object(
            self.core, "_backup_sqlite", side_effect=MigrationError("backup disk error")
        ):
            self._run(payload)
        self.assertEqual("failed_rolled_back", payload["status"])
        self.assertNotIn("rollback_checkpoint", payload)
        self.assertIn(("start", "sqlite"), self.operations)
        self.assertFalse(payload["rollback_available"])

    def test_native_provider_failure_retains_new_writes_until_explicit_rollback(
        self,
    ):
        payload = self._payload(mode="cutover")
        original = copy.deepcopy(self.config.get("chaptarr"))
        self.wait.side_effect = lambda config, provider: (
            (_ for _ in ()).throw(MigrationError("wrong provider"))
            if provider == "postgresql"
            else None
        )
        self._run(payload)
        self.assertEqual("failed", payload["status"], payload.get("error"))
        self.assertTrue(self.config.get("chaptarr")["postgres_enabled"])
        self.assertTrue(payload["rollback_available"])
        self.assertFalse(self.handler.running)
        self.assertEqual(
            {"chaptarr-main", "chaptarr-log", "chaptarr-cache"}, set(self.pg_databases)
        )
        connection = sqlite3.connect(self.state / "staging.db")
        try:
            self.assertEqual(
                2, connection.execute('SELECT COUNT(*) FROM "Records"').fetchone()[0]
            )
        finally:
            connection.close()
        self.manager._active_processes.clear()
        with self.manager._lock:
            reservation = migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )
        migration.restore_chaptarr_sqlite(
            self.manager,
            payload,
            self.config,
            self.handler,
            reservation["key"],
            None,
            reservation["instance"],
            reservation["paths"],
            reservation["config_backup"],
            self.config.get("postgres"),
            True,
            original_postgres_config=reservation["original_postgres_config"],
        )
        self.assertEqual(original, self.config.get("chaptarr"))

    def test_guarded_rollback_restores_cold_queue_and_preserves_postgres_data(self):
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.manager._active_processes.clear()
        with self.manager._lock:
            reservation = migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )
        result = migration.restore_chaptarr_sqlite(
            self.manager,
            payload,
            self.config,
            self.handler,
            reservation["key"],
            reservation["instance_name"],
            reservation["instance"],
            reservation["paths"],
            reservation["config_backup"],
            self.config.get("postgres"),
            True,
            original_postgres_config=reservation["original_postgres_config"],
        )
        self.assertTrue(result["local_staging_restored"])
        self.assertFalse(self.config.get("chaptarr")["postgres_enabled"])
        self.assertEqual("preserve", self.config.get("chaptarr")["env"]["CUSTOM"])
        self.assertEqual(3, len(self.pg_databases))
        self.assertEqual([], self.config.get("postgres")["databases"])

    def test_tampered_private_backup_blocks_rollback_before_stop_or_mutation(self):
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.manager._active_processes.clear()
        backup = Path(payload["backup_dir"]) / "cache.db"
        backup.write_bytes(backup.read_bytes() + b"tampered")
        self.stop.reset_mock()
        with self.assertRaisesRegex(MigrationError, "backup changed"):
            migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )
        self.stop.assert_not_called()
        self.assertTrue(self.config.get("chaptarr")["postgres_enabled"])

    def test_partial_atomic_restore_can_retry_only_recorded_publication_inodes(self):
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.manager._active_processes.clear()
        original_restore = migration._restore_snapshot
        calls = 0

        def fail_second_restore(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise MigrationError("simulated second-store publication failure")
            return original_restore(*args, **kwargs)

        with patch.object(
            migration, "_restore_snapshot", side_effect=fail_second_restore
        ):
            with self.assertRaisesRegex(MigrationError, "second-store"):
                migration.restore_chaptarr_sqlite(
                    self.manager,
                    payload,
                    self.config,
                    self.handler,
                    "chaptarr",
                    None,
                    self.config.get("chaptarr"),
                    migration._paths(self.config.get("chaptarr")),
                    None,
                    self.config.get("postgres"),
                    True,
                )
        payload["status"] = "rollback_failed"
        with self.manager._lock:
            reservation = migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )
        self.assertEqual("rolling_back", payload["status"])
        proof = json.loads((Path(payload["backup_dir"]) / migration._PROOF).read_text())
        self.assertEqual(
            [
                [
                    (self.state / "chaptarr.db").stat().st_dev,
                    (self.state / "chaptarr.db").stat().st_ino,
                ]
            ],
            proof["restore_publications"]["main"],
        )
        migration.restore_chaptarr_sqlite(
            self.manager,
            payload,
            self.config,
            self.handler,
            reservation["key"],
            None,
            reservation["instance"],
            reservation["paths"],
            reservation["config_backup"],
            self.config.get("postgres"),
            True,
        )
        self.assertFalse(self.config.get("chaptarr")["postgres_enabled"])

    def test_runtime_change_and_replaced_target_refuse_scoped_rollback(self):
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.manager._active_processes.clear()
        with (
            patch.object(
                migration.validation,
                "runtime_identity",
                return_value={**self.identity, "fingerprint": "changed"},
            ),
            self.assertRaisesRegex(MigrationError, "runtime changed"),
        ):
            migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )

        self.pg_databases["chaptarr-cache"] = "replaced-oid"
        with self.assertRaisesRegex(MigrationError, "physical targets changed"):
            migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )

    def test_multiple_native_main_candidates_are_preserved_and_block_admission(self):
        self._database(self.state / "readarr.db", "legacy source")
        preflight = migration.build_chaptarr_preflight(
            self.config, "Chaptarr", self.api_state, self.manager.root
        )
        self.assertFalse(preflight["ready"])
        self.assertIn(
            "native_main_selection",
            [row["id"] for row in preflight["checks"] if row["status"] == "fail"],
        )
        self.assertTrue((self.state / "chaptarr.db").is_file())
        self.assertTrue((self.state / "readarr.db").is_file())

    def test_failed_process_stop_never_authorizes_backup_or_duplicate_restart(self):
        payload = self._payload(mode="cutover")
        self.stop.side_effect = MigrationError("original process group remains alive")
        self._run(payload)
        self.assertEqual("failed", payload["status"])
        self.assertFalse(
            any(
                row[0] in {"backup", "stage", "publish", "start"}
                for row in self.operations
            )
        )
        self.assertNotIn("rollback_checkpoint", payload)

    def test_destination_race_retains_foreign_database_and_resumes_untouched_source(
        self,
    ):
        payload = self._payload(mode="cutover")
        create = self._create_final

        def racing_create(postgres, source, destination):
            if destination == "chaptarr-log":
                self.pg_databases[destination] = "foreign-race"
                raise MigrationError("Destination was created by another actor")
            create(postgres, source, destination)

        with patch.object(migration, "_create_final", side_effect=racing_create):
            self._run(payload)
        self.assertEqual("failed_rolled_back", payload["status"], payload.get("error"))
        self.assertEqual("foreign-race", self.pg_databases["chaptarr-log"])
        self.assertIn("chaptarr-main", self.pg_databases)
        self.assertFalse(self.config.get("chaptarr")["postgres_enabled"])
        self.assertIn(("start", "sqlite"), self.operations)
        self.assertFalse(payload.get("launch_attempted", False))

    def test_stage_cleanup_requires_approved_cluster_and_database_identity(self):
        self.pg_databases["dumb_stage_chaptarr_fixture_main"] = "123"
        with (
            patch.object(
                migration,
                "_catalog",
                return_value={
                    "system_identifier": "other-cluster",
                    "databases": {
                        "stage": {"exists": True, "database_oid": "123", "owned": True}
                    },
                },
            ),
            self.assertRaisesRegex(MigrationError, "cluster changed"),
        ):
            migration._drop_owned_stage(
                self.config.get("postgres"),
                "dumb_stage_chaptarr_fixture_main",
                "123",
                "cluster-fixture",
            )
        self.assertIn("dumb_stage_chaptarr_fixture_main", self.pg_databases)

    def test_failed_or_interrupted_recovery_still_binds_endpoint_and_targets(self):
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.manager._active_processes.clear()
        payload.update(status="interrupted", result=None)
        self.config.get("postgres")["port"] = 9876
        with self.assertRaisesRegex(MigrationError, "configuration changed"):
            migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )
        self.config.get("postgres")["port"] = 5432
        self.pg_databases["chaptarr-main"] = "changed-oid"
        with self.assertRaisesRegex(MigrationError, "physical targets changed"):
            migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )

    def test_originally_absent_store_appearing_after_cutover_blocks_restore(self):
        (self.state / "cache.db").unlink()
        payload = self._payload(mode="cutover")
        self._run(payload)
        self.manager._active_processes.clear()
        self._database(self.state / "cache.db", "unknown new cache")
        self.stop.reset_mock()
        with self.assertRaisesRegex(MigrationError, "source store appeared"):
            migration.reserve_chaptarr_rollback(
                self.manager, payload, self.config, self.api_state
            )
        self.stop.assert_not_called()

    def test_native_xml_restore_preserves_private_service_leaf_and_original_preimage(
        self,
    ):
        self.state.chmod(0o750)
        original_directory = self.state.stat()
        backup = self.root / "native-copy.xml"
        backup.write_text("<Config><ApiKey>saved-key</ApiKey></Config>")
        proof = {
            "native_owner": [os.geteuid(), os.getegid()],
            "native_parent_identity": [
                original_directory.st_dev,
                original_directory.st_ino,
            ],
        }
        migration._restore_native_xml(backup, self.native_xml, self.root, proof)
        self.assertEqual(0o750, self.state.stat().st_mode & 0o777)
        self.assertEqual(
            (original_directory.st_uid, original_directory.st_gid),
            (self.native_xml.stat().st_uid, self.native_xml.stat().st_gid),
        )
        self.assertEqual(backup.read_bytes(), self.native_xml.read_bytes())
        preimages = list(self.root.glob("native-before-rollback-*.xml"))
        self.assertEqual(1, len(preimages))
        self.assertIn("private-native-key", preimages[0].read_text())
        self.assertEqual(0o600, self.native_xml.stat().st_mode & 0o777)

    def _restore_contract(self, source, destination):
        original, parent = destination.stat(), destination.parent.stat()
        return {
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "physical_identity": [original.st_dev, original.st_ino],
            "parent_identity": [parent.st_dev, parent.st_ino],
            "owner": [original.st_uid, original.st_gid],
        }

    def test_snapshot_restore_publishes_cold_file_and_removes_only_old_sidecars(self):
        destination = self.state / "staging.db"
        snapshot = self.root / "cold.db"
        self._backup(destination, snapshot, require_direct_source=True)
        contract = self._restore_contract(snapshot, destination)
        with sqlite3.connect(destination) as connection:
            connection.execute("INSERT INTO Records VALUES (2, 'new queue write')")
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(destination) + suffix).write_bytes(b"stopped sidecar")
        migration._restore_snapshot(snapshot, destination, contract)
        self.assertEqual(snapshot.read_bytes(), destination.read_bytes())
        self.assertNotEqual(contract["physical_identity"][1], destination.stat().st_ino)
        self.assertEqual(0o600, destination.stat().st_mode & 0o777)
        self.assertFalse(list(self.state.glob(".dumb-chaptarr-sqlite-*")))
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(Path(str(destination) + suffix).exists())

    def test_changed_snapshot_and_unsafe_sidecar_leave_original_store_untouched(self):
        destination = self.state / "staging.db"
        snapshot = self.root / "cold.db"
        self._backup(destination, snapshot, require_direct_source=True)
        contract = self._restore_contract(snapshot, destination)
        original = destination.read_bytes()
        contract["sha256"] = "0" * 64
        with self.assertRaisesRegex(MigrationError, "snapshot changed"):
            migration._restore_snapshot(snapshot, destination, contract)
        self.assertEqual(original, destination.read_bytes())
        self.assertEqual(contract["physical_identity"][1], destination.stat().st_ino)
        self.assertFalse(list(self.state.glob(".dumb-chaptarr-sqlite-*")))
        sidecar = Path(str(destination) + "-wal")
        sidecar.symlink_to(snapshot)
        with self.assertRaisesRegex(MigrationError, "sidecar is unsafe"):
            migration._restore_snapshot(snapshot, destination, contract)
        self.assertTrue(sidecar.is_symlink())
        self.assertEqual(original, destination.read_bytes())

    def test_destination_symlink_swap_during_copy_does_not_write_outside_state(self):
        destination = self.state / "staging.db"
        snapshot = self.root / "cold.db"
        self._backup(destination, snapshot, require_direct_source=True)
        contract = self._restore_contract(snapshot, destination)
        victim = self.root / "unrelated-file"
        victim.write_bytes(b"must remain untouched")
        original_open = os.open

        def swap_on_candidate(path, flags, *args, **kwargs):
            if path == "snapshot.db":
                destination.unlink()
                destination.symlink_to(victim)
            return original_open(path, flags, *args, **kwargs)

        with patch.object(migration.os, "open", side_effect=swap_on_candidate):
            with self.assertRaisesRegex(MigrationError, "state changed during"):
                migration._restore_snapshot(snapshot, destination, contract)
        self.assertEqual(b"must remain untouched", victim.read_bytes())
        self.assertTrue(destination.is_symlink())
        self.assertFalse(list(self.state.glob(".dumb-chaptarr-sqlite-*")))

    def test_destination_symlink_with_reused_physical_identity_is_refused(self):
        destination = self.state / "staging.db"
        snapshot = self.root / "cold.db"
        self._backup(destination, snapshot, require_direct_source=True)
        contract = self._restore_contract(snapshot, destination)
        victim = self.root / "unrelated-file"
        victim.write_bytes(b"must remain untouched")
        original_open, original_stat = os.open, os.stat

        def swap_on_candidate(path, flags, *args, **kwargs):
            if path == "snapshot.db":
                destination.unlink()
                destination.symlink_to(victim)
            return original_open(path, flags, *args, **kwargs)

        def reused_identity(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == destination.name and kwargs.get("follow_symlinks") is False:
                # Deterministically reproduce the hosted filesystem's recycled
                # dev/inode pair, while retaining the substituted entry's type.
                return SimpleNamespace(
                    st_dev=contract["physical_identity"][0],
                    st_ino=contract["physical_identity"][1],
                    st_mode=info.st_mode,
                    st_nlink=info.st_nlink,
                    st_uid=info.st_uid,
                    st_gid=info.st_gid,
                )
            return info

        with (
            patch.object(migration.os, "open", side_effect=swap_on_candidate),
            patch.object(migration.os, "stat", side_effect=reused_identity),
        ):
            with self.assertRaisesRegex(MigrationError, "state changed during"):
                migration._restore_snapshot(snapshot, destination, contract)
        self.assertEqual(b"must remain untouched", victim.read_bytes())
        self.assertTrue(destination.is_symlink())
        self.assertFalse(list(self.state.glob(".dumb-chaptarr-sqlite-*")))

    def test_destination_owner_or_link_changes_are_refused_at_publication(self):
        destination = self.state / "staging.db"
        snapshot = self.root / "cold.db"
        self._backup(destination, snapshot, require_direct_source=True)
        contract = self._restore_contract(snapshot, destination)
        original_bytes = destination.read_bytes()
        original_stat = os.stat
        for changed in (
            {"st_nlink": 2},
            {"st_uid": contract["owner"][0] + 1},
            {"st_gid": contract["owner"][1] + 1},
        ):
            with self.subTest(changed=changed):

                def substituted_metadata(path, *args, **kwargs):
                    info = original_stat(path, *args, **kwargs)
                    if (
                        path == destination.name
                        and kwargs.get("follow_symlinks") is False
                    ):
                        return SimpleNamespace(
                            **{
                                "st_dev": info.st_dev,
                                "st_ino": info.st_ino,
                                "st_mode": info.st_mode,
                                "st_nlink": info.st_nlink,
                                "st_uid": info.st_uid,
                                "st_gid": info.st_gid,
                                **changed,
                            }
                        )
                    return info

                before_publish = Mock()
                with patch.object(
                    migration.os, "stat", side_effect=substituted_metadata
                ):
                    with self.assertRaisesRegex(MigrationError, "state changed during"):
                        migration._restore_snapshot(
                            snapshot,
                            destination,
                            contract,
                            before_publish=before_publish,
                        )
                before_publish.assert_not_called()
                self.assertEqual(original_bytes, destination.read_bytes())
                self.assertEqual(
                    contract["physical_identity"][1], destination.stat().st_ino
                )
                self.assertFalse(list(self.state.glob(".dumb-chaptarr-sqlite-*")))

    def test_native_xml_hardlink_created_during_copy_blocks_publication(self):
        backup = self.root / "cold-native.xml"
        backup.write_text("<Config><ApiKey>cold-fixture</ApiKey></Config>")
        original_bytes = self.native_xml.read_bytes()
        original_open = os.open
        duplicate = self.state / "native-link.xml"
        parent = self.state.stat()
        owner = self.native_xml.stat()

        def link_on_candidate(path, flags, *args, **kwargs):
            if path == "config.xml" and flags & os.O_CREAT:
                os.link(self.native_xml, duplicate)
            return original_open(path, flags, *args, **kwargs)

        with patch.object(migration.os, "open", side_effect=link_on_candidate):
            with self.assertRaisesRegex(MigrationError, "XML changed during"):
                migration._restore_native_xml(
                    backup,
                    self.native_xml,
                    self.root,
                    {
                        "native_owner": [owner.st_uid, owner.st_gid],
                        "native_parent_identity": [parent.st_dev, parent.st_ino],
                    },
                )
        self.assertEqual(original_bytes, self.native_xml.read_bytes())
        self.assertEqual(original_bytes, duplicate.read_bytes())
        self.assertFalse(list(self.state.glob(".dumb-chaptarr-restore-*")))

    @unittest.skipUnless(
        os.geteuid() == 0, "requires separate controller/service OS identities"
    )
    def test_root_snapshot_restore_preserves_unprivileged_owner_without_root_sidecars(
        self,
    ):
        destination = self.state / "staging.db"
        snapshot = self.root / "cold.db"
        self._backup(destination, snapshot, require_direct_source=True)
        os.chown(self.state, 1001, 1001)
        os.chown(destination, 1001, 1001)
        contract = self._restore_contract(snapshot, destination)
        sidecar = Path(str(destination) + "-wal")
        sidecar.write_bytes(b"old stopped WAL")
        os.chown(sidecar, 1001, 1001)
        migration._restore_snapshot(snapshot, destination, contract)
        self.assertEqual(
            (1001, 1001),
            (destination.stat().st_uid, destination.stat().st_gid),
        )
        self.assertEqual(snapshot.read_bytes(), destination.read_bytes())
        self.assertFalse(sidecar.exists())
        self.assertEqual(1001, self.state.stat().st_uid)

    @unittest.skipUnless(
        os.geteuid() == 0, "requires separate controller/service OS identities"
    )
    def test_root_xml_restore_retains_unprivileged_service_ownership(self):
        self.root.chmod(0o711)
        os.chown(self.state, 1001, 1001)
        self.state.chmod(0o700)
        os.chown(self.native_xml, 1001, 1001)
        backup = self.root / "root-native-copy.xml"
        backup.write_text("<Config><ApiKey>service-owned</ApiKey></Config>")
        parent = self.state.stat()
        migration._restore_native_xml(
            backup,
            self.native_xml,
            self.root,
            {
                "native_owner": [1001, 1001],
                "native_parent_identity": [parent.st_dev, parent.st_ino],
            },
        )
        self.assertEqual(
            (1001, 1001), (self.native_xml.stat().st_uid, self.native_xml.stat().st_gid)
        )
        self.assertEqual(
            (1001, 0o700), (self.state.stat().st_uid, self.state.stat().st_mode & 0o777)
        )


if __name__ == "__main__":
    unittest.main()
