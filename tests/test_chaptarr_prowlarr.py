"""Explicit book indexer links through public setup dispatch, with no live services."""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from tests import test_setup_arr_reconciliation as fixtures
from utils.arrangement_helpers import schema_fields
from utils.arrangement_http import ApiError, ApiResponse
from utils.arrangement_link_actions import refresh_link_actions
from utils.integration_ownership import write_ownership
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

    def test_fresh_plan_only_retires_a_saved_assignment_on_explicit_removal(self):
        defaults = json.loads(
            (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
        )
        self.helper["arr_instances"] = ["chaptarr"]
        request = {"core_services": [{"name": "prowlarr", "instance_name": "Books"}]}
        self.values["prowlarr.Books::arr_instances"] = []

        def retirement(payload):
            plan = build_plan(payload, self.config, defaults, plan_id="a" * 32)
            return [a["target"] for a in plan["actions"] if a.get("retirement_pending")]

        self.assertEqual(retirement(request), [])
        self.assertEqual(retirement({**request, **self.payload}), ["chaptarr"])
        self.app["core_service"] = ""
        self.assertEqual(retirement({**request, **self.payload}), [])
        self.assertEqual(self.helper["arr_instances"], ["chaptarr"])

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

    def test_opt_out_revokes_selected_and_pending_retirement_without_writes(self):
        for retirement in (False, True):
            with self.subTest(retirement=retirement):
                self.app.update(core_service="decypharr", use_prowlarr=True)
                self.values["prowlarr.Books::arr_instances"] = ["chaptarr"]
                group = {
                    "id": "prowlarr.Books::arr_connections",
                    "service_key": "prowlarr",
                    "source": "prowlarr.Books",
                    "action": "arr_connections",
                }
                plan = {"actions": [group]}
                refresh_link_actions(plan, self.payload, self.config)
                edge = plan["actions"][1]
                edge.update(
                    execution="applied",
                    verification="passed",
                    evidence={"enabled": True},
                )
                if retirement:
                    self.values["prowlarr.Books::arr_instances"] = []
                    refresh_link_actions(plan, self.payload, self.config)
                    self.assertTrue(edge["retirement_pending"])
                    self.app["use_prowlarr"] = False
                else:
                    self.app["core_service"] = ""
                group.update(
                    verification="passed",
                    evidence={"level": "aggregated_connection_checks"},
                )
                refresh_link_actions(plan, self.payload, self.config)
                self.assertEqual(group["verification"], "stale")
                self.assertIsNone(group["evidence"])
                for key in (
                    "selected",
                    "required",
                    "retirement_pending",
                    "retirement_required",
                    "retryable",
                    "coverage_counted",
                    "previewable",
                ):
                    self.assertFalse(edge[key], key)
                self.assertIsNone(edge["evidence"])
                self.assertEqual(edge["execution"], "declined")
                self.assertNotEqual(edge["verification"], "passed")
                self.action = edge
                self.assertIn(
                    self.dispatch("retry")["execution"], {"declined", "waiting_input"}
                )
                self.assertFalse(self.calls)
                self.app.update(core_service="decypharr", use_prowlarr=True)
                self.values["prowlarr.Books::arr_instances"] = ["chaptarr"]
                refresh_link_actions(plan, self.payload, self.config)
                self.assertEqual(len(plan["actions"]), 2)
                self.assertTrue(edge["selected"])
                self.assertTrue(edge["retryable"])
                self.assertEqual(edge["verification"], "stale")
                self.assertEqual(edge["execution"], "planned")

    def ledger(self):
        files = list((self.root / "ledgers").glob("*.json"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text()
        self.assertNotIn("private-", text)
        return json.loads(text)

    def interrupt_write(self, verb):
        request = self.request

        def interrupt(method, path, **kwargs):
            response = request(method, path, **kwargs)
            if method == verb and not path.endswith("/test"):
                raise ApiError("Lost native response.")
            return response

        with patch.object(self, "request", side_effect=interrupt):
            self.assertEqual(self.dispatch()["execution"], "failed")
        self.assertIn("pending", self.ledger())

    def test_lost_create_response_recovers_only_the_unique_application_on_retry(self):
        self.interrupt_write("POST")
        self.assertRegex(self.apps[0]["name"], r"^DUMB Chaptarr [0-9a-f]{10}$")
        before = self.ledger()
        self.assertEqual(self.dispatch("recheck")["execution"], "waiting_input")
        self.assertEqual(self.ledger(), before)
        self.assertEqual(self.dispatch("retry")["verification"], "passed")
        self.assertEqual(self.ledger()["id"], 17)
        self.assertNotIn("pending", self.ledger())
        self.assertEqual(self.calls.count(("POST", "/api/v1/applications")), 1)
        self.assertEqual(len(self.apps), 1)

    def test_pending_create_cannot_adopt_an_identical_unmarked_or_changed_application(
        self,
    ):
        self.interrupt_write("POST")
        intent = self.ledger()
        saved = copy.deepcopy(self.apps[0])
        for change in (
            {"name": "DUMB Chaptarr"},
            {"syncLevel": "fullSync"},
            {"tags": [8]},
        ):
            self.apps = [{**saved, **change}]
            self.assertEqual(self.dispatch("retry")["execution"], "waiting_input")
            self.assertEqual(self.ledger(), intent)
        self.apps = [saved, {**saved, "id": 52}]
        self.assertEqual(self.dispatch("retry")["execution"], "waiting_input")
        self.apps = [saved]
        self.native.write_text("<Config><ApiKey>private-new-key</ApiKey></Config>")
        self.assertEqual(self.dispatch("retry")["execution"], "waiting_input")
        self.assertEqual(self.ledger(), intent)
        self.assertEqual(self.calls.count(("POST", "/api/v1/applications")), 1)
        self.assertFalse(any(method == "PUT" for method, _ in self.calls))

    def test_lost_policy_response_requires_original_id_and_recovers_without_rewrite(
        self,
    ):
        self.assertEqual(self.dispatch()["verification"], "passed")
        self.values["prowlarr.Books::sync_level"] = "fullSync"
        self.interrupt_write("PUT")
        self.assertEqual(self.apps[0]["syncLevel"], "fullSync")
        self.apps[0]["id"] = 18
        self.assertEqual(self.dispatch("retry")["execution"], "waiting_input")
        self.apps[0]["id"] = 17
        self.assertEqual(self.dispatch("retry")["verification"], "passed")
        self.assertNotIn("pending", self.ledger())
        self.assertEqual(self.calls.count(("PUT", "/api/v1/applications/17")), 1)

    def test_write_ahead_and_failed_final_ownership_save_are_safe_to_retry(self):
        def fail_final(path, record):
            if "pending" not in record:
                raise OSError("Cannot persist final receipt")
            write_ownership(path, record)

        with patch(
            "utils.chaptarr_prowlarr.write_ownership",
            side_effect=OSError("Cannot persist intent"),
        ):
            self.assertEqual(self.dispatch()["execution"], "failed")
            self.assertFalse(self.apps)
        with patch("utils.chaptarr_prowlarr.write_ownership", side_effect=fail_final):
            self.assertEqual(self.dispatch()["execution"], "failed")
        self.assertIn("pending", self.ledger())
        self.assertEqual(self.dispatch("retry")["verification"], "passed")
        self.assertNotIn("pending", self.ledger())
        self.assertEqual(len(self.apps), 1)
        self.assertEqual(self.calls.count(("POST", "/api/v1/applications")), 1)

    def test_write_failed_before_server_mutation_reuses_same_intent(self):
        request = self.request
        attempted = []

        def interrupt(method, path, **kwargs):
            if method == "POST" and path == "/api/v1/applications":
                attempted.append(kwargs["json"]["name"])
                raise ApiError("Connection failed")
            return request(method, path, **kwargs)

        with patch.object(self, "request", side_effect=interrupt):
            self.assertEqual(self.dispatch()["execution"], "failed")
        self.assertFalse(self.apps)
        self.assertEqual(self.dispatch("retry")["verification"], "passed")
        self.assertEqual([row["name"] for row in self.apps], attempted)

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
