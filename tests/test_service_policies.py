"""Policy deltas never become configuration, secret or lifecycle authority."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils.auto_update import Update
from utils.config_loader import ConfigManager
from utils.processes import ProcessHandler
from utils import service_policies as policies


class ServicePolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manager = object.__new__(ConfigManager)
        self.manager.file_path = str(self.root / "controller.json")
        self.manager._legacy_infinidysk_identity = False
        self.manager.config = json.loads(Path("utils/dumb_config.json").read_text())
        self.manager.schema = json.loads(
            Path("utils/dumb_config_schema.json").read_text()
        )
        self.write_disk(self.manager.config)
        self.manager.save_config = Mock(
            side_effect=AssertionError("Whole live config must never be saved")
        )
        self.updater = object.__new__(Update)
        self.updater.reschedule_auto_update = Mock(return_value=(True, "Rescheduled"))
        self.subject = policies.ServicePolicies(self.manager, self.updater)
        self.enterContext(
            patch.object(
                policies, "infinidysk_namespace_migration_active", return_value=False
            )
        )
        self.enterContext(
            patch.object(
                policies, "infinidysk_postgres_migration_active", return_value=False
            )
        )

    def write_disk(self, value):
        Path(self.manager.file_path).write_text(json.dumps(value))
        Path(self.manager.file_path).chmod(0o600)

    def disk(self):
        return json.loads(Path(self.manager.file_path).read_text())

    def row(self, name="Sonarr"):
        return next(
            row for row in self.subject.get()["services"] if row["process_name"] == name
        )

    def request(self, changes, name="Sonarr", revision=None):
        return {
            "process_name": name,
            "expected_revision": revision or self.row(name)["revision"],
            "changes": changes,
            "persist": True,
        }

    def test_snapshot_contains_only_policy_data_and_real_instance_identity(self):
        secret = "example-private-never-returned"
        self.manager.config["sonarr"]["instances"]["Default"]["env"][
            "PRIVATE_TOKEN"
        ] = secret
        self.manager.config["dumb"]["auto_restart"]["services"] = [
            {"process_name": "Sonarr", "enabled": True, "private_extension": secret}
        ]
        snapshot = self.subject.get()
        self.assertEqual(1, snapshot["protocol"])
        self.assertRegex(snapshot["context_id"], r"^[a-f0-9]{64}$")
        self.assertNotIn(secret, json.dumps(snapshot))
        row = next(
            row for row in snapshot["services"] if row["process_name"] == "Sonarr"
        )
        self.assertEqual(
            ("sonarr", "Default"), (row["config_key"], row["instance_name"])
        )
        self.assertFalse(row["policies"]["auto_restart"]["effective"]["enabled"])
        self.assertFalse(self.row("DUMB API")["support"]["auto_restart"])
        self.assertFalse(self.row("PostgreSQL")["support"]["auto_update"])
        self.updater.reschedule_auto_update.assert_not_called()

    def test_row_delta_preserves_other_instances_and_unrelated_temporary_live_values(
        self,
    ):
        saved = self.disk()
        other = copy.deepcopy(saved["sonarr"]["instances"]["Default"])
        other["process_name"] = "Sonarr Other"
        saved["sonarr"]["instances"]["Other"] = other
        self.write_disk(saved)
        self.manager.config = copy.deepcopy(saved)
        node = self.manager.config["sonarr"]["instances"]["Default"]
        node["port"] = 19999
        node["env"]["TEMP_CREDENTIAL"] = "synthetic-unsaved-secret"
        node["pinned_version"] = "4.0.0"
        self.manager.config["plex"]["port"] = 18888
        result = self.subject.patch(
            self.request({"auto_update": {"enabled": True, "mode": "check_only"}})
        )
        expected = copy.deepcopy(saved)
        expected["sonarr"]["instances"]["Default"].update(
            auto_update=True, auto_update_mode="check_only"
        )
        self.assertEqual(expected, self.disk())
        self.assertEqual(19999, node["port"])
        self.assertEqual("synthetic-unsaved-secret", node["env"]["TEMP_CREDENTIAL"])
        self.assertEqual("4.0.0", node["pinned_version"])
        self.assertEqual(18888, self.manager.config["plex"]["port"])
        self.assertTrue(result["effects"]["persisted"])
        self.manager.save_config.assert_not_called()
        self.updater.reschedule_auto_update.assert_called_once_with("Sonarr")

    def test_same_target_concurrent_edit_conflicts_but_other_target_is_preserved(self):
        first = self.row()["revision"]
        other = self.row("Radarr")["revision"]
        self.subject.patch(self.request({"auto_update": {"enabled": True}}))
        with self.assertRaises(policies.ServicePolicyError) as failure:
            self.subject.patch(
                self.request({"auto_update": {"interval_hours": 12}}, revision=first)
            )
        self.assertEqual(409, failure.exception.status_code)
        self.subject.patch(
            self.request(
                {"auto_update": {"interval_hours": 36}}, name="Radarr", revision=other
            )
        )
        self.assertTrue(self.disk()["sonarr"]["instances"]["Default"]["auto_update"])
        self.assertEqual(
            36, self.disk()["radarr"]["instances"]["Default"]["auto_update_interval"]
        )

    def test_external_disk_policy_edit_conflicts_without_overwriting_it(self):
        revision = self.row()["revision"]
        saved = self.disk()
        saved["sonarr"]["instances"]["Default"]["auto_update_interval"] = 17
        self.write_disk(saved)
        with self.assertRaises(policies.ServicePolicyError) as failure:
            self.subject.patch(
                self.request({"auto_update": {"enabled": True}}, revision=revision)
            )
        self.assertEqual(409, failure.exception.status_code)
        self.assertEqual(saved, self.disk())

    def test_restart_delta_preserves_order_unknown_entries_and_inherits_one_field(self):
        entries = [
            {
                "process_name": "Retired service",
                "enabled": True,
                "custom": "opaque-retained",
            },
            {
                "process_name": "Sonarr",
                "enabled": True,
                "max_restarts": 8,
                "window_seconds": 600,
                "custom": "retain",
            },
            {"process_name": "Radarr", "enabled": False},
        ]
        self.manager.config["dumb"]["auto_restart"]["services"] = copy.deepcopy(entries)
        saved = self.disk()
        saved["dumb"]["auto_restart"]["services"] = copy.deepcopy(entries)
        self.write_disk(saved)
        self.subject.patch(
            self.request(
                {
                    "auto_restart": {
                        "enabled": False,
                        "overrides": {"max_restarts": None, "grace_period_seconds": 90},
                    }
                }
            )
        )
        actual = self.disk()["dumb"]["auto_restart"]["services"]
        self.assertEqual(entries[0], actual[0])
        self.assertEqual(entries[2], actual[2])
        self.assertEqual(
            {
                "process_name": "Sonarr",
                "enabled": False,
                "window_seconds": 600,
                "custom": "retain",
                "grace_period_seconds": 90,
            },
            actual[1],
        )
        self.updater.reschedule_auto_update.assert_not_called()

    def test_defaults_delta_does_not_persist_temporary_membership_or_other_defaults(
        self,
    ):
        original = self.disk()
        self.manager.config["dumb"]["auto_restart"]["services"] = [
            {"process_name": "Sonarr", "enabled": True}
        ]
        self.manager.config["dumb"]["auto_restart"]["window_seconds"] = 1999
        defaults = self.subject.get()["defaults"]
        self.subject.patch(
            {
                "persist": True,
                "expected_defaults_revision": defaults["revision"],
                "defaults": {"enabled": True},
            }
        )
        expected = copy.deepcopy(original)
        expected["dumb"]["auto_restart"]["enabled"] = True
        self.assertEqual(expected, self.disk())
        self.assertEqual(
            1999, self.manager.config["dumb"]["auto_restart"]["window_seconds"]
        )
        self.assertTrue(self.row()["policies"]["auto_restart"]["effective"]["enabled"])

    def test_generation_change_invalidates_an_identical_old_intent(self):
        revision = self.row()["revision"]
        with patch.object(policies, "_GENERATION", "replacement-controller"):
            with self.assertRaises(policies.ServicePolicyError) as failure:
                self.subject.patch(
                    self.request({"auto_update": {"enabled": True}}, revision=revision)
                )
        self.assertEqual(409, failure.exception.status_code)

    def test_invalid_or_unsupported_fields_never_write_or_call_updater(self):
        before = Path(self.manager.file_path).read_bytes()
        cases = [
            {"auto_update": {"mode": []}},
            {"auto_update": {"interval_hours": -1}},
            {"auto_update": {"interval_hours": float("nan")}},
            {"auto_update": {"start_time": "24:99"}},
            {"auto_update": {"enabled": "yes"}},
            {"auto_update": {"pinned_version": "latest"}},
            {"auto_restart": {"overrides": {"command": "not-a-policy"}}},
            {"logging": {"log_level": "DEBUG"}},
            {"enabled": True},
        ]
        for change in cases:
            with (
                self.subTest(change=change),
                self.assertRaises(policies.ServicePolicyError),
            ):
                self.subject.patch(self.request(change))
        self.assertEqual(before, Path(self.manager.file_path).read_bytes())
        self.updater.reschedule_auto_update.assert_not_called()

    def test_failed_or_uncertain_write_leaves_memory_untouched(self):
        before = copy.deepcopy(self.manager.config)
        revision = self.row()["revision"]
        actual_write = self.manager._atomic_write

        def uncertain(value):
            actual_write(value)
            raise OSError("synthetic failure after replace")

        with patch.object(self.manager, "_atomic_write", side_effect=uncertain):
            with self.assertRaises(policies.ServicePolicyError) as failure:
                self.subject.patch(self.request({"auto_update": {"enabled": True}}))
        self.assertEqual(503, failure.exception.status_code)
        self.assertIn("could not be confirmed", str(failure.exception))
        self.assertEqual(before, self.manager.config)
        self.assertNotEqual(revision, self.row()["revision"])
        self.updater.reschedule_auto_update.assert_not_called()

    def test_migration_hold_blocks_writes(self):
        before = self.disk()
        with patch.object(
            policies, "infinidysk_namespace_migration_active", return_value=True
        ):
            with self.assertRaises(policies.ServicePolicyError) as failure:
                self.subject.patch(self.request({"auto_update": {"enabled": True}}))
        self.assertEqual(409, failure.exception.status_code)
        self.assertEqual(before, self.disk())

    def test_disabled_service_retains_future_policy_and_pins_without_enabling_it(self):
        original = self.manager.config["sonarr"]["instances"]["Default"]
        self.assertFalse(original["enabled"])
        self.subject.patch(
            self.request({"auto_update": {"enabled": True, "mode": "check_only"}})
        )
        self.assertFalse(original["enabled"])
        self.assertEqual("future_start", self.row()["constraints"]["update_effect"])

    def test_atomic_failure_before_replace_does_not_change_disk_or_memory(self):
        before = copy.deepcopy(self.manager.config)
        saved = Path(self.manager.file_path).read_bytes()
        with patch.object(
            self.manager,
            "_atomic_write",
            side_effect=OSError("synthetic storage refusal"),
        ):
            with self.assertRaises(policies.ServicePolicyError) as failure:
                self.subject.patch(self.request({"auto_update": {"enabled": True}}))
        self.assertEqual(503, failure.exception.status_code)
        self.assertEqual(before, self.manager.config)
        self.assertEqual(saved, Path(self.manager.file_path).read_bytes())

    def test_unknown_restart_extension_is_not_revision_or_public_state(self):
        self.manager.config["dumb"]["auto_restart"]["services"] = [
            {"process_name": "Sonarr", "enabled": True, "private_extension": "first"}
        ]
        revision = self.row()["revision"]
        self.manager.config["dumb"]["auto_restart"]["services"][0][
            "private_extension"
        ] = "other-private-value"
        self.assertEqual(revision, self.row()["revision"])

    def test_concurrent_restart_membership_edits_preserve_both_rows(self):
        requests = [
            self.request({"auto_restart": {"enabled": True}}, name=name)
            for name in ("Sonarr", "Radarr")
        ]
        barrier = threading.Barrier(3)
        failures = []

        def apply(request):
            try:
                barrier.wait(timeout=5)
                policies.ServicePolicies(self.manager, self.updater).patch(request)
            except Exception as error:
                failures.append(error)

        threads = [
            threading.Thread(target=apply, args=(request,)) for request in requests
        ]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertEqual([], failures)
        entries = self.disk()["dumb"]["auto_restart"]["services"]
        self.assertEqual(
            {"Sonarr", "Radarr"}, {item["process_name"] for item in entries}
        )
        self.assertTrue(all(item["enabled"] for item in entries))

    def test_missing_or_changed_saved_identity_cannot_create_or_rename_service(self):
        saved = self.disk()
        saved["sonarr"]["instances"]["Default"]["process_name"] = "Renamed on disk"
        self.write_disk(saved)
        with self.assertRaises(policies.ServicePolicyError) as failure:
            self.subject.patch(self.request({"auto_update": {"enabled": True}}))
        self.assertEqual(409, failure.exception.status_code)
        self.assertEqual(saved, self.disk())

    def test_pinning_constraints_match_existing_updater_and_are_not_reset(self):
        self.manager.config["sonarr"]["instances"]["Default"][
            "pinned_version"
        ] = "v4.0.0"
        row = self.row()
        self.assertTrue(row["constraints"]["update_blocked"])
        self.assertEqual("pinned_version", row["constraints"]["update_block_reason"])
        self.subject.patch(
            self.request({"auto_update": {"enabled": True, "mode": "check_only"}})
        )
        self.assertEqual(
            "v4.0.0",
            self.manager.config["sonarr"]["instances"]["Default"]["pinned_version"],
        )

    def test_schedule_failure_is_partial_success_and_noop_retry_reapplies_schedule(
        self,
    ):
        for failure in (
            (False, "synthetic-not-public"),
            RuntimeError("synthetic-not-public"),
        ):
            with self.subTest(failure=type(failure).__name__):
                self.updater.reschedule_auto_update.reset_mock()
                self.updater.reschedule_auto_update.side_effect = (
                    failure if isinstance(failure, Exception) else None
                )
                self.updater.reschedule_auto_update.return_value = failure
                result = self.subject.patch(
                    self.request({"auto_update": {"enabled": True}})
                )
                self.assertEqual("retry_required", result["effects"]["update_schedule"])
                self.assertTrue(result["warnings"])
                self.assertNotIn("synthetic-not-public", json.dumps(result))
                self.assertTrue(
                    self.disk()["sonarr"]["instances"]["Default"]["auto_update"]
                )
                self.updater.reschedule_auto_update.side_effect = None
                self.updater.reschedule_auto_update.return_value = (
                    True,
                    "retry accepted",
                )
                retried = self.subject.patch(
                    self.request({"auto_update": {"enabled": True}})
                )
                self.assertFalse(retried["effects"]["persisted"])
                self.assertEqual("applied", retried["effects"]["update_schedule"])
                self.assertNotIn("warnings", retried)
                self.assertEqual(2, self.updater.reschedule_auto_update.call_count)

    def test_case_or_whitespace_colliding_instance_names_fail_without_any_mutation(
        self,
    ):
        base = self.disk()
        for name in ("sonarr", " Sonarr "):
            with self.subTest(name=name):
                config = copy.deepcopy(base)
                other = copy.deepcopy(config["sonarr"]["instances"]["Default"])
                other["process_name"] = name
                config["sonarr"]["instances"]["Other"] = other
                self.manager.config = copy.deepcopy(config)
                self.write_disk(config)
                rows = [
                    row
                    for row in self.subject.get()["services"]
                    if row["config_key"] == "sonarr"
                ]
                self.assertTrue(
                    all(row["constraints"]["ambiguous_identity"] for row in rows)
                )
                for change in (
                    {"auto_restart": {"enabled": True}},
                    {"auto_update": {"enabled": True}},
                ):
                    with self.assertRaises(policies.ServicePolicyError) as failure:
                        self.subject.patch(self.request(change))
                    self.assertEqual(409, failure.exception.status_code)
                    self.assertEqual(config, self.manager.config)
                    self.assertEqual(config, self.disk())
        self.updater.reschedule_auto_update.assert_not_called()

    def test_disk_only_normalized_identity_collision_is_also_held(self):
        saved = self.disk()
        other = copy.deepcopy(saved["sonarr"]["instances"]["Default"])
        other["process_name"] = "SONARR"
        saved["sonarr"]["instances"]["SavedOnly"] = other
        self.write_disk(saved)
        self.assertTrue(self.row()["constraints"]["ambiguous_identity"])
        with self.assertRaises(policies.ServicePolicyError) as failure:
            self.subject.patch(self.request({"auto_restart": {"enabled": True}}))
        self.assertEqual(409, failure.exception.status_code)
        self.assertEqual(saved, self.disk())

    def test_opaque_global_metadata_is_neither_public_service_nor_mutation_target(self):
        opaque = {
            "process_name": "privatefixture",
            "enabled": True,
            "command": ["private-fixture-command"],
            "private": "synthetic-private-metadata",
        }
        self.manager.config["dumb"]["ui"]["opaque_metadata"] = opaque
        snapshot = self.subject.get()
        self.assertNotIn("privatefixture", json.dumps(snapshot))
        self.assertNotIn("synthetic-private-metadata", json.dumps(snapshot))
        saved = self.disk()
        with self.assertRaises(policies.ServicePolicyError) as failure:
            self.subject.patch(
                {
                    "process_name": "privatefixture",
                    "expected_revision": "a" * 64,
                    "changes": {"auto_restart": {"enabled": True}},
                    "persist": True,
                }
            )
        self.assertEqual(404, failure.exception.status_code)
        self.assertEqual(saved, self.disk())
        self.assertEqual(opaque, self.manager.config["dumb"]["ui"]["opaque_metadata"])


class ServicePolicyEngineTests(unittest.TestCase):
    def test_expected_stop_allows_restart_when_original_process_already_exited(self):
        handler = object.__new__(ProcessHandler)
        handler.shutting_down = False
        handler.process_names = {}
        handler.process_registry_lock = threading.RLock()
        handler._prefixed_name = Mock(return_value="Sonarr")
        handler.logger = Mock()
        expected_process = Mock()
        manager = SimpleNamespace(find_key_for_process=lambda _name: ("sonarr", None))

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.CONFIG_MANAGER", manager),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_jobs_active",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_recovery_pending",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning"
            ) as cancel_fuse_tuning,
        ):
            result = handler.stop_process(
                "Sonarr",
                disable_restart=False,
                expected_process=expected_process,
                verify_expected_process=True,
            )

        self.assertIs(result, True)
        cancel_fuse_tuning.assert_not_called()

    def test_expected_stop_allows_restart_when_process_exits_during_fuse_cancel(self):
        handler = object.__new__(ProcessHandler)
        original = Mock()
        handler.shutting_down = False
        handler.process_names = {"Sonarr": original}
        handler.subprocess_loggers = {}
        handler.process_registry_lock = threading.RLock()
        handler._prefixed_name = Mock(return_value="Sonarr")
        handler._signal_process_group = Mock()
        handler.logger = Mock()
        manager = SimpleNamespace(find_key_for_process=lambda _name: ("sonarr", None))

        def finish_original(*_args, **_kwargs):
            handler.process_names.pop("Sonarr")
            return True

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.CONFIG_MANAGER", manager),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_jobs_active",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_recovery_pending",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning",
                side_effect=finish_original,
            ),
        ):
            result = handler.stop_process(
                "Sonarr",
                disable_restart=False,
                expected_process=original,
                verify_expected_process=True,
            )

        self.assertIs(result, True)
        handler._signal_process_group.assert_not_called()

    def test_expected_stop_rejects_replacement_installed_during_fuse_cancel(self):
        handler = object.__new__(ProcessHandler)
        original = Mock()
        replacement = Mock()
        handler.shutting_down = False
        handler.process_names = {"Sonarr": original}
        handler.subprocess_loggers = {}
        handler.process_registry_lock = threading.RLock()
        handler._prefixed_name = Mock(return_value="Sonarr")
        handler._signal_process_group = Mock()
        handler.logger = Mock()
        manager = SimpleNamespace(find_key_for_process=lambda _name: ("sonarr", None))

        def install_replacement(*_args, **_kwargs):
            handler.process_names["Sonarr"] = replacement
            return True

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.CONFIG_MANAGER", manager),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_jobs_active",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_recovery_pending",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning",
                side_effect=install_replacement,
            ),
        ):
            result = handler.stop_process(
                "Sonarr",
                disable_restart=False,
                expected_process=original,
                verify_expected_process=True,
            )

        self.assertEqual(
            (False, "The managed service process changed before shutdown."), result
        )
        handler._signal_process_group.assert_not_called()

    def test_queued_restart_starts_service_when_original_exits_before_guarded_stop(
        self,
    ):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        original = Mock()
        handler.process_names["Sonarr"] = original
        handler.is_startup_complete = Mock(return_value=True)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler._get_service_restart_policy = Mock(
            return_value={"enabled": True, "backoff_seconds": [0]}
        )
        handler.start_process = Mock(return_value=(True, None))
        threads = []

        class DeferredThread:
            def __init__(self, target, **_kwargs):
                self.target = target
                threads.append(self)

            def start(self):
                pass

        manager = SimpleNamespace(find_key_for_process=lambda _name: ("sonarr", None))
        stop_process = handler.stop_process

        def finish_before_guarded_stop(*args, **kwargs):
            handler.process_names.pop("Sonarr")
            return stop_process(*args, **kwargs)

        handler.stop_process = Mock(side_effect=finish_before_guarded_stop)
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.CONFIG_MANAGER", manager),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_jobs_active",
                return_value=False,
            ),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_v2_recovery_pending",
                return_value=False,
            ),
            patch("utils.processes.threading.Thread", DeferredThread),
            patch("utils.processes.notify_event"),
        ):
            handler._maybe_schedule_restart("Sonarr", "synthetic failure")
            threads[0].target()

        handler.stop_process.assert_called_once()
        handler.start_process.assert_called_once_with("Sonarr")
        self.assertFalse(handler.auto_restart_state["Sonarr"]["pending"])

    def test_queued_restart_does_not_stop_a_replacement_process(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        original = Mock()
        replacement = Mock()
        handler.process_names["Sonarr"] = original
        handler.is_startup_complete = Mock(return_value=True)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler._get_service_restart_policy = Mock(
            return_value={"enabled": True, "backoff_seconds": [0]}
        )

        def stop_expected(process_name, *, expected_process, **_kwargs):
            if handler.process_names.get(process_name) is expected_process:
                handler.process_names.pop(process_name)
            return True, None

        handler.stop_process = Mock(side_effect=stop_expected)
        handler.start_process = Mock(return_value=(True, None))
        threads = []

        class DeferredThread:
            def __init__(self, target, **_kwargs):
                self.target = target
                threads.append(self)

            def start(self):
                pass

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.threading.Thread", DeferredThread),
            patch("utils.processes.notify_event"),
        ):
            handler._maybe_schedule_restart("Sonarr", "synthetic failure")
            handler.process_names["Sonarr"] = replacement
            threads[0].target()

        handler.stop_process.assert_not_called()
        handler.start_process.assert_not_called()
        self.assertFalse(handler.auto_restart_state["Sonarr"]["pending"])
        self.assertEqual(handler.auto_restart_state["Sonarr"]["restart_attempts"], 0)

    def test_replacement_restart_request_supersedes_stale_pending_timer(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        original = Mock()
        replacement = Mock()
        handler.process_names["Sonarr"] = original
        handler.is_startup_complete = Mock(return_value=True)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler._get_service_restart_policy = Mock(
            return_value={"enabled": True, "backoff_seconds": [0]}
        )

        def stop_expected(process_name, *, expected_process, **_kwargs):
            if handler.process_names.get(process_name) is expected_process:
                handler.process_names.pop(process_name)
            return True, None

        handler.stop_process = Mock(side_effect=stop_expected)
        handler.start_process = Mock(return_value=(True, None))
        threads = []

        class DeferredThread:
            def __init__(self, target, **_kwargs):
                self.target = target
                threads.append(self)

            def start(self):
                pass

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.threading.Thread", DeferredThread),
            patch("utils.processes.notify_event"),
        ):
            handler._maybe_schedule_restart(
                "Sonarr", "old child failed", expected_process=original
            )
            handler.process_names["Sonarr"] = replacement
            handler._maybe_schedule_restart(
                "Sonarr", "replacement failed", expected_process=replacement
            )

            self.assertEqual(len(threads), 2)
            current_token = handler.auto_restart_state["Sonarr"]["pending_token"]
            threads[0].target()
            self.assertEqual(
                handler.auto_restart_state["Sonarr"]["pending_token"], current_token
            )
            handler.stop_process.assert_not_called()

            threads[1].target()

        handler.stop_process.assert_called_once_with(
            "Sonarr",
            disable_restart=False,
            expected_process=replacement,
            verify_expected_process=True,
        )
        handler.start_process.assert_called_once_with("Sonarr")
        self.assertFalse(handler.auto_restart_state["Sonarr"]["pending"])

    def test_restart_request_during_replacement_start_is_queued_after_start(self):
        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        original = Mock()
        replacement = Mock()
        handler.process_names["Sonarr"] = original
        handler.is_startup_complete = Mock(return_value=True)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler._get_service_restart_policy = Mock(
            return_value={"enabled": True, "backoff_seconds": [0]}
        )
        start_entered = threading.Event()
        finish_start = threading.Event()
        start_timeouts = []

        def stop_expected(process_name, *, expected_process, **_kwargs):
            with handler.process_registry_lock:
                if handler.process_names.get(process_name) is expected_process:
                    handler.process_names.pop(process_name)
            return True, None

        def start_replacement(_process_name):
            with handler.process_registry_lock:
                handler.process_names["Sonarr"] = replacement
            start_entered.set()
            if not finish_start.wait(timeout=2):
                start_timeouts.append(True)
                return False, "test start barrier timed out"
            return True, None

        handler.stop_process = Mock(side_effect=stop_expected)
        handler.start_process = Mock(side_effect=start_replacement)
        scheduled_threads = []
        real_thread = threading.Thread
        second_lock_requested = threading.Event()
        lock_request_count = 0
        lock_request_guard = threading.Lock()
        get_transition_lock = handler._restart_transition_lock_for

        def track_transition_lock_request(internal_name):
            nonlocal lock_request_count
            lock = get_transition_lock(internal_name)
            with lock_request_guard:
                lock_request_count += 1
                if lock_request_count == 2:
                    second_lock_requested.set()
            return lock

        handler._restart_transition_lock_for = track_transition_lock_request

        class DeferredThread:
            def __init__(self, target, **_kwargs):
                self.target = target
                scheduled_threads.append(self)

            def start(self):
                pass

        scheduler_done = threading.Event()

        def schedule_replacement_failure():
            try:
                handler._maybe_schedule_restart(
                    "Sonarr", "replacement failed", expected_process=replacement
                )
            finally:
                scheduler_done.set()

        worker_errors = []

        def run_initial_worker():
            try:
                scheduled_threads[0].target()
            except BaseException as error:
                worker_errors.append(error)

        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.threading.Thread", DeferredThread),
            patch("utils.processes.notify_event"),
        ):
            handler._maybe_schedule_restart(
                "Sonarr", "original failed", expected_process=original
            )
            self.assertEqual(1, len(scheduled_threads))
            worker = real_thread(target=run_initial_worker)
            worker.start()
            self.assertTrue(start_entered.wait(timeout=2))

            scheduler = real_thread(target=schedule_replacement_failure)
            scheduler.start()
            self.assertTrue(second_lock_requested.wait(timeout=2))
            self.assertFalse(scheduler_done.is_set())

            finish_start.set()
            worker.join(timeout=2)
            scheduler.join(timeout=2)
            self.assertEqual(2, len(scheduled_threads))
            scheduled_threads[1].target()

        self.assertFalse(worker.is_alive())
        self.assertFalse(scheduler.is_alive())
        self.assertEqual([], worker_errors)
        self.assertEqual([], start_timeouts)
        self.assertEqual(2, handler.start_process.call_count)
        self.assertEqual(2, len(scheduled_threads))
        state = handler.auto_restart_state["Sonarr"]
        self.assertFalse(state["pending"])
        self.assertIsNone(state["pending_process"])

    def test_disabled_service_cancels_old_schedule_without_creating_or_starting_anything(
        self,
    ):
        from utils import auto_update

        updater = object.__new__(Update)
        updater._cancel_auto_update_job = Mock()
        updater._safe_record_update_status = Mock()
        updater.update_schedule = Mock()
        config = {"enabled": False, "auto_update": True}
        manager = SimpleNamespace(
            find_key_for_process=lambda _name: ("sonarr", "Default"),
            get_instance=lambda *_args: config,
        )
        with patch.object(auto_update, "CONFIG_MANAGER", manager):
            self.assertEqual(
                (True, "Policy saved for the next service start"),
                updater.reschedule_auto_update("Sonarr"),
            )
        updater._cancel_auto_update_job.assert_called_once_with("Sonarr")
        updater.update_schedule.assert_not_called()
        self.assertEqual({"enabled": False, "auto_update": True}, config)

    def test_queued_restart_rechecks_policy_before_stopping_or_spawning(self):
        handler = object.__new__(ProcessHandler)
        handler.logger = Mock()
        handler.shutting_down = False
        handler.auto_restart_lock = threading.Lock()
        handler._restart_transition_locks = {}
        handler.process_registry_lock = threading.RLock()
        handler.auto_restart_state = {}
        handler.process_names = {"Sonarr": Mock()}
        handler.is_startup_complete = Mock(return_value=True)
        handler._is_restart_disabled = Mock(return_value=False)
        handler._migration_blocks_auto_restart = Mock(return_value=False)
        handler._get_silo_context = Mock(return_value=(None, {}))
        handler._get_service_restart_policy = Mock(
            side_effect=[{"enabled": True, "backoff_seconds": [0]}, None]
        )
        handler.stop_process = Mock()
        handler.start_process = Mock(return_value=(True, None))
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch("utils.processes.threading.Thread") as thread,
            patch("utils.processes.notify_event") as notify,
        ):
            handler._maybe_schedule_restart("Sonarr", "synthetic exit")
            self.assertTrue(handler.auto_restart_state["Sonarr"]["pending"])
            thread.call_args.kwargs["target"]()
        handler.stop_process.assert_not_called()
        handler.start_process.assert_not_called()
        notify.assert_not_called()
        self.assertFalse(handler.auto_restart_state["Sonarr"]["pending"])
        self.assertEqual(0, handler.auto_restart_state["Sonarr"]["restart_attempts"])


class ServicePolicyHttpTests(unittest.TestCase):
    def test_real_router_binding_auth_cas_bounds_and_no_store(self):
        # Discovery elsewhere supplies synthetic web modules. A clean child
        # keeps this a real FastAPI/Pydantic contract check, not a stub test.
        program = r"""
