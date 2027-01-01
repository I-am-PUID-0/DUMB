"""Chaptarr host guidance is informational even when connections are automated."""

import copy
import json
from pathlib import Path
import unittest

from utils.arrangement_plan import build_plan


class ChaptarrHostGuidanceTests(unittest.TestCase):
    def test_account_step_explains_remote_access_without_changing_host_policy(self):
        defaults = json.loads(
            (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
        )
        current = copy.deepcopy(defaults)
        current["chaptarr"]["env"][
            "Chaptarr__Server__AllowedHosts"
        ] = "private.example.invalid"
        before = copy.deepcopy(current)
        for core in ("", "decypharr"):
            with self.subTest(core=core):
                plan = build_plan(
                    {
                        "core_services": [{"name": core}] if core else [],
                        "optional_services": ["chaptarr"],
                        "optional_service_options": {
                            "chaptarr": {"core_service": core}
                        },
                    },
                    current,
                    defaults,
                    plan_id="a" * 32,
                )
                account = next(
                    item
                    for item in plan["actions"]
                    if item["id"] == "chaptarr::account"
                )
                self.assertEqual(account["automation"], "manual")
                self.assertTrue(account["required"])
                for phrase in (
                    "Settings > General > Host",
                    "Allowed Hosts",
                    "Authentication Required",
                    "Enabled",
                    "reverse-proxy",
                    "Traefik",
                    "ports",
                ):
                    self.assertIn(phrase, account["instructions"])
                self.assertNotIn("private.example.invalid", json.dumps(account))
                self.assertEqual(current, before)
