"""Silo's required extension stays outside restricted selected-service restore."""

import copy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from utils.installation_backup_inventory import collect_roots
from utils.service_backup import ServiceBackupOperations
from utils.service_backup_postgres import ServicePostgresError, service_databases


class SiloBackupScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-silo-backup-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.state = self.data / "silo"
        self.postgres = self.data / "postgres"
        self.runtime = self.root / "runtime"
        self.controller = self.root / "controller"
        for directory in (self.state, self.postgres, self.runtime, self.controller):
            directory.mkdir(parents=True)
        self.config_path = self.controller / "dumb.json"
        self.config_path.write_text("{}")
        self.secret = self.state / ".secret_key"
        self.secret.write_text("private-original-key-fixture")
        self.secret.chmod(0o600)
        (self.postgres / "PG_VERSION").write_text("16")
        (self.runtime / "silo").write_text("fixture runtime")
        self.config = {
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "data_root": str(self.data),
            "dumb": {"api_service": {"process_name": "DUMB API"}},
            "backup_storage": {"profiles": {}},
            "postgres": {
                "enabled": True,
                "process_name": "PostgreSQL",
                "config_dir": str(self.postgres),
                "host": "127.0.0.1",
                "port": 5432,
                "user": "fixture",
                "password": "private-database-fixture",
            },
            "silo": {
                "enabled": True,
                "process_name": "Silo Server",
                "config_dir": str(self.state),
                "runtime_dir": str(self.runtime),
                "postgres_enabled": True,
                "env": {
                    "SECRET_KEY_FILE": str(self.secret),
                    "DATABASE_URL": "postgresql://fixture:private-database-fixture@127.0.0.1:5432/silo",
                },
            },
        }
        self.manager = SimpleNamespace(
            config=self.config,
            config_manager=SimpleNamespace(file_path=str(self.config_path)),
            state_root=str(self.controller / "installation-backups"),
        )

    def test_selected_service_preflight_is_blocked_before_database_or_file_mutation(
        self,
    ):
        before = copy.deepcopy(self.config)
        with (
            patch("utils.service_backup_postgres.psycopg2.connect") as connection,
            patch("utils.service_backup_postgres._private_directory") as directory,
            patch(
                "utils.service_backup_postgres.PostgresServiceBackup._command"
            ) as command,
        ):
            with self.assertRaisesRegex(ServicePostgresError, "requires pgvector"):
                service_databases(self.config, "silo")
            with self.assertRaisesRegex(ServicePostgresError, "whole-installation"):
                ServiceBackupOperations.database_sets(
                    self.config,
                    {
                        "services": [
                            {"key": "silo", "instance_name": None, "id": "silo"}
                        ]
                    },
                )
        connection.assert_not_called()
        directory.assert_not_called()
        command.assert_not_called()
        self.assertEqual(self.config, before)
        self.assertEqual(self.secret.read_text(), "private-original-key-fixture")
        self.assertFalse((self.controller / "installation-backups").exists())

    def test_choices_explain_unavailable_extension_restore_without_leaking_secrets(
        self,
    ):
        result = ServiceBackupOperations(self.manager).choices()
        choice = next(row for row in result["services"] if row["id"] == "silo")
        self.assertFalse(choice["available"])
        message = " ".join(choice["blocking_reasons"])
        self.assertIn("pgvector", message)
        self.assertIn("native backup", message)
        self.assertIn("original encryption key", message)
        public = json.dumps(result)
        self.assertNotIn("private-original-key-fixture", public)
        self.assertNotIn("private-database-fixture", public)
        self.assertNotIn("postgresql://", public)

    def test_unreadable_silo_database_file_keeps_competing_ownership_blocked_and_choices_public(
        self,
    ):
        self.config["silo"]["env"].pop("DATABASE_URL")
        self.config["silo"]["env"]["DATABASE_URL_FILE"] = str(
            self.root / "absent-private-connection"
        )
        self.config["radarr"] = {
            "enabled": True,
            "process_name": "Radarr Test",
            "config_dir": str(self.root / "radarr"),
            "postgres_enabled": True,
        }
        with patch("utils.service_backup_postgres.psycopg2.connect") as connect:
            result = ServiceBackupOperations(self.manager).choices()
        row = next(item for item in result["services"] if item["id"] == "radarr")
        self.assertFalse(row["available"])
        self.assertIn("database identity is unavailable", row["blocking_reasons"][0])
        self.assertIn("ownership could not be excluded", row["blocking_reasons"][0])
        self.assertNotIn("absent-private-connection", json.dumps(result))
        self.assertNotIn("private-database-fixture", json.dumps(result))
        connect.assert_not_called()

    def test_whole_installation_keeps_managed_state_runtime_and_postgres_cluster(self):
        with patch.dict(
            os.environ,
            {"DUMB_AUTH_CONFIG_PATH": str(self.controller / "absent-users.json")},
        ):
            roots, _exclusions = collect_roots(
                self.config, self.config_path, self.manager.state_root, None
            )
        paths = {row["path"] for row in roots}
        self.assertIn(str(self.state), paths)
        self.assertIn(str(self.postgres), paths)
        self.assertIn(str(self.runtime), paths)
        self.assertNotIn("private-original-key-fixture", json.dumps(roots))
        self.assertTrue(self.secret.exists())
        self.assertTrue((self.postgres / "PG_VERSION").exists())
        self.assertFalse(Path(self.manager.state_root).exists())


if __name__ == "__main__":
    unittest.main()
