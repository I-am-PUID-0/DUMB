"""Silo administrator and library actions have separate, explicit consent."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

from utils.arrangement_media import apply_media, inspect_media
from utils.arrangement_plan import build_plan
from utils.arrangement_silo import schema_fields
from utils.arrangement_state import SetupCoordinator
from tests.test_arrangement_silo import NativeSiloClient

DEFAULTS = json.loads(
    (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
)


class SiloGuideContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = copy.deepcopy(DEFAULTS)
        self.client = NativeSiloClient()
        self.payload = {"core_services": [{"name": "silo"}], "optional_services": []}
        self.drafts = [
            {
                "name": name,
                "media_type": kind,
                "paths": [path],
                "create_if_missing": True,
                "scan_on_create": False,
            }
            for name, kind, path in (
                ("Movies", "movie", "/media/movies"),
                ("Shows", "show", "/media/shows"),
            )
        ]

    @staticmethod
    def actions(record):
        return {
            row["action"]: row for row in record["actions"] if row["source"] == "silo"
        }

    def coordinator(self):
        def inspect(action, payload, operation):
            if action["action"] == "runtime":
                return {"execution": "already_present", "verification": "passed"}
            return inspect_media(
                action, self.config, payload, client_factory=self.client.factory
            )

        manager = SetupCoordinator(
            self.temp.name,
            configuration=lambda: self.config,
            defaults=lambda: DEFAULTS,
            start_services=lambda payload: None,
            discover_fields=schema_fields,
            inspect_action=inspect,
            apply_action=lambda action, payload, operation: apply_media(
                action, self.config, payload, client_factory=self.client.factory
            ),
            autostart=False,
        )
        self.addCleanup(manager.shutdown)
        return manager

    def test_plan_scopes_silo_forms_and_advertises_mandatory_scan_consent(self):
        plan = build_plan(
            self.payload,
            self.config,
            DEFAULTS,
            plan_id="a" * 32,
            discover_fields=schema_fields,
        )
        actions = self.actions(plan)
        self.assertEqual(
            set(actions["account"]["input_fields"]),
            {
                "silo::admin_username",
                "silo::admin_email",
                "silo::admin_password",
                "silo::api_key",
            },
        )
        self.assertEqual(
            set(actions["libraries"]["input_fields"]),
            {"silo::libraries", "silo::api_key"},
        )
        self.assertEqual(
            set(actions["protection"]["input_fields"]),
            {
                "silo::api_key",
                "silo::save_protection_key",
                "silo::disable_empty_trash",
                "silo::disable_autoscan",
            },
        )
        field = next(
            row
            for row in plan["arrangement_schema"]["fields"]
            if row["key"] == "silo::libraries"
        )
        self.assertTrue(field["requires_scan_on_create"])
        self.assertTrue(field["path_browser"])

    def test_retained_run_fields_are_corrected_without_rewriting_saved_records(self):
        manager = self.coordinator()
        plan = manager.plan(self.payload)
        run = manager.start(plan["plan_id"], "silo-retained-fields")
        manager.run_pending(run["run_id"])
        for kind, identifier in (("run", run["run_id"]), ("plan", plan["plan_id"])):
            record = manager.store.read(kind, identifier)
            all_fields = [row["key"] for row in record["arrangement_schema"]["fields"]]
            for action in record["actions"]:
                action["input_fields"] = all_fields
            field = next(
                row
                for row in record["arrangement_schema"]["fields"]
                if row["key"] == "silo::libraries"
            )
            field.pop("path_browser", None)
            field.pop("requires_scan_on_create", None)
            manager.store.write(kind, identifier, record)
            path = Path(self.temp.name) / f"{kind}-{identifier}.json"
            before = path.read_bytes()
            returned = (
                manager.get_run(identifier)
                if kind == "run"
                else manager.get_plan(identifier)
            )
            self.assertNotIn(
                "silo::libraries", self.actions(returned)["account"]["input_fields"]
            )
            returned_field = next(
                row
                for row in returned["arrangement_schema"]["fields"]
                if row["key"] == "silo::libraries"
            )
            self.assertTrue(returned_field["requires_scan_on_create"])
            self.assertTrue(returned_field["path_browser"])
            self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(
            "silo::libraries", self.actions(manager.latest())["account"]["input_fields"]
        )

    def test_account_apply_keeps_two_library_drafts_until_separate_scan_authorization(
        self,
    ):
        manager = self.coordinator()
        plan = manager.plan(self.payload)
        run = manager.start(plan["plan_id"], "silo-two-library-drafts")
        identifier = run["run_id"]
        manager.run_pending(identifier)
        manager.operate(
            identifier,
            "apply",
            action_id="silo::account",
            values={
                "silo::admin_username": "fixture-admin",
                "silo::admin_email": "admin@example.test",
                "silo::admin_password": "fixture-initial-password",
                "silo::libraries": self.drafts,
            },
        )
        manager.run_pending(identifier)
        actions = self.actions(manager.get_run(identifier))
        self.assertEqual(
            (actions["account"]["execution"], actions["account"]["verification"]),
            ("applied", "passed"),
        )
        self.assertEqual(actions["account"]["evidence"]["libraries_created"], 0)
        self.assertNotEqual(actions["libraries"]["verification"], "passed")
        self.assertEqual(self.client.libraries, [])
        private = manager.store.read("inputs", plan["plan_id"])["payload"][
            "arrangement"
        ]["values"]
        self.assertEqual(private["silo::libraries"], self.drafts)
        self.assertEqual(private["silo::api_key"], "fixture-dedicated-key")
        self.assertNotIn("silo::admin_password", private)
        manager.operate(identifier, "apply", action_id="silo::libraries")
        manager.run_pending(identifier)
        pending = self.actions(manager.get_run(identifier))["libraries"]
        self.assertEqual(pending["execution"], "waiting_input")
        self.assertEqual(pending["missing_inputs"], ["silo::libraries"])
        self.assertEqual(pending["evidence"]["creation_approvals_missing"], 0)
        self.assertEqual(pending["evidence"]["scan_approvals_missing"], 2)
        self.assertEqual(self.client.libraries, [])
        approved = [{**row, "scan_on_create": True} for row in self.drafts]
        manager.operate(
            identifier,
            "apply",
            action_id="silo::libraries",
            values={"silo::libraries": approved},
        )
        manager.run_pending(identifier)
        result = self.actions(manager.get_run(identifier))["libraries"]
        self.assertEqual(
            (result["execution"], result["verification"]), ("applied", "passed")
        )
        self.assertEqual(result["evidence"]["libraries_created"], 2)
        self.assertEqual(result["evidence"]["initial_scans_requested"], 2)
        self.assertEqual(
            [row["type"] for row in self.client.libraries], ["movies", "series"]
        )
        manager.operate(identifier, "recheck", action_id="silo::libraries")
        manager.run_pending(identifier)
        self.assertEqual(
            self.actions(manager.get_run(identifier))["libraries"]["execution"],
            "already_present",
        )
        self.assertEqual(
            sum(
                method == "POST" and path == "/api/v2/libraries"
                for method, path, _ in self.client.calls
            ),
            2,
        )
        self.assertEqual(
            sum(path == "/api/v2/auth/setup" for _, path, _ in self.client.calls), 1
        )
        self.assertNotIn(
            "fixture-dedicated-key", json.dumps(manager.get_run(identifier))
        )
