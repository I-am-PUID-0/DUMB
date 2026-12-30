"""Explicit book indexer links through public setup dispatch, with no live services."""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from tests import test_setup_arr_reconciliation as fixtures
from utils.arrangement_helpers import schema_fields
from utils.arrangement_http import ApiResponse
from utils.arrangement_links import apply_link, inspect_link
from utils.arrangement_plan import build_plan
from utils.arrangement_runtime import ArrangementRuntime


class ChaptarrProwlarrTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        xml = self.root / "prowlarr.xml"
        xml.write_text(
            "<Config><ApiKey>private-source-key</ApiKey><UrlBase>/indexers</UrlBase></Config>"
        )
        self.native = self.root / "config.xml"
        self.native.write_text("<Config><ApiKey>private-target-key</ApiKey></Config>")
        self.app = {
            "enabled": True,
            "port": 8789,
            "config_dir": temp.name,
            "core_service": "decypharr",
            "use_prowlarr": True,
        }
        self.helper = {"enabled": True, "port": 9696, "config_file": str(xml)}
        self.config = {
            "chaptarr": self.app,
            "prowlarr": {"instances": {"Books": self.helper}},
        }
        self.action = {
            "source": "prowlarr.Books",
            "service_key": "prowlarr",
            "action": "arr_connection",
            "target": "chaptarr",
        }
        self.values = {"prowlarr.Books::arr_instances": ["chaptarr"]}
        self.payload = {"arrangement": {"values": self.values}}
        self.schemas = [
            {
                "implementation": "Readarr",
                "configContract": "ReadarrSettings",
                "fields": [
                    {"name": name, "value": ""}
                    for name in ("apiKey", "baseUrl", "prowlarrUrl", "syncCategories")
                ],
            }
        ]
        self.calls = []
        self.apps = []
        self.findings = []
        self.on_test = None

    def factory(self, url, **kwargs):
        self.assertEqual(url, "http://127.0.0.1:9696/indexers")
        self.assertEqual(kwargs["headers"], {"X-Api-Key": "private-source-key"})
        self.assertTrue(kwargs["managed"])
        return self

    def request(self, method, path, **kwargs):
        self.calls.append((method, path))
        self.assertTrue(path.startswith("/api/v1/applications"))
        if path.endswith("/schema"):
            value = self.schemas
        elif path.endswith("/test"):
            if self.on_test:
                self.on_test()
            value = self.findings
        elif method == "GET":
            value = copy.deepcopy(self.apps)
            for row in value:
                for field in row["fields"]:
                    if field["name"] == "apiKey":
                        field["value"] = "********"
        elif method == "POST":
            value = {**kwargs["json"], "id": 17}
            self.apps.append(value)
        else:
            self.assertEqual((method, path), ("PUT", "/api/v1/applications/17"))
            value = kwargs["json"]
            self.apps[0] = value
        return ApiResponse(200, json.dumps(value).encode())

    def dispatch(self, operation="apply"):
        callback = (
            inspect_link
            if operation in {"preview", "inspect", "recheck"}
            else apply_link
        )
        result = callback(
            self.action,
            self.config,
            self.payload,
            operation,
            client_factory=self.factory,
            ownership_directory=str(self.root / "ledgers"),
        )
        self.assertNotIn("private-", json.dumps(result))
        return result

    def test_only_an_explicit_opted_in_core_exposes_the_singleton(self):
        for overrides in (
            {"enabled": False},
            {"use_prowlarr": False},
            {"core_service": ""},
            {"core_service": "unsupported"},
        ):
            with self.subTest(overrides=overrides):
                self.config["chaptarr"] = {**self.app, **overrides}
                fields = schema_fields(self.action, self.config, self.payload)
                self.assertEqual(fields[-1]["options"], [])
                self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.config["chaptarr"] = self.app
        self.assertEqual(
            schema_fields(self.action, self.config, self.payload)[-1]["options"],
            [{"value": "chaptarr", "label": "Chaptarr"}],
        )
        self.values.clear()
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.helper["arr_instances"] = []
        self.assertEqual(self.dispatch()["execution"], "declined")
        self.helper["arr_instances"] = ["chaptarr"]
        self.native.unlink()
        self.assertEqual(self.dispatch()["execution"], "waiting_dependency")
        self.assertFalse(self.calls)

    def test_real_plan_emits_one_exact_opted_in_edge_with_runtime_prerequisites(self):
        defaults = json.loads(
            (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
        )
        payload = {
            **self.payload,
            "core_services": [
                {"name": "prowlarr", "instance_name": "Books"},
                {"name": "decypharr"},
            ],
            "optional_services": ["chaptarr"],
            "optional_service_options": {
                "chaptarr": {"core_service": "decypharr", "use_prowlarr": True}
            },
        }
        runtime = ArrangementRuntime(Mock(config=defaults), Mock(), Mock(), Mock())
        plan = build_plan(
            payload,
            defaults,
            defaults,
            plan_id="a" * 32,
            discover_fields=runtime.schema_fields,
        )
        edges = [
            item
            for item in plan["actions"]
            if item.get("target") == "chaptarr" and item["action"] == "arr_connection"
        ]
        self.assertEqual(len(edges), 1)
        self.assertTrue(edges[0]["required"])
        self.assertIn("chaptarr::runtime", edges[0]["prerequisites"])
        self.assertIn("prowlarr.Books::runtime", edges[0]["prerequisites"])
        self.assertEqual(edges[0]["source"], "prowlarr.Books")
        self.assertIn("prowlarr.Books::sync_level", edges[0]["input_fields"])
        self.assertNotIn("prowlarr.Books::adopt_existing", edges[0]["input_fields"])

    def test_preview_apply_retry_and_masked_readback_use_one_owned_connection(self):
        proposal = self.dispatch("preview")
        self.assertTrue(proposal["evidence"]["preview_id"])
        self.assertEqual(self.dispatch("recheck")["execution"], "waiting_input")
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        result = self.dispatch()
        self.assertEqual(result["verification"], "passed", result)
        self.assertEqual(
            self.calls[-5:],
            [
                ("POST", "/api/v1/applications/test"),
                ("GET", "/api/v1/applications"),
                ("POST", "/api/v1/applications"),
                ("GET", "/api/v1/applications"),
                ("POST", "/api/v1/applications/test"),
            ],
        )
        self.assertEqual(self.apps[0]["implementation"], "Readarr")
        self.assertEqual(self.apps[0]["syncLevel"], "addOnly")
        fields = {item["name"]: item["value"] for item in self.apps[0]["fields"]}
        self.assertEqual(fields["baseUrl"], "http://127.0.0.1:8789/chaptarr")
        self.assertEqual(fields["prowlarrUrl"], "http://127.0.0.1:9696/indexers")
        self.assertEqual(fields["apiKey"], "private-target-key")
        self.assertIn(3030, fields["syncCategories"])
        self.assertIn(7000, fields["syncCategories"])
        self.assertEqual(self.dispatch("retry")["execution"], "already_present")
        self.assertEqual(self.dispatch("recheck")["verification"], "passed")
        self.assertEqual(len(self.apps), 1)
        for ledger in (self.root / "ledgers").glob("*.json"):
            self.assertNotIn("private-", ledger.read_text())

    def test_cancellation_and_drift_during_test_block_new_connections(self):
        self.action["_cancel_requested"] = lambda: True
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(self.calls)
        self.action.pop("_cancel_requested")
        self.on_test = lambda: self.app.update(use_prowlarr=False)
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(self.apps)
        self.app["use_prowlarr"] = True
        self.on_test = lambda: self.native.write_text(
            "<Config><ApiKey>rotated-key</ApiKey></Config>"
        )
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(self.apps)
        self.on_test = lambda: self.helper.update(port=9697)
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(self.apps)

    def test_stale_setup_input_and_concurrent_manual_add_are_preserved(self):
        self.payload["optional_service_options"] = {
            "chaptarr": {"core_service": "altmount"}
        }
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(self.calls)
        self.payload.pop("optional_service_options")
        self.helper["arr_instances"] = []
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(self.calls)
        self.helper["arr_instances"] = ["chaptarr"]
        self.on_test = lambda: self.apps.append(
            {"id": 1, "name": "Chaptarr", "fields": []}
        )
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertEqual([row["id"] for row in self.apps], [1])

    def test_policy_and_retirement_are_scoped_and_preserve_disabled_state(self):
        self.values["prowlarr.Books::sync_level"] = "fullSync"
        self.assertEqual(self.dispatch()["verification"], "passed")
        self.assertEqual(self.apps[0]["syncLevel"], "fullSync")
        self.values.pop("prowlarr.Books::sync_level")
        self.assertEqual(self.dispatch()["execution"], "already_present")
        self.values["prowlarr.Books::arr_instances"] = []
        self.action["retirement_required"] = True
        self.assertEqual(self.dispatch("recheck")["execution"], "waiting_input")
        self.assertTrue(self.dispatch()["evidence"]["retired"])
        self.assertEqual(self.apps[0]["syncLevel"], "disabled")
        self.assertEqual(self.dispatch("recheck")["verification"], "passed")
        self.values["prowlarr.Books::arr_instances"] = ["chaptarr"]
        self.assertEqual(self.dispatch()["verification"], "unavailable")
        self.assertEqual(self.apps[0]["syncLevel"], "disabled")

    def test_unknown_schemas_and_failed_native_test_prevent_creation(self):
        original = self.schemas
        for schemas in (
            [],
            original * 2,
            [{**original[0], "implementation": "ReadarrLegacy"}],
            [{**original[0], "configContract": "ForeignSettings"}],
            [{**original[0], "fields": original[0]["fields"][:-1]}],
        ):
            self.schemas = schemas
            self.assertEqual(self.dispatch()["automation"], "unknown")
        self.schemas = original
        self.findings = [{"errorMessage": "private-upstream-response"}]
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertEqual(self.apps, [])

    def test_existing_native_or_drifted_owned_app_is_not_overwritten(self):
        self.apps = [
            {
                "id": 1,
                "name": "Personal",
                "implementation": "Readarr",
                "fields": [
                    {"name": "baseUrl", "value": "http://localhost:8789/chaptarr"}
                ],
            }
        ]
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.apps.clear()
        self.assertEqual(self.dispatch()["verification"], "passed")
        self.apps[0]["syncLevel"] = "disabled"
        self.values["prowlarr.Books::sync_level"] = "fullSync"
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.native.write_text("<Config><ApiKey>private-rotated-key</ApiKey></Config>")
        self.assertEqual(self.dispatch()["execution"], "waiting_input")
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_legacy_startup_does_not_enroll_the_explicit_setup_edge(self):
        fixture = fixtures.ProwlarrReconciliationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.instance["arr_instances"] = ["chaptarr"]
        fixture.config.config["chaptarr"] = self.app
        outcome, results = fixture.run_patch()
        self.assertTrue(outcome[0], outcome)
        self.assertFalse(results)
        self.assertFalse(fixture.api.apps)