from fastapi import FastAPI, HTTPException
import asyncio
import json as codec
from types import SimpleNamespace
from api.routers.service_policies import service_policies_router, get_service_policies
from utils.dependencies import get_optional_current_user
from tests.test_service_policies import ServicePolicyTests
case=ServicePolicyTests()
case.setUp()
try:
    app=FastAPI()
    app.include_router(service_policies_router,prefix='/config')
    app.dependency_overrides[get_service_policies]=lambda:case.subject
    app.dependency_overrides[get_optional_current_user]=lambda:'fixture-operator'
    class Client:
        def request(self,method,path,json=None,content=b''):
            async def send():
                body=codec.dumps(json).encode() if json is not None else content
                messages=[]
                received=False
                async def receive():
                    nonlocal received
                    if received:
                        return {'type':'http.disconnect'}
                    received=True
                    return {'type':'http.request','body':body,'more_body':False}
                async def emit(message):
                    messages.append(message)
                await app({'type':'http','asgi':{'version':'3.0'},'http_version':'1.1',
                           'method':method,'scheme':'http','path':path,'raw_path':path.encode(),
                           'query_string':b'','root_path':'','client':('127.0.0.1',12345),
                           'server':('fixture.test',80),
                           'headers':[(b'host',b'fixture.test'),(b'content-type',b'application/json')]},
                          receive,emit)
                start=next(item for item in messages if item['type']=='http.response.start')
                output=b''.join(item.get('body',b'') for item in messages if item['type']=='http.response.body')
                return SimpleNamespace(status_code=start['status'],history=[],
                                       headers={k.decode():v.decode() for k,v in start['headers']},
                                       text=output.decode(),json=lambda:codec.loads(output))
            return asyncio.run(send())
        def get(self,path,**kwargs):
            return self.request('GET',path,**kwargs)
        def patch(self,path,**kwargs):
            return self.request('PATCH',path,**kwargs)
    client=Client()
    response=client.get('/config/service-policies')
    assert response.status_code==200,response.text
    assert response.history==[]
    assert response.headers['cache-control']=='no-store, private'
    row=next(row for row in response.json()['services'] if row['process_name']=='Sonarr')
    request={'persist':True,'process_name':'Sonarr','expected_revision':row['revision'],'changes':{'auto_update':{'mode':'check_only'}}}
    result=client.patch('/config/service-policies',json=request)
    assert result.status_code==200,result.text
    assert result.history==[]
    assert result.json()['protocol']==1
    assert client.patch('/config/service-policies',json=request).status_code==409
    request=case.request({'auto_restart':{'overrides':{'max_restarts':None}}})
    assert client.patch('/config/service-policies',json=request).status_code==200
    assert not case.row()['policies']['auto_restart']['configured']
    request=case.request({'auto_update':{'enabled':True}})
    request['persist']=1
    assert client.patch('/config/service-policies',json=request).status_code==422
    request['persist']=False
    assert client.patch('/config/service-policies',json=request).status_code==400
    request['persist']=True
    request['private_unrelated']='synthetic-do-not-echo'
    bad=client.patch('/config/service-policies',json=request)
    assert bad.status_code==422 and 'synthetic-do-not-echo' not in bad.text
    assert client.patch('/config/service-policies',content=b' '*32769).status_code==413
    def denied():
        raise HTTPException(401,'Authentication required')
    app.dependency_overrides[get_optional_current_user]=denied
    assert client.get('/config/service-policies').status_code==401
    assert client.patch('/config/service-policies',json=case.request({'auto_update':{'enabled':True}})).status_code==401
finally:
    case.doCleanups()
print('Real policy HTTP auth/CAS/no-store/bounds/null-inherit contract passed')
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", program],
            capture_output=True,
            text=True,
            timeout=40,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
