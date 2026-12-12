"""An old two-store dashboard cannot authorize a Chaptarr three-store job."""

import ast
import asyncio
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError


class ChaptarrScopeAdmissionTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "api/routers/process.py"
        tree = ast.parse(source.read_text())
        names = {"PostgresMigrationStartRequest", "postgres_migration_start"}
        nodes = [node for node in tree.body if getattr(node, "name", None) in names]
        self.assertEqual(len(nodes), 2)
        for node in nodes:
            node.decorator_list = []
        self.manager = Mock()
        self.manager.create_job.return_value = {"status": "queued"}
        self.config = types.SimpleNamespace(
            find_key_for_process=lambda name: ("chaptarr", None)
        )

        async def threadpool(function, *args):
            return function(*args)

        self.scope = {
            "BaseModel": BaseModel,
            "ConfigDict": ConfigDict,
            "Depends": lambda function: None,
            "get_process_handler": None,
            "get_api_state": None,
            "get_logger": None,
            "get_optional_current_user": None,
            "HTTPException": HTTPException,
            "run_in_threadpool": threadpool,
            "CONFIG_MANAGER": self.config,
            "logger": Mock(),
        }
        exec(  # noqa: S102 - trusted repository AST, isolated from live API state
            compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"),
            self.scope,
        )
        self.model = self.scope["PostgresMigrationStartRequest"]
        module = types.ModuleType("utils.arr_postgres_migration")
        module.POSTGRES_MIGRATION_MANAGER = self.manager
        module.PostgresMigrationError = type(
            "ScopedMigrationError", (RuntimeError,), {}
        )
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))

    def request(self, **extra):
        return self.model(
            process_name="Fixture Books",
            confirmation="MIGRATE Fixture Books",
            acknowledge_unsupported=True,
            acknowledge_backup=True,
            acknowledge_target_reset=True,
            **extra,
        )

    def invoke(self, request):
        return asyncio.run(
            self.scope["postgres_migration_start"](
                request,
                process_handler=object(),
                api_state=object(),
                logger=Mock(),
                current_user="operator",
            )
        )

    def test_old_two_store_client_is_refused_before_any_job_is_queued(self):
        request = self.request()
        self.assertFalse(request.acknowledge_chaptarr_scope)
        with self.assertRaises(HTTPException) as raised:
            self.invoke(request)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("main, cache", raised.exception.detail)
        self.manager.create_job.assert_not_called()

    def test_explicit_full_scope_acknowledgment_admits_existing_job_protocol(self):
        self.assertEqual(
            self.invoke(self.request(acknowledge_chaptarr_scope=True)),
            {"status": "queued"},
        )
        args = self.manager.create_job.call_args.args
        self.assertEqual(len(args), 11)
        self.assertEqual(
            args[4:8], ("Fixture Books", "rehearsal", False, "MIGRATE Fixture Books")
        )

    def test_other_services_keep_legacy_request_and_job_contract(self):
        self.config.find_key_for_process = lambda name: ("radarr", "Default")
        self.assertEqual(self.invoke(self.request()), {"status": "queued"})
        self.manager.create_job.assert_called_once()

    def test_required_cache_has_no_unreviewed_opt_out_field(self):
        with self.assertRaises(ValidationError):
            self.request(acknowledge_chaptarr_scope=True, include_cache=False)
        self.manager.create_job.assert_not_called()


if __name__ == "__main__":
    unittest.main()
