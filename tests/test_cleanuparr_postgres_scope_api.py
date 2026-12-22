"""The dependency caller must retain the provider's scoped persistence."""

import ast
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from api.routers import process as process_router
from utils import cleanuparr_postgres as provider


class CleanuparrPostgresScopeApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.disk = self.root / "controller.json"
        self.configuration = {
            "postgres": {
                "enabled": False,
                "process_name": "PostgreSQL",
                "host": "127.0.0.1",
                "port": 5432,
                "user": "fixture",
                "password": "fixture-only",
                "databases": [],
            },
            "cleanuparr": {
                "instances": {
                    "Library": {
                        "enabled": True,
                        "process_name": "Cleanuparr Library",
                        "postgres_enabled": True,
                        "postgres_database": "cleanuparr_library",
                        "config_dir": str(self.root / "library"),
                        "env": {},
                    },
                    "Retained": {
                        "enabled": False,
                        "process_name": "Cleanuparr Retained",
                        "postgres_enabled": True,
                        "env": {"POSTGRES_DB": "retained_database"},
                    },
                }
            },
            "unrelated": {"enabled": False, "note": "saved"},
        }
        self.disk.write_text(json.dumps(self.configuration))
        self.configuration["unrelated"] = {"enabled": True, "note": "session-only"}
        self.atomic = Mock(
            side_effect=lambda value: self.disk.write_text(json.dumps(value))
        )
        self.manager = SimpleNamespace(
            config=self.configuration,
            file_path=str(self.disk),
            get=self.configuration.get,
            find_key_for_process=Mock(return_value=("cleanuparr", "Library")),
            _atomic_write=self.atomic,
            save_config=Mock(
                side_effect=lambda: self.disk.write_text(json.dumps(self.configuration))
            ),
        )
        self.service = self.configuration["cleanuparr"]["instances"]["Library"]
        self.updater = SimpleNamespace(auto_update=Mock())
        source = Path(__file__).resolve().parents[1] / "api/routers/process.py"
        tree = ast.parse(source.read_text())
        prepare_function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_prepare_arr_postgres_runtime"
        )
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "ensure_arr_postgres_dependency_running"
        )
        self.namespace = {
            "CONFIG_MANAGER": self.manager,
            "CONFIGURATION_WRITE_LOCK": process_router.CONFIGURATION_WRITE_LOCK,
            "_configuration_write": process_router._configuration_write,
            "find_service_config": process_router.find_service_config,
            "HTTPException": HTTPException,
            "SERVICE_POSTGRES_KEYS": set(),
            "arr_postgres_enabled": lambda _config: True,
            "configure_arr_postgres_runtime": Mock(return_value=True),
            "wait_for_process_running": Mock(return_value=True),
            "initialize_postgres_databases": Mock(return_value=(True, None)),
        }
        exec(  # noqa: S102 - trusted repository AST, isolated from live API state
            compile(
                ast.Module(body=[prepare_function, function], type_ignores=[]),
                str(source),
                "exec",
            ),
            self.namespace,
        )

    def invoke(self, service_key="cleanuparr"):
        self.namespace["ensure_arr_postgres_dependency_running"](
            service_key, self.service, self.updater, object(), Mock()
        )

    def test_success_keeps_unrelated_ram_and_disk_distinct_without_full_save(self):
        retained = copy.deepcopy(
            self.configuration["cleanuparr"]["instances"]["Retained"]
        )
        with patch.object(provider, "prepare_cleanuparr_database_config"):
            self.invoke()
        saved = json.loads(self.disk.read_text())
        self.manager.save_config.assert_not_called()
        self.atomic.assert_called_once()
        self.assertEqual(saved["unrelated"], {"enabled": False, "note": "saved"})
        self.assertEqual(
            self.configuration["unrelated"],
            {"enabled": True, "note": "session-only"},
        )
        self.assertTrue(saved["postgres"]["enabled"])
        self.assertEqual(
            saved["cleanuparr"]["instances"]["Library"]["env"]["DATABASE_PROVIDER"],
            "postgres",
        )
        self.assertEqual(saved["cleanuparr"]["instances"]["Retained"], retained)
        self.assertEqual(
            self.configuration["cleanuparr"]["instances"]["Retained"], retained
        )
        self.assertIs(
            self.configuration["cleanuparr"]["instances"]["Library"], self.service
        )
        self.updater.auto_update.assert_not_called()
        self.namespace["initialize_postgres_databases"].assert_called_once()

    def test_external_provider_does_not_prepare_or_save_controller_configuration(self):
        with (
            patch.object(
                provider,
                "cleanuparr_database_selection",
                return_value={"managed": False},
            ),
            patch.object(provider, "configure_cleanuparr_postgres_runtime") as prepare,
        ):
            self.invoke()
        prepare.assert_not_called()
        self.atomic.assert_not_called()
        self.manager.save_config.assert_not_called()

    def test_missing_exact_instance_returns_domain_error_before_writes_or_start(self):
        self.manager.find_key_for_process.return_value = (None, None)
        with self.assertRaises(HTTPException) as raised:
            self.invoke()
        self.assertEqual(raised.exception.status_code, 400)
        self.atomic.assert_not_called()
        self.manager.save_config.assert_not_called()
        self.updater.auto_update.assert_not_called()

    def test_other_provider_retains_its_existing_persistence_contract(self):
        self.invoke("sonarr")
        self.namespace["configure_arr_postgres_runtime"].assert_called_once()
        self.manager.save_config.assert_called_once()


if __name__ == "__main__":
    unittest.main()
