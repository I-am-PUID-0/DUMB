"""Consented native protection settings never replay or invent runtime proof."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

from tests.test_arrangement_silo import NativeSiloClient
from utils.arrangement_http import ApiError, ApiResponse
from utils.arrangement_media import apply_media, inspect_media
from utils.arrangement_silo import schema_fields
from utils.arrangement_state import SetupCoordinator
from utils.arrangement_action_fields import silo_protection_proof

DEFAULTS = json.loads(
    (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
)


class SettingsClient(NativeSiloClient):
    def __init__(self):
        super().__init__()
        self.fresh = False
        self.fail_path = None
        self.fail_status = None
        self.after_put = None
        self.before_put = None
        self.before_autoscan_read = None

    def request(self, method, path, **kwargs):
        if (
            method == "GET"
            and path == "/api/v2/admin/autoscan/settings"
            and self.before_autoscan_read
        ):
            self.before_autoscan_read()
        if method != "PUT":
            return super().request(method, path, **kwargs)
        self.calls.append((method, path, kwargs))
        if self.before_put:
            self.before_put()
        if path == self.fail_path and self.fail_status:
            return ApiResponse(self.fail_status, b"{}")
        if path == "/api/v2/admin/settings":
            assert kwargs["headers"] == {
                "If-Match": f'"settings-{self.settings_revision}"'
            }
            assert kwargs["json"] == {
                "values": {"scanner.empty_trash_after_scan": "false"}
            }
            self.trash = "false"
            self.settings_revision += 1
            self.restart_required = True
        elif path == "/api/v2/admin/autoscan/settings":
            assert kwargs["headers"] == {}
            assert kwargs["json"] == {
                "enabled": False,
                "default_poll_interval_seconds": self.poll_interval,
                "debounce_seconds": self.debounce,
            }
            self.autoscan = False
        else:
            raise AssertionError(path)
        if self.after_put:
            self.after_put()
        if path == self.fail_path:
            raise ApiError(stage="timeout")
        return ApiResponse(200, b"{}")


class SiloProtectionSettingsTests(unittest.TestCase):
    def setUp(self):
        self.client = SettingsClient()
        self.client.trash = "true"
        self.config = copy.deepcopy(DEFAULTS)
        self.config["silo"]["enabled"] = True
        self.values = {"silo::api_key": "fixture-dedicated-key"}
        self.payload = {
            "core_services": [{"name": "silo"}],
            "arrangement": {"values": self.values},
        }
        self.action = {"source": "silo", "service_key": "silo", "action": "protection"}
        self.action["_record_progress"] = lambda changes: self.action.update(
            copy.deepcopy(changes)
        )

    def run_action(self, apply=True):
        callback = apply_media if apply else inspect_media
        result = callback(
            self.action, self.config, self.payload, client_factory=self.client.factory
        )
        self.action["pending_protection_restart"] = copy.deepcopy(
            result.get("pending_protection_restart")
        )
        return result

    def puts(self):
        return [row for row in self.client.calls if row[0] == "PUT"]

    def restart(self, minute):
        self.client.started_at = f"2026-01-01T00:{minute:02}:00Z"
        self.client.restart_required = False

    def test_unchecked_and_readonly_operations_never_write_even_with_agreements(self):
        self.assertEqual(self.run_action()["execution"], "waiting_input")
        self.values.update(
            {"silo::disable_empty_trash": True, "silo::disable_autoscan": True}
        )
        self.run_action(apply=False)
        self.assertEqual(self.puts(), [])

    def test_empty_trash_uses_real_case_insensitive_etag_then_requires_restart(self):
        for header in ("ETag", "Etag", "etag"):
            with self.subTest(header=header):
                self.client.trash = "true"
                self.client.etag_header = header
                self.values["silo::disable_empty_trash"] = True
                result = self.run_action()
                self.assertFalse(result["evidence"]["runtime_verified"])
                self.assertTrue(result["evidence"]["restart_required"])
                self.assertEqual(result["verification"], "partial")
                self.assertEqual(
                    result["evidence"]["setting_changes"][0]["state"], "changed"
                )
                count = len(self.puts())
                self.assertFalse(
                    self.run_action(apply=False)["evidence"]["runtime_verified"]
                )
                self.assertEqual(len(self.puts()), count)
                self.restart(len(self.puts()))
                self.assertTrue(
                    self.run_action(apply=False)["evidence"]["runtime_verified"]
                )

    def test_autoscan_preserves_polling_and_does_not_cancel_running_work(self):
        self.client.trash = "false"
        self.client.autoscan = True
        self.client.running_polls = [{"id": "fixture-poll"}]
        self.client.task_state = "running"
        self.values["silo::disable_autoscan"] = True
        result = self.run_action()
        self.assertEqual(len(self.puts()), 1)
        self.assertTrue(result["evidence"]["restart_required"])
        self.assertFalse(result["evidence"]["runtime_verified"])
        self.restart(1)
        self.assertFalse(self.run_action(apply=False)["evidence"]["runtime_verified"])
        self.client.running_polls = []
        self.client.task_state = "idle"
        self.assertTrue(self.run_action(apply=False)["evidence"]["runtime_verified"])
        self.assertEqual((self.client.poll_interval, self.client.debounce), (300, 10))
        self.assertTrue(
            all(method in {"GET", "PUT"} for method, _, _ in self.client.calls)
        )

    def test_new_autoscan_choices_abort_without_overwriting_or_fake_ifmatch(self):
        self.client.trash = "false"
        self.client.autoscan = True
        reads = [0]

        def changed():
            reads[0] += 1
            if reads[0] == 2:
                self.client.poll_interval = 900

        self.client.before_autoscan_read = changed
        self.values["silo::disable_autoscan"] = True
        result = self.run_action()
        self.assertEqual(self.puts(), [])
        self.assertEqual(self.client.poll_interval, 900)
        self.assertIn("changed during this attempt", result["reason"])

    def test_guard_conflict_is_not_replayed(self):
        self.client.fail_path = "/api/v2/admin/settings"
        self.client.fail_status = 412
        self.values["silo::disable_empty_trash"] = True
        result = self.run_action()
        self.assertEqual(len(self.puts()), 1)
        self.assertEqual(self.client.trash, "true")
        self.assertFalse(result["retryable"])
        self.assertIsNone(result["pending_protection_restart"])

    def test_uncertain_write_requires_post_observation_baseline_then_later_restart(
        self,
    ):
        self.client.trash = "false"
        self.client.autoscan = True
        self.client.fail_path = "/api/v2/admin/autoscan/settings"
        self.values["silo::disable_autoscan"] = True
        result = self.run_action()
        self.assertEqual(
            result["pending_protection_restart"]["phase"], "write_unconfirmed"
        )
        self.restart(1)
        result = self.run_action(apply=False)
        self.assertEqual(
            result["pending_protection_restart"]["started_at"], self.client.started_at
        )
        self.assertFalse(result["evidence"]["runtime_verified"])
        self.restart(2)
        self.assertTrue(self.run_action(apply=False)["evidence"]["runtime_verified"])
        self.assertEqual(len(self.puts()), 1)

    def test_restart_before_put_does_not_satisfy_post_write_restart_hold(self):
        self.client.trash = "false"
        self.client.autoscan = True
        self.client.before_put = lambda: self.restart(1)
        self.values["silo::disable_autoscan"] = True
        result = self.run_action()
        self.assertEqual(
            result["pending_protection_restart"]["started_at"], self.client.started_at
        )
        self.assertFalse(result["evidence"]["runtime_verified"])
        self.restart(2)
        self.assertTrue(self.run_action(apply=False)["evidence"]["runtime_verified"])

    def test_changed_server_identity_never_clears_a_restart_hold(self):
        self.values["silo::disable_empty_trash"] = True
        self.run_action()
        hold = copy.deepcopy(self.action["pending_protection_restart"])
        self.client.server_id = "another-fixture-server"
        self.restart(1)
        result = self.run_action(apply=False)
        self.assertFalse(result["evidence"]["runtime_verified"])
        self.assertEqual(result["pending_protection_restart"], hold)

    def test_identity_drift_after_post_write_check_does_not_clear_original_hold(self):
        self.client.trash = "false"
        self.client.autoscan = True
        original_id = self.client.server_id
        original_boot = self.client.started_at
        self.values["silo::disable_autoscan"] = True
        request = self.client.request
        identities = 0

        def drift(method, path, **kwargs):
            nonlocal identities
            if method == "GET" and path == "/api/v2/system/identity":
                identities += 1
            if (
                method == "GET"
                and path == "/api/v2/admin/settings/effective"
                and identities >= 2
            ):
                # Initial snapshot and the post-write identity GET both saw A.
                # Only the final readback belongs to B and its newer process.
                self.client.server_id = "another-fixture-server"
                self.restart(1)
            return request(method, path, **kwargs)

        self.client.request = drift
        result = self.run_action()
        self.assertFalse(result["evidence"]["runtime_verified"])
        self.assertNotEqual(result["verification"], "passed")
        self.assertEqual(
            result["pending_protection_restart"],
            {
                "phase": "awaiting_restart",
                "server_id": original_id,
                "started_at": original_boot,
            },
        )
        row = result["evidence"]["setting_changes"][1]
        self.assertEqual(row["state"], "unconfirmed")
        self.assertIsNone(row["current"])
        self.assertIn("identity changed", result["reason"])
        self.assertFalse(self.run_action(apply=False)["evidence"]["runtime_verified"])
        self.assertEqual(len(self.puts()), 1)

    def test_partial_write_retains_exact_outcomes_and_never_enables_policy(self):
        self.client.autoscan = True
        self.client.fail_path = "/api/v2/admin/autoscan/settings"
        self.client.fail_status = 500
        policy = copy.deepcopy(self.config["dumb"]["media_protection"])
        self.values.update(
            {"silo::disable_empty_trash": True, "silo::disable_autoscan": True}
        )
        result = self.run_action()
        self.assertEqual(result["verification"], "partial")
        self.assertEqual(
            [row["state"] for row in result["evidence"]["setting_changes"]],
            ["changed", "unconfirmed"],
        )
        self.assertIsNone(result["evidence"]["setting_changes"][1]["current"])
        self.assertEqual(
            result["pending_protection_restart"]["phase"], "write_unconfirmed"
        )
        self.assertEqual(self.config["dumb"]["media_protection"], policy)
        self.assertEqual(len(self.puts()), 2)

    def test_plan_and_routine_retry_never_replay_saved_agreement_values(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.coordinator(directory)
            self.addCleanup(manager.shutdown)
            self.values["silo::disable_empty_trash"] = True
            plan = manager.plan(self.payload)
            stored = manager.store.read("inputs", plan["plan_id"])["payload"][
                "arrangement"
            ]["values"]
            self.assertNotIn("silo::disable_empty_trash", stored)
            run = manager.start(plan["plan_id"], "fixture-no-plan-consent")
            manager.run_pending(run["run_id"])
            self.assertEqual(self.puts(), [])
            inputs = manager.store.read("inputs", plan["plan_id"])
            inputs["payload"]["arrangement"]["values"][
                "silo::disable_empty_trash"
            ] = True
            manager.store.write("inputs", plan["plan_id"], inputs)
            manager.operate(run["run_id"], "retry")
            manager.run_pending(run["run_id"])
            self.assertEqual(self.puts(), [])
            self.assertNotEqual(
                manager.get_run(run["run_id"])["values"].get(
                    "silo::disable_empty_trash"
                ),
                True,
            )

    def test_controller_interruption_after_native_put_preserves_unconfirmed_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.coordinator(directory)
            plan = manager.plan(self.payload)
            run = manager.start(plan["plan_id"], "fixture-interrupted-consent")
            manager.run_pending(run["run_id"])
            self.client.after_put = lambda: (_ for _ in ()).throw(SystemExit())
            manager.operate(
                run["run_id"],
                "apply",
                action_id="silo::protection",
                values={"silo::disable_empty_trash": True},
            )
            with self.assertRaises(SystemExit):
                manager.run_pending(run["run_id"])
            held = next(
                row
                for row in manager.get_run(run["run_id"])["actions"]
                if row["id"] == "silo::protection"
            )
            self.assertEqual(
                held["pending_protection_restart"]["phase"], "write_unconfirmed"
            )
            manager.shutdown()
            recovered = self.coordinator(directory)
            self.addCleanup(recovered.shutdown)
            self.client.after_put = None
            self.restart(1)
            recovered.operate(run["run_id"], "recheck", action_id="silo::protection")
            recovered.run_pending(run["run_id"])
            held = next(
                row
                for row in recovered.get_run(run["run_id"])["actions"]
                if row["id"] == "silo::protection"
            )
            self.assertEqual(
                held["pending_protection_restart"]["phase"], "awaiting_restart"
            )
            self.assertEqual(
                held["pending_protection_restart"]["started_at"], self.client.started_at
            )
            self.assertFalse(held["evidence"]["runtime_verified"])
            self.assertEqual(len(self.puts()), 1)

    def coordinator(self, directory):
        def inspect(action, payload, operation):
            if action["action"] == "runtime":
                return {"execution": "already_present", "verification": "passed"}
            return inspect_media(
                action, self.config, payload, client_factory=self.client.factory
            )

        return SetupCoordinator(
            directory,
            configuration=lambda: self.config,
            defaults=lambda: DEFAULTS,
            discover_fields=schema_fields,
            start_services=lambda payload: None,
            inspect_action=inspect,
            apply_action=lambda action, payload, operation: apply_media(
                action, self.config, payload, client_factory=self.client.factory
            ),
            autostart=False,
        )

    def test_retained_run_upgrades_and_apply_consumes_consents_before_native_write(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.coordinator(directory)
            self.addCleanup(manager.shutdown)
            plan = manager.plan(self.payload)
            run = manager.start(plan["plan_id"], "fixture-protection-consent")
            manager.run_pending(run["run_id"])
            old = manager.store.read("run", run["run_id"])
            old["arrangement_schema"]["fields"] = [
                row
                for row in old["arrangement_schema"]["fields"]
                if not row.get("transient_consent")
            ]
            for action in old["actions"]:
                if action["id"] == "silo::protection":
                    for key in (
                        "explicit_consent",
                        "requires_runtime_verification",
                        "previewable",
                    ):
                        action.pop(key, None)
                    action["automation"] = "manual"
                    action.update(
                        verification="passed",
                        execution="already_present",
                        evidence={"library_access": "passed"},
                    )
            manager.store.write("run", run["run_id"], old)
            file = Path(directory) / f"run-{run['run_id']}.json"
            before = file.read_bytes()
            upgraded = manager.latest()
            self.assertEqual(file.read_bytes(), before)
            self.assertEqual(
                next(
                    row
                    for row in upgraded["actions"]
                    if row["id"] == "silo::protection"
                )["verification"],
                "stale",
            )
            self.assertTrue(
                next(
                    row
                    for row in upgraded["actions"]
                    if row["id"] == "silo::protection"
                )["explicit_consent"]
            )

            def before_return():
                saved = manager.store.read("inputs", plan["plan_id"])["payload"][
                    "arrangement"
                ]["values"]
                self.assertNotIn("silo::disable_empty_trash", saved)
                state = manager.store.read("run", run["run_id"])
                action = next(
                    row for row in state["actions"] if row["id"] == "silo::protection"
                )
                self.assertEqual(
                    action["pending_protection_restart"]["phase"], "write_unconfirmed"
                )

            self.client.after_put = before_return
            manager.operate(
                run["run_id"],
                "apply",
                action_id="silo::protection",
                values={"silo::disable_empty_trash": True},
            )
            manager.run_pending(run["run_id"])
            result = manager.get_run(run["run_id"])
            self.assertNotEqual(result["values"].get("silo::disable_empty_trash"), True)
            self.assertEqual(len(self.puts()), 1)
            self.client.trash = "true"
            manager.operate(run["run_id"], "apply", action_id="silo::protection")
            manager.run_pending(run["run_id"])
            self.assertEqual(len(self.puts()), 1)
            manager.shutdown()
            recovered = self.coordinator(directory)
            self.addCleanup(recovered.shutdown)
            recovered.operate(run["run_id"], "recheck", action_id="silo::protection")
            recovered.run_pending(run["run_id"])
            self.assertEqual(len(self.puts()), 1)
            action = next(
                row
                for row in recovered.get_run(run["run_id"])["actions"]
                if row["id"] == "silo::protection"
            )
            self.assertIsNotNone(action["pending_protection_restart"])

    def test_complete_proof_requires_both_rows_quiet_runtime_and_no_pending_restart(
        self,
    ):
        proof = {
            "evidence": {
                "runtime_verified": True,
                "restart_required": False,
                "setting_changes": [
                    {
                        "key": key,
                        "current": False,
                        "requested": False,
                        "state": "unchanged",
                    }
                    for key in ("scanner.empty_trash_after_scan", "autoscan.enabled")
                ],
            }
        }
        self.assertTrue(silo_protection_proof(proof))
        for mutate in (
            lambda row: row["evidence"].pop("runtime_verified"),
            lambda row: row["evidence"].update(restart_required=None),
            lambda row: row["evidence"]["setting_changes"].pop(),
            lambda row: row["evidence"]["setting_changes"].append(
                row["evidence"]["setting_changes"][0]
            ),
            lambda row: row["evidence"]["setting_changes"][0].update(current=True),
            lambda row: row["evidence"]["setting_changes"][0].update(
                state="unconfirmed"
            ),
            lambda row: row.update(
                pending_protection_restart={"phase": "write_unconfirmed"}
            ),
        ):
            changed = copy.deepcopy(proof)
            mutate(changed)
            self.assertFalse(silo_protection_proof(changed))

    def test_cancel_after_first_put_retains_hold_and_does_not_issue_second_put(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.coordinator(directory)
            self.addCleanup(manager.shutdown)
            self.client.autoscan = True
            plan = manager.plan(self.payload)
            run = manager.start(plan["plan_id"], "fixture-cancel-settings")
            manager.run_pending(run["run_id"])
            self.client.after_put = lambda: manager.operate(run["run_id"], "cancel")
            manager.operate(
                run["run_id"],
                "apply",
                action_id="silo::protection",
                values={
                    "silo::disable_empty_trash": True,
                    "silo::disable_autoscan": True,
                },
            )
            manager.run_pending(run["run_id"])
            result = manager.get_run(run["run_id"])
            action = next(
                row for row in result["actions"] if row["id"] == "silo::protection"
            )
            self.assertEqual(len(self.puts()), 1)
            self.assertTrue(self.client.autoscan)
            self.assertEqual(
                action["pending_protection_restart"]["phase"], "awaiting_restart"
            )
            self.assertEqual(
                action["evidence"]["setting_changes"][0]["state"], "changed"
            )
            self.assertIn("cancelled", action["reason"])

    def test_private_application_handoff_cannot_persist_a_consent_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.coordinator(directory)
            self.addCleanup(manager.shutdown)
            plan = manager.plan(self.payload)
            run = manager.start(plan["plan_id"], "fixture-private-consent")
            manager.run_pending(run["run_id"])
            manager._consume_private(
                run["run_id"],
                {
                    "execution": "applied",
                    "_private_values": {"silo::disable_empty_trash": True},
                },
                self.payload,
            )
            values = manager.store.read("inputs", plan["plan_id"])["payload"][
                "arrangement"
            ]["values"]
            self.assertNotIn("silo::disable_empty_trash", values)
