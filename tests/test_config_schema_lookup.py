"""Regex-named instances retain their editor and save validation contracts."""

import asyncio
import copy
from functools import wraps
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def isolated_router(method):
    @wraps(method)
    def run(self):
        identifier = f"{type(self).__name__}.{method.__name__}"
        if os.environ.get("DUMB_SCHEMA_LOOKUP_TEST") == identifier:
            return method(self)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "unittest",
                "tests.test_config_schema_lookup." + identifier,
            ],
            cwd=ROOT,
            env={**os.environ, "DUMB_SCHEMA_LOOKUP_TEST": identifier},
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    return run


class ConfigSchemaLookupTests(unittest.TestCase):
    @isolated_router
    def test_pattern_properties_uses_json_schema_regex_matching(self):
        with tempfile.TemporaryDirectory(prefix="dumb-schema-lookup-") as temporary:
            with patch.dict(
                os.environ, {"DUMB_AUTH_CONFIG_PATH": str(Path(temporary) / "users")}
            ):
                from api.routers.config import find_schema

        schema = {
            "patternProperties": {
                "^[A-Za-z0-9 _-]{1,80}$": {"type": "object"},
                "[0-9]+\\.log$": {"type": "string"},
            }
        }
        self.assertEqual(find_schema(schema, ["Movies 4K"]), {"type": "object"})
        self.assertEqual(find_schema(schema, ["123.log"]), {"type": "string"})
        for invalid in ("", "invalid/name", "a" * 81, "[0-9]+\\.log$"):
            with self.subTest(invalid=invalid):
                self.assertIsNone(find_schema(schema, [invalid]))

    @isolated_router
    def test_shipped_cleanuparr_schema_is_available_and_saves_stay_validated(self):
        with tempfile.TemporaryDirectory(prefix="dumb-schema-lookup-") as temporary:
            with patch.dict(
                os.environ, {"DUMB_AUTH_CONFIG_PATH": str(Path(temporary) / "users")}
            ):
                from fastapi import HTTPException
                from api.routers import config as router

                defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
                schema = json.loads(
                    (ROOT / "utils/dumb_config_schema.json").read_text()
                )
                template = defaults["cleanuparr"]["instances"]["Default"]
                instances = {
                    name: {**copy.deepcopy(template), "process_name": "Cleaner " + name}
                    for name in ("Default", "Library 4K", "Library-2")
                }
                manager = SimpleNamespace(
                    config={"cleanuparr": {"instances": instances}},
                    schema=schema,
                    save_config=Mock(),
                    find_key_for_process=lambda process: ("cleanuparr", process[8:]),
                )
                with (
                    patch.object(router, "CONFIG_MANAGER", manager),
                    patch.object(router, "record_config_change"),
                    patch.object(
                        router,
                        "infinidysk_namespace_migration_active",
                        return_value=False,
                    ),
                ):
                    for name, settings in instances.items():
                        process = settings["process_name"]
                        selected = router.get_service_config_schema(
                            router.ProcessSchemaRequest(process_name=process)
                        )
                        self.assertEqual(
                            selected["properties"]["port"]["type"], "integer"
                        )
                        siblings = copy.deepcopy(instances)
                        request = router.ConfigUpdateRequest(
                            process_name=process,
                            updates={"log_level": "DEBUG"},
                            persist=True,
                        )
                        saved = asyncio.run(
                            router.update_config(request, logger=Mock())
                        )
                        self.assertTrue(saved["persisted"])
                        manager.save_config.assert_called_with(process_name=process)
                        for other in instances:
                            if other != name:
                                self.assertEqual(instances[other], siblings[other])
                        before = copy.deepcopy(instances)
                        calls = manager.save_config.call_count
                        with self.assertRaises(HTTPException) as raised:
                            asyncio.run(
                                router.update_config(
                                    router.ConfigUpdateRequest(
                                        process_name=process,
                                        updates={"port": "not-an-integer"},
                                        persist=True,
                                    ),
                                    logger=Mock(),
                                )
                            )
                        self.assertEqual(raised.exception.status_code, 400)
                        self.assertIn("Validation error", raised.exception.detail)
                        self.assertEqual(instances, before)
                        self.assertEqual(manager.save_config.call_count, calls)
