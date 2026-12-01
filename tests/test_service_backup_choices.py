"""Request-local service inventory work and bounded overlapping readers."""

from copy import deepcopy
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_installation_backup as manager_fixtures
from tests.test_service_backup_scope import ServiceBackupFixture
from tests.test_service_backup_postgres import configuration as postgres_configuration
from utils import service_backup_postgres as postgres
from utils import service_backup_scope as scope
from utils.installation_backup import InstallationBackupError
from utils.service_backup import ServiceBackupOperations


class ServiceChoicesInventoryTests(ServiceBackupFixture):
    def manager(self):
        return SimpleNamespace(
            config=deepcopy(self.config),
            config_manager=SimpleNamespace(file_path=self.config_path),
            state_root=self.state_root,
        )

    def test_declarations_and_database_specs_are_read_once_per_request(self):
        manager = self.manager()
        with (
            patch.object(
                scope, "_declared_roots", wraps=scope._declared_roots
            ) as roots,
            patch.object(
                postgres, "_specifications", wraps=postgres._specifications
            ) as specs,
            patch("utils.backup_storage.mount_records", return_value=[]) as mounts,
        ):
            result = ServiceBackupOperations(manager).choices()
        self.assertTrue(all(row["available"] for row in result["services"]))
        self.assertEqual(
            roots.call_count, len(scope.configured_service_entries(self.config))
        )
        self.assertEqual(specs.call_count, len(list(postgres._entries(self.config))))
        self.assertEqual(mounts.call_count, 1)

    def test_choices_use_one_private_configuration_snapshot(self):
        fixture = self

        class Manager:
            config_manager = SimpleNamespace(file_path=fixture.config_path)
            state_root = fixture.state_root
            reads = 0

            @property
            def config(self):
                self.reads += 1
                return deepcopy(fixture.config)

        manager = Manager()
        ServiceBackupOperations(manager).choices()
        self.assertEqual(manager.reads, 1)

    def choices(self, manager=None):
        return {
            row["id"]: row
            for row in ServiceBackupOperations(manager or self.manager()).choices()[
                "services"
            ]
        }

    def test_each_new_request_and_public_resolver_observe_retargeted_alias(self):
        alias = self.root / "alias"
        alias.symlink_to(self.first, target_is_directory=True)
        self.first_config()["config_dir"] = str(alias)
        manager = self.manager()
        self.assertEqual(
            self.choices(manager)["fixture:first"]["required_service_ids"], []
        )
        alias.unlink()
        alias.symlink_to(self.second, target_is_directory=True)
        self.assertEqual(
            self.choices(manager)["fixture:first"]["required_service_ids"],
            ["fixture:second"],
        )
        with self.assertRaises(scope.ServiceBackupScopeError) as failure:
            scope.resolve_service_scope(
                manager.config, ["fixture:first"], self.config_path, self.state_root
            )
        self.assertEqual(failure.exception.required_service_ids, ("fixture:second",))

    def test_public_scope_reobserves_alias_changed_during_its_invocation(self):
        alias = self.root / "changing-alias"
        alias.symlink_to(self.first, target_is_directory=True)
        self.first_config()["config_dir"] = str(alias)
        original = scope._physical
        observations = []

        def physical(path):
            resolved = original(path)
            if path == alias:
                observations.append(resolved)
                if len(observations) == 1:
                    alias.unlink()
                    alias.symlink_to(self.second, target_is_directory=True)
            return resolved

        with patch.object(scope, "_physical", side_effect=physical):
            with self.assertRaises(scope.ServiceBackupScopeError) as failure:
                self.scope()
        self.assertEqual(failure.exception.required_service_ids, ("fixture:second",))
        self.assertGreaterEqual(len(observations), 2)
        self.assertEqual(observations[:2], [self.first, self.second])

    def test_public_scope_revalidates_process_ownership_after_filesystem_checks(self):
        original = scope._physical
        changed = False

        def physical(path):
            nonlocal changed
            resolved = original(path)
            if not changed:
                changed = True
                self.config["other"]["process_name"] = "First service"
            return resolved

        with patch.object(scope, "_physical", side_effect=physical):
            with self.assertRaisesRegex(
                scope.ServiceBackupScopeError, "shared or reserved"
            ):
                self.scope()

    def test_new_request_observes_nested_mount_and_configured_owner(self):
        manager = self.manager()
        self.assertTrue(self.choices(manager)["fixture:first"]["available"])
        with patch(
            "utils.backup_storage.mount_records",
            return_value=[
                {"path": "/", "device": "0:1", "root": "/"},
                {
                    "path": str(self.first / "nested"),
                    "device": "0:42",
                    "root": "/",
                },
            ],
        ):
            changed = self.choices(manager)["fixture:first"]
        self.assertFalse(changed["available"])
        self.assertIn("nested mount", changed["blocking_reasons"][0])
        manager.config["fixture"]["instances"]["second"]["config_dir"] = str(self.first)
        changed = self.choices(manager)["fixture:first"]
        self.assertEqual(changed["required_service_ids"], ["fixture:second"])

    def test_mount_coordinates_are_observed_once_and_not_reused_next_request(self):
        manager = self.manager()
        original = scope._filesystem_coordinate
        records = [
            {"path": "/", "device": "0:1", "root": "/"},
            {"path": str(self.first), "device": "0:42", "root": "/same"},
            {"path": str(self.second), "device": "0:42", "root": "/same"},
        ]
        with (
            patch("utils.backup_storage.mount_records", return_value=records),
            patch.object(scope, "_filesystem_coordinate", wraps=original) as coordinate,
        ):
            self.assertEqual(
                self.choices(manager)["fixture:first"]["required_service_ids"],
                ["fixture:second"],
            )
            observed = [call.args[0] for call in coordinate.call_args_list]
        self.assertEqual(len(observed), len(set(observed)))
        self.assertEqual(
            self.choices(manager)["fixture:first"]["required_service_ids"], []
        )

    def test_choices_match_fresh_public_resolver_for_shared_and_invalid_owners(self):
        def reference(config):
            rows = []
            for entry in scope.configured_service_entries(config):
                row = {
                    key: value
                    for key, value in entry.items()
                    if key != "service_config"
                }
                selected = [entry["id"]]
                while True:
                    try:
                        scope.resolve_service_scope(
                            config, selected, self.config_path, self.state_root
                        )
                    except (
                        scope.InstallationArchiveError,
                        OSError,
                        ValueError,
                    ) as error:
                        additions = [
                            identifier
                            for identifier in getattr(error, "required_service_ids", ())
                            if identifier not in selected
                        ]
                        if additions:
                            selected.extend(additions)
                            continue
                        row.update(
                            supported=False, reason=str(error), required_service_ids=[]
                        )
                    else:
                        required = sorted(set(selected) - {entry["id"]})
                        row.update(
                            supported=True, reason=None, required_service_ids=required
                        )
                        if required:
                            row["warning"] = (
                                "Shared application data requires selecting these services together."
                            )
                    break
                rows.append(row)
            return rows

        configurations = [deepcopy(self.config) for _ in range(4)]
        configurations[1]["fixture"]["instances"]["second"]["config_dir"] = str(
            self.first
        )
        configurations[2]["fixture"]["instances"]["second"][
            "process_name"
        ] = "First service"
        configurations[3]["other"]["config_dir"] = "/data"
        for configuration in configurations:
            with self.subTest(configuration=configurations.index(configuration)):
                self.assertEqual(
                    scope.enumerate_service_choices(
                        configuration, self.config_path, self.state_root
                    ),
                    reference(configuration),
                )

    def test_unreadable_declared_alias_remains_a_blocker_for_other_choices(self):
        alias = self.root / "cycle"
        alias.symlink_to(alias)
        self.config["other"]["config_dir"] = str(alias)
        choices = self.choices()
        self.assertTrue(all(not row["available"] for row in choices.values()))
        self.assertTrue(
            all(
                "cyclic or unreadable" in row["blocking_reasons"][0]
                for row in choices.values()
            )
        )

    def test_database_graph_matches_public_errors_and_keeps_duplicate_owners(self):
        configurations = [postgres_configuration() for _ in range(5)]
        configurations[1]["radarr"]["instances"]["Default"].update(
            postgres_main_db="same", postgres_log_db="same"
        )
        configurations[2]["seerr"] = {
            "process_name": "Seerr",
            "postgres_enabled": True,
            "env": {
                "DB_TYPE": "postgres",
                "DB_HOST": "127.0.0.1",
                "DB_USER": "other_role",
                "DB_NAME": "radarr-main",
            },
        }
        configurations[3]["seerr"] = {
            "process_name": "Seerr",
            "postgres_enabled": True,
            "env": {"DB_TYPE": "postgres", "DB_HOST": "database.example.invalid"},
        }
        configurations[4]["radarr"]["instances"]["Default"]["postgres_enabled"] = False
        for config in configurations:
            inventory = postgres._ServiceDatabaseInventory(config)
            for key, instance, _service in postgres._entries(config):
                with self.subTest(
                    case=configurations.index(config), key=key, instance=instance
                ):
                    try:
                        expected = postgres.service_databases(config, key, instance)
                    except postgres.ServicePostgresError as error:
                        with self.assertRaises(postgres.ServicePostgresError) as actual:
                            inventory.selected(key, instance)
                        self.assertEqual(str(actual.exception), str(error))
                    else:
                        self.assertEqual(inventory.selected(key, instance), expected)
        inventory = postgres._ServiceDatabaseInventory(configurations[0])
        with self.assertRaisesRegex(postgres.ServicePostgresError, "no longer exists"):
            inventory.selected("radarr", "missing")

    def test_database_changes_are_fresh_and_choices_never_export_private_graph(self):
        manager = self.manager()
        manager.config.update(postgres_configuration())
        first = self.choices(manager)
        self.assertTrue(first["radarr:Default"]["available"])
        manager.config["seerr"] = {
            "process_name": "Seerr",
            "config_dir": str(self.root / "seerr"),
            "postgres_enabled": True,
            "env": {
                "DB_TYPE": "postgres",
                "DB_HOST": "127.0.0.1",
                "DB_USER": "private-other-role",
                "DB_NAME": "radarr-main",
            },
        }
        changed = self.choices(manager)
        self.assertFalse(changed["radarr:Default"]["available"])
        self.assertIn("shared", changed["radarr:Default"]["blocking_reasons"][0])
        self.assertFalse(changed["seerr"]["available"])
        self.assertNotIn("private-other-role", json.dumps(changed))
        with self.assertRaisesRegex(postgres.ServicePostgresError, "shared"):
            postgres.service_databases(manager.config, "radarr", "Default")


