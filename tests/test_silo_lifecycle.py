"""Long native migrations cannot trigger premature restart/runtime-only rollback."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from utils import silo_lifecycle as lifecycle
from utils.auto_update import Update
from utils.processes import ProcessHandler
from utils.service_health import ServiceHealthMonitor


class SiloLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-silo-lifecycle-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "enabled": True,
            "process_name": "Silo Server",
            "config_dir": str(self.root / "state"),
            "runtime_dir": str(self.root / "runtime"),
            "startup_timeout_seconds": 0,
            "env": {"SECRET_KEY": "private-key-fixture", "SILO_BACKUP_ENABLED": "true"},
        }
        receipt_patch = patch.object(lifecycle, "RECEIPT_ROOT", self.root / "receipts")
        receipt_patch.start()
        self.addCleanup(receipt_patch.stop)
        self.settings = {
            "install_cache": {
                "activation_health_timeout_seconds": 120,
                "activation_stabilization_seconds": 0,
            },
            "auto_restart": {
                "enabled": True,
                "grace_period_seconds": 30,
                "services": [{"process_name": "Silo Server", "enabled": True}],
            },
        }
        self.manager = SimpleNamespace(
            find_key_for_process=lambda name: ("silo", None),
            get_instance=lambda *_: self.config,
            get=lambda key, default=None: self.settings if key == "dumb" else default,
        )

    def handler(self):
        handler = object.__new__(ProcessHandler)
        with patch.object(handler, "_write_startup_state"):
            handler.init_attributes(Mock())
        handler._get_process_context = Mock(return_value=("silo", self.config))
        return handler

    def updater(self):
        updater = object.__new__(Update)
        updater.logger = Mock()
        updater.process_handler = self.handler()
        updater._rollback_snapshots = {}
        updater._active_install_operation = None
        updater._mark_update_service_ready = Mock()
        updater._mark_update_downtime_started = Mock()
        return updater

    def test_default_budget_covers_lock_wait_goose_indexes_and_observation_margin(self):
        self.assertEqual(lifecycle.silo_startup_budget(self.config), 6615)
        self.config["env"].update(SILO_MIGRATION_WAIT="15m", SILO_MIGRATE_TIMEOUT="30m")
        self.assertEqual(lifecycle.silo_startup_budget(self.config), 5115)
        self.config["env"]["SILO_MIGRATE_TIMEOUT"] = "0"
        self.assertEqual(lifecycle.silo_startup_budget(self.config), 7200)
        self.config["startup_timeout_seconds"] = 75
        self.assertEqual(lifecycle.silo_startup_budget(self.config), 75)

    def test_duration_parser_matches_native_fallback_and_bounds_unbounded_settings(
        self,
    ):
        self.assertEqual(lifecycle._duration("1h30m0.5s", 1), 5400.5)
        self.assertEqual(lifecycle._duration("-2m", 1), -120)
        for value in ("++5m", "1d", "invalid", "9" * 500 + "h"):
            with self.subTest(value=value[:20]):
                self.assertEqual(lifecycle._duration(value, 1200), 1200)
        self.config["env"]["SILO_MIGRATE_TIMEOUT"] = "2562047h"
        self.assertLessEqual(lifecycle.silo_startup_budget(self.config), 604800)

    def test_private_receipt_retains_source_identity_and_hash_without_secret_values(
        self,
    ):
        lifecycle.record_silo_phase(
            self.config, "prepared", previous_commit="a" * 40, selected_commit="b" * 40
        )
        lifecycle.begin_silo_start(self.config)
        lifecycle.record_silo_phase(
            self.config, "recovery_required", reason="password=private-password-fixture"
        )
        path = lifecycle.receipt_path(self.config)
        record = json.loads(path.read_text())
        self.assertEqual(record["previous_commit_sha"], "a" * 40)
        self.assertEqual(record["selected_commit_sha"], "b" * 40)
        self.assertEqual(len(record["config_fingerprint"]), 64)
        self.assertFalse(record["automatic_database_rollback"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private-key-fixture", path.read_text())
        self.assertNotIn("private-password-fixture", path.read_text())
        with self.assertRaises(lifecycle.SiloRecoveryRequired):
            lifecycle.assert_silo_launch_allowed(self.config)

    def test_interrupted_start_is_blocked_until_recovery_but_native_readiness_finishes_receipt(
        self,
    ):
        lifecycle.begin_silo_start(self.config)
        with self.assertRaises(lifecycle.SiloRecoveryRequired):
            lifecycle.begin_silo_start(self.config)
        lifecycle.mark_silo_healthy(self.config)
        lifecycle.assert_silo_launch_allowed(self.config)
        self.assertEqual(lifecycle.read_silo_receipt(self.config)["status"], "healthy")
        lifecycle.record_silo_phase(self.config, "recovery_required", reason="failed")
        lifecycle.mark_silo_healthy(self.config)
        self.assertEqual(
            lifecycle.read_silo_receipt(self.config)["status"], "recovery_required"
        )

    def test_foreign_linked_recovery_directory_is_rejected(self):
        target = self.root / "foreign"
        target.mkdir()
        lifecycle.RECEIPT_ROOT.symlink_to(target, target_is_directory=True)
        with self.assertRaises(lifecycle.SiloRecoveryRequired):
            lifecycle.record_silo_phase(self.config, "prepared")
        self.assertEqual(list(target.iterdir()), [])

    def test_source_health_wait_can_become_ready_after_global_two_minute_limit(self):
        updater = self.updater()
        updater.process_handler.get_service_readiness = Mock(
            side_effect=[
                {"state": "starting", "reason": "migrating"},
                {"state": "starting", "reason": "indexing"},
                {"state": "ready"},
            ]
        )
        now = [0.0]
        with (
            patch("utils.auto_update.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.time.monotonic", side_effect=lambda: now[0]),
            patch(
                "utils.auto_update.time.sleep",
                side_effect=lambda _: now.__setitem__(0, now[0] + 650),
            ),
        ):
            healthy, error = updater._wait_for_update_health("Silo Server")
        self.assertTrue(healthy, error)
        self.assertGreater(now[0], 120)
        self.assertEqual(updater.process_handler.get_service_readiness.call_count, 3)

    def test_activation_timeout_preserves_child_and_records_manual_recovery(self):
        updater = self.updater()
        process = Mock()
        process.poll.return_value = None
        updater._wait_for_update_health = Mock(
            return_value=(False, "migration observation timed out")
        )
        updater.process_handler.stop_process = Mock()
        snapshot = Mock()
        updater._rollback_snapshots["Silo Server"] = snapshot
        with patch("utils.auto_update.CONFIG_MANAGER", self.manager):
            result, reason = updater._finalize_runtime_snapshot("Silo Server", process)
        self.assertFalse(result)
        self.assertIn("runtime-only rollback is unsafe", reason)
        updater.process_handler.stop_process.assert_not_called()
        snapshot.rollback.assert_not_called()
        snapshot.commit.assert_not_called()
        self.assertIsNone(process.poll())
        self.assertEqual(
            lifecycle.read_silo_receipt(self.config)["status"], "recovery_required"
        )
        self.assertTrue(
            updater.process_handler._get_restart_state("Silo Server")["disabled"]
        )

    def test_runtime_only_snapshot_capture_and_recovery_are_refused_for_silo(self):
        updater = self.updater()
        with (
            patch("utils.auto_update.CONFIG_MANAGER", self.manager),
            patch("utils.auto_update.RuntimeRollbackSnapshot") as constructor,
        ):
            updater._capture_rollback_snapshot("Silo Server")
            self.assertIsNone(updater._snapshot_target("silo", self.config))
            snapshot = Mock()
            updater._rollback_snapshots["Silo Server"] = snapshot
            self.assertFalse(updater._recover_pending_snapshot("Silo Server"))
        constructor.assert_not_called()
        snapshot.rollback.assert_not_called()
        snapshot.commit.assert_not_called()
        self.assertIs(updater._rollback_snapshots["Silo Server"], snapshot)

    def test_service_specific_grace_is_derived_and_explicit_override_is_preserved(self):
        handler = self.handler()
        with patch("utils.processes.CONFIG_MANAGER", self.manager):
            policy = handler._get_service_restart_policy("Silo Server")
            self.assertEqual(policy["grace_period_seconds"], 6615)
            self.settings["auto_restart"]["services"][0]["grace_period_seconds"] = 45
            self.assertEqual(
                handler._get_service_restart_policy("Silo Server")[
                    "grace_period_seconds"
                ],
                45,
            )
        self.assertEqual(self.settings["auto_restart"]["grace_period_seconds"], 30)

    def test_native_ready_probe_ends_startup_grace_early(self):
        handler = self.handler()
        process = Mock()
        process.poll.return_value = None
        handler.processes[123] = {
            "name": "Silo Server",
            "start_time": 1,
            "process_obj": process,
        }
        handler.get_process_health = Mock(
            return_value={
                "status": "healthy",
                "reason": None,
                "details": {"probe": "Silo native readiness"},
            }
        )
        lifecycle.begin_silo_start(self.config)
        with patch("utils.processes.time.time", return_value=10):
            self.assertTrue(handler._is_ready_for_healthcheck("Silo Server", 6615))
        self.assertEqual(lifecycle.read_silo_receipt(self.config)["status"], "healthy")
        self.assertEqual(handler._get_restart_state("Silo Server")["ready_at"], 10)

    def test_initial_failure_never_auto_restarts_a_possibly_migrating_child(self):
        handler = self.handler()
        handler.is_startup_complete = Mock(return_value=True)
        handler._get_service_restart_policy = Mock(return_value={"enabled": True})
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler.stop_process = Mock()
        lifecycle.begin_silo_start(self.config)
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.threading.Thread") as thread,
        ):
            handler._maybe_schedule_restart("Silo Server", "native listener not ready")
        thread.assert_not_called()
        handler.stop_process.assert_not_called()
        self.assertTrue(handler._get_restart_state("Silo Server")["disabled"])
        self.assertEqual(
            lifecycle.read_silo_receipt(self.config)["status"], "recovery_required"
        )

    def test_existing_jellyfin_and_arr_still_require_ports_and_native_application_health(
        self,
    ):
        for key, port in (("jellyfin", 8096), ("sonarr", 8989)):
            with self.subTest(service=key):
                handler = self.handler()
                handler._get_process_context = Mock(
                    return_value=(key, {"enabled": True, "port": port})
                )
                handler._is_port_open = Mock(return_value=False)
                handler.service_health_monitor = SimpleNamespace(
                    check=Mock(
                        return_value={
                            "status": "unhealthy",
                            "healthy": False,
                            "reason": "native endpoint failed",
                        }
                    )
                )
                inspected = Mock()
                inspected.is_running.return_value = True
                inspected.status.return_value = "running"
                with (
                    patch("utils.processes.psutil.pid_exists", return_value=True),
                    patch("utils.processes.psutil.Process", return_value=inspected),
                ):
                    closed = handler.get_process_health("Existing media service", 1234)
                    self.assertEqual(closed["status"], "unhealthy")
                    self.assertIn(str(port), closed["reason"])
                    handler.service_health_monitor.check.assert_not_called()
                    handler._is_port_open.return_value = True
                    native = handler.get_process_health("Existing media service", 1234)
                self.assertEqual(native["status"], "unhealthy")
                self.assertEqual(native["reason"], "native endpoint failed")
                self.assertEqual(
                    handler.service_health_monitor.check.call_args.args[0], key
                )

    def test_optional_compatibility_listeners_are_not_required_for_native_health(self):
        import healthcheck

        for env in (
            {},
            {"SILO_JELLYFIN_ENABLED": "false", "SILO_AUDIOBOOKSHELF_ENABLED": "false"},
        ):
            with self.subTest(explicit_environment=bool(env)):
                config = {
                    **self.config,
                    "port": 8070,
                    "jellyfin_port": 8071,
                    "audiobookshelf_port": 8072,
                    "env": {
                        **env,
                        "PORT": "8070",
                        "JF_PORT": "8071",
                        "ABS_PORT": "8072",
                    },
                }
                handler = self.handler()
                handler._get_process_context = Mock(return_value=("silo", config))
                handler._is_port_open = Mock(
                    side_effect=lambda host, port: port == 8070
                )
                handler.service_health_monitor = SimpleNamespace(
                    check=Mock(
                        return_value={
                            "status": "healthy",
                            "healthy": True,
                            "reason": None,
                            "details": {"probe": "Silo native readiness"},
                        }
                    )
                )
                inspected = Mock()
                inspected.is_running.return_value = True
                inspected.status.return_value = "running"
                with (
                    patch("utils.processes.psutil.pid_exists", return_value=True),
                    patch("utils.processes.psutil.Process", return_value=inspected),
                ):
                    result = handler.get_process_health("Silo Server", 1234)
                self.assertEqual(result["status"], "healthy")
                handler._is_port_open.assert_called_once_with("127.0.0.1", 8070)
                self.assertEqual(healthcheck._collect_config_ports(config), [8070])

    def test_silo_application_probe_exception_cannot_fall_back_to_healthy_pid(self):
        handler = self.handler()
        handler._is_port_open = Mock(return_value=True)
        handler.service_health_monitor = SimpleNamespace(
            check=Mock(side_effect=ValueError("fixture malformed native health"))
        )
        inspected = Mock()
        inspected.is_running.return_value = True
        inspected.status.return_value = "running"
        with (
            patch("utils.processes.psutil.pid_exists", return_value=True),
            patch("utils.processes.psutil.Process", return_value=inspected),
        ):
            result = handler.get_process_health("Silo Server", 1234)
        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])

    def test_malformed_native_health_cannot_pass_readiness_on_process_or_http_alone(
        self,
    ):
        for body in (b"OK", b"{}", b'{"status":"unknown"}', b'{"status":"starting"}'):
            response = Mock(
                status_code=200, headers={"content-type": "application/json"}
            )
            response.raw.read.side_effect = [
                body[offset : offset + 1] for offset in range(len(body))
            ] + [b""]
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            with patch(
                "utils.service_health._request_health_http", return_value=response
            ):
                result = ServiceHealthMonitor(cache_ttl_seconds=0).check(
                    "silo", "Silo Server", {"port": 8070}
                )
            self.assertEqual(result["status"], "unhealthy")


if __name__ == "__main__":
    unittest.main()
