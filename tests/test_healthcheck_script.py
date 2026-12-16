import copy
import unittest
from unittest.mock import Mock, patch

import healthcheck
from utils.startup_readiness import readiness_roster


class HealthcheckStartupLifecycleTests(unittest.TestCase):
    NOW = 1000.0
    STARTUP_ID = "a" * 64
    CREATED_AT = 100.25

    def recovered_state(self):
        failures = {"Example": "The configured service failed to start."}
        return {
            "phase": "degraded",
            "startup_id": self.STARTUP_ID,
            "expected_services": ["Example"],
            "failures": failures,
            "current_readiness": {
                "protocol": 1,
                "startup_id": self.STARTUP_ID,
                "phase": "degraded",
                "checked_at": self.NOW,
                "expected_services": ["Example"],
                "history_sha256": healthcheck.startup_failure_fingerprint(failures),
                "state": "ready",
                "services": {
                    "Example": {
                        "state": "ready",
                        "pid": 1234,
                        "process_created_at": self.CREATED_AT,
                    }
                },
            },
        }

    def reconciled_state(self, expected=("Replacement",)):
        state = self.recovered_state()
        roster = readiness_roster(
            ["Example"],
            {name: ("example", None, {"enabled": True}) for name in expected},
        )
        state.update(roster)
        state["current_readiness"].update(
            {
                key: roster[key]
                for key in (
                    "expected_services",
                    "boot_expected_services",
                    "roster_verified",
                    "roster_sha256",
                )
            }
        )
        state["current_readiness"]["services"] = {
            name: {"state": "ready", "pid": 1234, "process_created_at": self.CREATED_AT}
            for name in expected
        }
        return state

    def test_current_replacement_proof_keeps_retired_boot_failures_as_history(self):
        state = self.reconciled_state()
        code, _ = self.run_healthcheck(state, running={"Replacement": 1234})
        self.assertEqual(code, 0)
        self.assertEqual(
            state["failures"], {"Example": "The configured service failed to start."}
        )

    def test_verified_empty_roster_is_healthy_without_forging_process_identity(self):
        code, _ = self.run_healthcheck(self.reconciled_state(()), running={})
        self.assertEqual(code, 0)

    def test_empty_or_retired_roster_requires_matching_complete_new_proof(self):
        for expected in ((), ("Replacement",)):
            for path, value in (
                (("roster_verified",), False),
                (("roster_sha256",), "b" * 64),
                (("boot_expected_services",), ["Other"]),
                (("current_readiness", "roster_verified"), False),
                (("current_readiness", "roster_sha256"), "b" * 64),
                (("current_readiness", "boot_expected_services"), ["Other"]),
            ):
                with self.subTest(expected=expected, path=path):
                    state = self.reconciled_state(expected)
                    target = state
                    for part in path[:-1]:
                        target = target[part]
                    target[path[-1]] = value
                    code, _ = self.run_healthcheck(
                        state, running={name: 1234 for name in expected}
                    )
                    self.assertEqual(code, 1)

    def test_unbound_failure_and_new_boot_cannot_use_old_reconciled_proof(self):
        state = self.reconciled_state()
        state["failures"]["DUMB"] = "Controller failure"
        state["current_readiness"]["history_sha256"] = (
            healthcheck.startup_failure_fingerprint(state["failures"])
        )
        self.assertEqual(
            self.run_healthcheck(state, running={"Replacement": 1234})[0], 1
        )
        state = self.reconciled_state()
        state["startup_id"] = "b" * 64
        self.assertEqual(
            self.run_healthcheck(state, running={"Replacement": 1234})[0], 1
        )

    def test_clean_boot_does_not_hide_a_new_current_enabled_service_failure(self):
        state = self.reconciled_state()
        state.update(phase="ready", failures={})
        state["current_readiness"].update(
            phase="ready",
            state="degraded",
            history_sha256=healthcheck.startup_failure_fingerprint({}),
        )
        self.assertEqual(
            self.run_healthcheck(state, running={"Replacement": 1234})[0], 1
        )

    def test_reconciled_ready_still_requires_the_live_pid_and_creation_binding(self):
        state = self.reconciled_state()
        state["current_readiness"]["services"]["Replacement"]["pid"] = None
        self.assertEqual(
            self.run_healthcheck(state, running={"Replacement": 1234})[0], 1
        )

    def test_two_sided_empty_list_change_cannot_reuse_an_old_roster_digest(self):
        state = self.reconciled_state()
        state["expected_services"] = []
        state["current_readiness"]["expected_services"] = []
        state["current_readiness"]["services"] = {}
        self.assertEqual(self.run_healthcheck(state, running={})[0], 1)

    def test_public_inactive_roster_cannot_reuse_a_previous_digest(self):
        for inactive in (
            {},
            {"Example": {"state": "stopped", "reason": "Changed selection."}},
        ):
            with self.subTest(inactive=inactive):
                state = self.reconciled_state(())
                state["inactive_services"] = inactive
                self.assertEqual(self.run_healthcheck(state, running={})[0], 1)

    def test_malformed_inactive_roster_is_rejected_even_with_matching_hashes(self):
        for inactive in (
            None,
            [],
            {" ": {"state": "removed", "reason": "Removed."}},
            {"Example": {"state": "unknown", "reason": "Removed."}},
            {"Example": {"state": [], "reason": "Removed."}},
            {"Example": {"state": "removed", "reason": ""}},
            {"Example": {"state": "removed", "reason": "x" * 601}},
            {"Example": {"state": "removed", "reason": "Removed.", "extra": True}},
            {
                f"Service {number}": {"state": "disabled", "reason": "Disabled."}
                for number in range(201)
            },
        ):
            with self.subTest(inactive=inactive):
                state = self.reconciled_state(())
                state["inactive_services"] = inactive
                digest = healthcheck.startup_failure_fingerprint(
                    {
                        key: state[key]
                        for key in (
                            "boot_expected_services",
                            "expected_services",
                            "inactive_services",
                            "roster_verified",
                        )
                    }
                )
                state["roster_sha256"] = digest
                state["current_readiness"]["roster_sha256"] = digest
                self.assertEqual(self.run_healthcheck(state, running={})[0], 1)

    def run_healthcheck(
        self, state, running=None, *, process=None, pid_exists=True, config=None
    ):
        if running is None:
            running = {"Example": 1234}
        if process is None:
            process = Mock()
            process.is_running.return_value = True
            process.status.return_value = "running"
            process.create_time.return_value = self.CREATED_AT
        with (
            patch.object(healthcheck, "load_startup_state", return_value=state),
            patch.object(healthcheck, "load_running_processes", return_value=running),
            patch.object(healthcheck, "_get_process_config", return_value=config),
            patch.object(
                healthcheck.psutil,
                "pid_exists",
                return_value=pid_exists,
                side_effect=pid_exists if callable(pid_exists) else None,
            ),
            patch.object(healthcheck.psutil, "Process", return_value=process),
            patch.object(healthcheck.time, "time", return_value=self.NOW),
            patch("builtins.print") as output,
            self.assertRaises(SystemExit) as exit_error,
        ):
            healthcheck.main()
        return exit_error.exception.code, " ".join(
            str(call.args[0]) for call in output.call_args_list
        )

    def test_nonterminal_startup_phase_is_not_reported_unhealthy(self):
        with (
            patch.object(
                healthcheck,
                "load_startup_state",
                return_value={"phase": "stabilizing"},
            ),
            patch.object(healthcheck, "load_running_processes") as running,
            self.assertRaises(SystemExit) as exit_error,
        ):
            healthcheck.main()

        self.assertEqual(exit_error.exception.code, 0)
        running.assert_not_called()

    def test_degraded_startup_is_reported_unhealthy(self):
        with (
            patch.object(
                healthcheck,
                "load_startup_state",
                return_value={
                    "phase": "degraded",
                    "failures": {"Example": "Port is not responding"},
                },
            ),
            patch.object(healthcheck, "load_running_processes", return_value={}),
            self.assertRaises(SystemExit) as exit_error,
        ):
            healthcheck.main()

        self.assertEqual(exit_error.exception.code, 1)

    def test_recovered_startup_is_healthy_without_erasing_failure_history(self):
        state = self.recovered_state()
        original = copy.deepcopy(state)

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 0)
        self.assertIn("All processes are healthy", output)
        self.assertEqual(state, original)
        self.assertEqual(state["phase"], "degraded")
        self.assertTrue(state["failures"])

    def test_missing_expected_service_is_unhealthy(self):
        code, output = self.run_healthcheck(self.recovered_state(), running={})

        self.assertEqual(code, 1)
        self.assertIn("Expected startup service is not running: Example", output)

    def test_dead_expected_process_is_unhealthy_despite_ready_snapshot(self):
        code, output = self.run_healthcheck(self.recovered_state(), pid_exists=False)

        self.assertEqual(code, 1)
        self.assertIn("is not running", output)

    def test_zombie_expected_process_is_unhealthy_despite_ready_snapshot(self):
        process = Mock()
        process.is_running.return_value = True
        process.status.return_value = healthcheck.psutil.STATUS_ZOMBIE
        process.create_time.return_value = self.CREATED_AT

        code, output = self.run_healthcheck(self.recovered_state(), process=process)

        self.assertEqual(code, 1)
        self.assertIn("is not healthy", output)

    def test_closed_port_is_unhealthy_despite_ready_snapshot(self):
        with patch.object(healthcheck, "_is_port_open", return_value=False) as port:
            code, output = self.run_healthcheck(
                self.recovered_state(), config={"port": 8080}
            )

        self.assertEqual(code, 1)
        self.assertIn("not responding", output)
        port.assert_called_once_with("127.0.0.1", 8080)

    def test_live_checks_still_include_processes_outside_startup_expectations(self):
        code, output = self.run_healthcheck(
            self.recovered_state(),
            running={"Example": 1234, "Later Service": 4321},
            pid_exists=lambda pid: pid == 1234,
        )

        self.assertEqual(code, 1)
        self.assertIn("Later Service (PID: 4321) is not running", output)

    def test_legacy_ready_phase_keeps_existing_health_checks(self):
        code, output = self.run_healthcheck({"phase": "ready"})

        self.assertEqual(code, 0)
        self.assertIn("All processes are healthy", output)

    def test_nonready_native_result_cannot_be_cleared_by_live_pid_checks(self):
        for current_state in ("starting", "failed", "pending", "unknown"):
            with self.subTest(current_state=current_state):
                state = self.recovered_state()
                state["current_readiness"]["state"] = "degraded"
                state["current_readiness"]["services"]["Example"][
                    "state"
                ] = current_state

                code, output = self.run_healthcheck(state)

                self.assertEqual(code, 1)
                self.assertIn("not verified all expected services", output)

    def test_ready_summary_requires_each_service_to_be_ready(self):
        state = self.recovered_state()
        state["current_readiness"]["services"]["Example"]["state"] = "starting"

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 1)
        self.assertIn("Current startup service is not ready: Example", output)

    def test_controller_failure_cannot_be_recovered_by_green_services(self):
        state = self.recovered_state()
        state["failures"]["DUMB"] = "Startup orchestration failed."
        state["current_readiness"]["history_sha256"] = (
            healthcheck.startup_failure_fingerprint(state["failures"])
        )

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 1)
        self.assertIn("Unresolved startup failure: DUMB", output)

    def test_new_failure_invalidates_an_otherwise_ready_snapshot(self):
        state = self.recovered_state()
        state["failures"]["Example"] = "A later startup attempt failed."

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 1)
        self.assertIn("does not match this startup state", output)

    def test_previous_boot_or_phase_snapshot_is_unhealthy(self):
        for key, value in (("startup_id", "b" * 64), ("phase", "ready")):
            with self.subTest(key=key):
                state = self.recovered_state()
                state["current_readiness"][key] = value

                code, output = self.run_healthcheck(state)

                self.assertEqual(code, 1)
                self.assertIn("does not match this startup state", output)

    def test_stale_or_future_snapshot_is_unhealthy(self):
        for checked_at in (
            self.NOW - healthcheck.CURRENT_READINESS_MAX_AGE_SECONDS - 0.01,
            self.NOW + 1.01,
        ):
            with self.subTest(checked_at=checked_at):
                state = self.recovered_state()
                state["current_readiness"]["checked_at"] = checked_at

                code, output = self.run_healthcheck(state)

                self.assertEqual(code, 1)
                self.assertIn("stale or has an invalid check time", output)

    def test_snapshot_at_freshness_boundary_and_minor_clock_skew_is_accepted(self):
        for checked_at in (
            self.NOW - healthcheck.CURRENT_READINESS_MAX_AGE_SECONDS,
            self.NOW + 1,
        ):
            with self.subTest(checked_at=checked_at):
                state = self.recovered_state()
                state["current_readiness"]["checked_at"] = checked_at

                code, _ = self.run_healthcheck(state)

                self.assertEqual(code, 0)

    def test_missing_or_malformed_snapshot_is_unhealthy(self):
        for snapshot in (None, [], "ready", {}):
            with self.subTest(snapshot=snapshot):
                state = self.recovered_state()
                state["current_readiness"] = snapshot

                code, _ = self.run_healthcheck(state)

                self.assertEqual(code, 1)

    def test_malformed_snapshot_metadata_is_unhealthy(self):
        mutations = (
            ("protocol", True),
            ("protocol", 2),
            ("checked_at", True),
            ("checked_at", "1000"),
            ("checked_at", float("nan")),
            ("checked_at", float("inf")),
            ("checked_at", 10**400),
            ("expected_services", []),
            ("history_sha256", "b" * 64),
            ("services", []),
            ("services", {}),
            ("services", {"Example": {}, "Extra": {}}),
            ("state", "unknown"),
        )
        for key, value in mutations:
            with self.subTest(key=key, value=value):
                state = self.recovered_state()
                state["current_readiness"][key] = value

                code, _ = self.run_healthcheck(state)

                self.assertEqual(code, 1)

    def test_malformed_startup_binding_is_unhealthy(self):
        for key, value in (
            ("startup_id", None),
            ("startup_id", "not-an-identity"),
            ("expected_services", []),
            ("expected_services", ["Example", "Example"]),
            ("expected_services", [None]),
            ("failures", []),
            ("failures", {"Example": None}),
        ):
            with self.subTest(key=key, value=value):
                state = self.recovered_state()
                state[key] = value

                code, _ = self.run_healthcheck(state)

                self.assertEqual(code, 1)

    def test_malformed_or_changed_snapshot_process_identity_is_unhealthy(self):
        for key, value in (
            ("pid", True),
            ("pid", 4321),
            ("pid", 0),
            ("pid", "1234"),
            ("process_created_at", None),
            ("process_created_at", True),
            ("process_created_at", float("nan")),
            ("process_created_at", 0),
            ("process_created_at", self.CREATED_AT - 1),
        ):
            with self.subTest(key=key, value=value):
                state = self.recovered_state()
                state["current_readiness"]["services"]["Example"][key] = value

                code, _ = self.run_healthcheck(state)

                self.assertEqual(code, 1)

    def test_reused_pid_is_not_accepted_as_recovered(self):
        process = Mock()
        process.is_running.return_value = True
        process.status.return_value = "running"
        process.create_time.return_value = self.CREATED_AT + 1

        code, output = self.run_healthcheck(self.recovered_state(), process=process)

        self.assertEqual(code, 1)
        self.assertIn("process identity changed: Example", output)

    def test_uninspectable_process_identity_is_unhealthy(self):
        for error in (
            healthcheck.psutil.NoSuchProcess(1234),
            healthcheck.psutil.AccessDenied(1234),
        ):
            with self.subTest(error=type(error).__name__):
                process = Mock()
                process.is_running.return_value = True
                process.status.return_value = "running"
                process.create_time.side_effect = error

                code, output = self.run_healthcheck(
                    self.recovered_state(), process=process
                )

                self.assertEqual(code, 1)
                self.assertIn("process identity could not be inspected", output)

    def test_shutdown_cannot_be_cleared_by_a_ready_snapshot(self):
        state = self.recovered_state()
        state["phase"] = "shutting_down"

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 1)
        self.assertIn("DUMB is shutting down", output)

    def test_recovery_hold_keeps_its_control_plane_health_semantics(self):
        state = self.recovered_state()
        state["phase"] = "recovery_required"
        state["failures"] = {"Installation recovery": "Restart required."}

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 0)
        self.assertIn("normal services await recovery and restart", output)
        self.assertEqual(state["phase"], "recovery_required")
        self.assertTrue(state["failures"])

    def test_recovery_control_plane_failure_remains_unhealthy(self):
        state = self.recovered_state()
        state["phase"] = "recovery_required"
        state["failures"] = {
            "Installation recovery": "Restart required.",
            "Example": "Recovery frontend could not start.",
        }

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 1)
        self.assertIn("Recovery frontend could not start", output)

    def test_prepared_maintenance_is_not_promoted_to_normal_startup(self):
        state = self.recovered_state()
        state["phase"] = "recovery_required"
        state["maintenance_kind"] = "infinidysk_prepared"
        state["failures"] = {}

        code, output = self.run_healthcheck(state)

        self.assertEqual(code, 0)
        self.assertIn("normal services await recovery and restart", output)
        self.assertEqual(state["phase"], "recovery_required")
        self.assertEqual(state["maintenance_kind"], "infinidysk_prepared")


if __name__ == "__main__":
    unittest.main()