class ServiceChoicesAdmissionTests(unittest.TestCase):
    setUp = manager_fixtures.ManagerTests.setUp
    join_worker = manager_fixtures.ManagerTests.join_worker

    def test_overlapping_choices_refuse_without_waiting_or_holding_manager_lock(self):
        entered, release = threading.Event(), threading.Event()
        outcomes = []

        def choices(_operations):
            entered.set()
            if not release.wait(3):
                raise AssertionError("fixture reader was not released")
            return {"protocol": 1, "services": []}

        def reader():
            try:
                outcomes.append(self.manager.service_choices())
            except BaseException as error:
                outcomes.append(error)

        with patch.object(ServiceBackupOperations, "choices", choices):
            first = threading.Thread(target=reader)
            second = threading.Thread(target=reader)
            try:
                first.start()
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.manager._lock.acquire(blocking=False))
                self.manager._lock.release()
                second.start()
                second.join(0.2)
                self.assertFalse(
                    second.is_alive(), "overlapping reader waited on inventory"
                )
                self.assertEqual(len(outcomes), 1)
                self.assertIsInstance(outcomes[0], InstallationBackupError)
                self.assertIn("retry", str(outcomes[0]).lower())
            finally:
                release.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
        self.assertEqual(self.manager.service_choices()["protocol"], 1)

    def test_choices_reader_releases_after_error_and_baseexception_cancellation(self):
        class Cancelled(BaseException):
            pass

        for error in (ValueError("fixture unreadable inventory"), Cancelled()):
            with self.subTest(error=type(error).__name__):
                with patch.object(
                    ServiceBackupOperations, "choices", side_effect=error
                ):
                    with self.assertRaises(type(error)):
                        self.manager.service_choices()
                with patch.object(
                    ServiceBackupOperations,
                    "choices",
                    return_value={"protocol": 1, "services": []},
                ):
                    self.assertEqual(self.manager.service_choices()["protocol"], 1)
