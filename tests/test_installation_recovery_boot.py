"""Offline boot-order regressions: no real processes, global config or mounts."""

import ast
import copy
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import MethodType, ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def definitions(filename, names, namespace):
    tree = ast.parse(Path(__file__).parents[1].joinpath(filename).read_text())
    selected = ast.Module(
        body=[
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names
        ],
        type_ignores=[],
    )
    exec(compile(selected, filename, "exec"), namespace)  # noqa: S102
    return namespace


class StopBoot(BaseException):
    pass


class RecoveryBootTests(unittest.TestCase):
    def namespace(self):
        events = []
        controller = SimpleNamespace(boot_error=None)
        controller.initialize_controller = Mock(
            side_effect=lambda: events.append("initialize_controller")
        )
        controller.start_scheduler = Mock(
            side_effect=lambda: events.append("scheduler")
        )
        admission_module = ModuleType("utils.infinidysk_migration_admission")
        admission_module.infinidysk_major_recovery_pending = Mock(return_value=False)
        manager_module = ModuleType("utils.installation_backup")
        manager_module.get_installation_backup_manager = Mock(return_value=controller)
        hold = [None]
        manager_module.installation_backup_blocker = (
            lambda: controller.boot_error or hold[0]
        )
        self.addCleanup(patch.stopall)
        storage = SimpleNamespace(boot_error=None)
        storage_module = ModuleType("utils.backup_storage")
        storage_module.get_backup_storage = Mock(return_value=storage)
        patch.dict(
            sys.modules,
            {
                "utils.installation_backup": manager_module,
                "utils.infinidysk_migration_admission": admission_module,
                "utils.backup_storage": storage_module,
            },
        ).start()
        handler = SimpleNamespace(
            _service_lifecycle_lock=threading.RLock(),
            _service_reset_in_progress=False,
            _service_start_inflight=0,
            start_auto_restart_monitor=Mock(
                side_effect=lambda: events.append("auto_restart")
            ),
            set_startup_phase=Mock(),
            setup_tracker_lock=threading.RLock(),
            setup_tracker=set(),
            start_process=Mock(return_value=(True, None)),
            register_external_process=Mock(),
            set_startup_expected_services=Mock(),
            set_recovery_required=Mock(),
        )
        manager = SimpleNamespace(
            file_path="/nonexistent-private-test/config.json",
            get=lambda key, default=None: {"puid": 1001, "pgid": 1001}.get(
                key, default
            ),
        )
        private = Mock(return_value=(True, None))
        users = SimpleNamespace(
            PRIVATE_CONTROLLER_CONFIG_ENTRIES={
                ".dumb-setup",
                "installation-backups",
                "backup-storage",
            },
            _repair_private_controller_tree=private,
            repair_infinidysk_v2_state=Mock(return_value=(True, None)),
            create_system_user=Mock(side_effect=lambda: events.append("create_user")),
        )
        namespace = definitions(
            "main.py",
            {
                "_repair_boot_controller_state",
                "_initialize_installation_recovery",
                "_start_recovery_control_plane",
                "_major_migration_recovery_reason",
                "main",
            },
            {
                "os": os,
                "threading": SimpleNamespace(
                    Event=lambda: SimpleNamespace(wait=lambda: events.append("wait"))
                ),
                "logger": Mock(),
                "user_management": users,
                "config": manager,
                "ProcessHandler": Mock(return_value=handler),
                "Update": Mock(),
                "ConnectionManager": Mock(),
                "websocket_manager": Mock(),
                "log_ascii_art": Mock(),
                "initialize_dependencies": Mock(
                    side_effect=lambda **kw: events.append(
                        "dependencies_recovery"
                        if kw["recovery_only"]
                        else "dependencies_normal"
                    )
                ),
                "frontend_entrypoint_exists": Mock(return_value=True),
                "sync_frontend_source_from_image": Mock(),
                "start_fastapi_process": Mock(),
            },
        )
        return namespace, controller, handler, manager, users, events, hold

    def test_prepared_review_boot_is_typed_maintenance_and_never_starts_apps(self):
        ns, controller, handler, _, users, events, _ = self.namespace()
        sys.modules[
            "utils.infinidysk_migration_admission"
        ].infinidysk_major_recovery_pending.return_value = True
        native = ModuleType("utils.infinidysk_v2_migration")
        native.INFINIDYSK_V2_MIGRATION_MANAGER = SimpleNamespace(
            has_prepared_job=lambda: True, has_recovery_pending_job=lambda: False
        )
        with patch.dict(sys.modules, {"utils.infinidysk_v2_migration": native}):
            ns["_start_recovery_control_plane"] = Mock()
            ns["main"]()
        users.create_system_user.assert_not_called()
        controller.start_scheduler.assert_not_called()
        handler.start_auto_restart_monitor.assert_not_called()
        self.assertTrue(ns["initialize_dependencies"].call_args.kwargs["recovery_only"])
        self.assertEqual(
            "infinidysk_prepared",
            ns["_start_recovery_control_plane"].call_args.kwargs["maintenance_kind"],
        )

    def test_actual_recovery_takes_priority_over_a_retained_prepared_review(self):
        ns, _, _, _, _, _, _ = self.namespace()
        sys.modules[
            "utils.infinidysk_migration_admission"
        ].infinidysk_major_recovery_pending.return_value = True
        native = ModuleType("utils.infinidysk_v2_migration")
        native.INFINIDYSK_V2_MIGRATION_MANAGER = SimpleNamespace(
            has_prepared_job=lambda: True, has_recovery_pending_job=lambda: True
        )
        with patch.dict(sys.modules, {"utils.infinidysk_v2_migration": native}):
            ns["_start_recovery_control_plane"] = Mock()
            ns["main"]()
        self.assertNotIn(
            "maintenance_kind", ns["_start_recovery_control_plane"].call_args.kwargs
        )

    def test_prepared_control_plane_has_no_synthetic_recovery_failure(self):
        ns, _, handler, manager, _, _, _ = self.namespace()
        root = {
            "api_service": {"enabled": True, "process_name": "DUMB API"},
            "frontend": {
                "enabled": True,
                "process_name": "DUMB Frontend",
                "command": ["node", "installed.mjs"],
            },
        }
        manager.get = lambda key, default=None: root if key == "dumb" else default
        ns["_start_recovery_control_plane"](
            handler, manager, "Prepared review", maintenance_kind="infinidysk_prepared"
        )
        handler.set_recovery_required.assert_called_once_with(
            {}, maintenance_kind="infinidysk_prepared"
        )

    def test_major_migration_recovery_branches_before_user_aliases_and_workers(self):
        ns, controller, handler, _, users, events, _ = self.namespace()
        admission = sys.modules["utils.infinidysk_migration_admission"]
        admission.infinidysk_major_recovery_pending.return_value = True
        ns["_start_recovery_control_plane"] = Mock(
            side_effect=lambda *args, **kwargs: events.append("major_recovery_control")
        )
        ns["main"]()
        users.create_system_user.assert_not_called()
        controller.start_scheduler.assert_not_called()
        handler.start_auto_restart_monitor.assert_not_called()
        self.assertTrue(ns["initialize_dependencies"].call_args.kwargs["recovery_only"])
        self.assertEqual(
            ns["_start_recovery_control_plane"].call_args.kwargs["label"],
            "InfiniDysk migration recovery",
        )
        self.assertEqual(
            events,
            [
                "initialize_controller",
                "dependencies_recovery",
                "major_recovery_control",
                "wait",
            ],
        )
        ns["sync_frontend_source_from_image"].assert_not_called()

    def test_frontend_image_sync_runs_after_recovery_gate_before_normal_workers(self):
        ns, _, handler, _, _, events, _ = self.namespace()
        ns["sync_frontend_source_from_image"].side_effect = (
            lambda *_args, **_kwargs: events.append("frontend_sync")
        )

        def stop_after_auto_restart():
            events.append("auto_restart")
            raise StopBoot()

        handler.start_auto_restart_monitor.side_effect = stop_after_auto_restart
        with self.assertRaises(StopBoot):
            ns["main"]()

        self.assertLess(
            events.index("initialize_controller"), events.index("frontend_sync")
        )
        self.assertLess(
            events.index("frontend_sync"), events.index("dependencies_normal")
        )
        self.assertLess(
            events.index("dependencies_normal"), events.index("auto_restart")
        )
        ns["sync_frontend_source_from_image"].assert_called_once_with(
            ns["config"], logger=ns["logger"]
        )

    def test_unreadable_major_recovery_state_holds_normal_startup_without_secrets(self):
        ns, _, handler, _, users, _, _ = self.namespace()
        admission = sys.modules["utils.infinidysk_migration_admission"]
        admission.infinidysk_major_recovery_pending.side_effect = OSError(
            "private-secret"
        )
        ns["_start_recovery_control_plane"] = Mock()
        ns["main"]()
        users.create_system_user.assert_not_called()
        handler.start_auto_restart_monitor.assert_not_called()
        self.assertTrue(ns["initialize_dependencies"].call_args.kwargs["recovery_only"])
        self.assertNotIn("private-secret", repr(ns["logger"].mock_calls))
        self.assertIn(
            "unavailable", ns["_start_recovery_control_plane"].call_args.args[2]
        )

    def test_unreadable_migration_state_keeps_real_recovery_frontend_admitted(self):
        ns, controller, handler, manager, users, events, _ = self.namespace()
        admission = sys.modules["utils.infinidysk_migration_admission"]

        def first_migration_read():
            events.append("major_read")
            raise OSError("private-secret")

        admission.infinidysk_major_recovery_pending.side_effect = first_migration_read
        users.repair_infinidysk_v2_state.side_effect = lambda *_: events.append(
            "migration_repair"
        ) or (True, None)
        admission.RECOVERY_PENDING_BLOCKER = "Migration recovery requires review."
        admission.INFINIDYSK_MIGRATION_ADMISSION_LOCK = threading.RLock()
        admission._installation_blocked = Mock(return_value=None)
        admission.infinidysk_namespace_recovery_pending = Mock(return_value=False)
        admission.infinidysk_v2_recovery_pending = Mock(
            side_effect=OSError("private-secret")
        )
        definitions(
            "utils/infinidysk_migration_admission.py",
            {"infinidysk_recovery_blocks_service"},
            admission.__dict__,
        )
        process_source = Path(__file__).parents[1] / "utils" / "processes.py"
        handler_class = next(
            node
            for node in ast.parse(process_source.read_text()).body
            if isinstance(node, ast.ClassDef) and node.name == "ProcessHandler"
        )
        start = next(
            node
            for node in handler_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "start_process"
        )
        start_with_admission = next(
            node
            for node in handler_class.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_start_process_with_admission"
        )
        keys = {
            "Customized dashboard": "dumb_frontend",
            "Example Arr": "radarr",
            "Traefik": "traefik",
        }
        from utils.lifecycle_guard import track_start

        method_namespace = {
            "track_start": track_start,
            "CONFIG_MANAGER": SimpleNamespace(
                find_key_for_process=lambda name: (keys.get(name), None)
            ),
        }
        exec(  # noqa: S102
            compile(
                ast.Module(body=[start_with_admission, start], type_ignores=[]),
                str(process_source),
                "exec",
            ),
            method_namespace,
        )
        handler._start_process_with_admission = MethodType(
            method_namespace["_start_process_with_admission"], handler
        )
        handler.start_process = MethodType(method_namespace["start_process"], handler)
        handler._start_process_admitted = Mock(return_value=(True, None))
        handler.logger = ns["logger"]
        root = {
            "api_service": {"enabled": True, "process_name": "Customized API"},
            "frontend": {
                "enabled": True,
                "process_name": "Customized dashboard",
                "command": ["node", "installed.mjs"],
            },
        }
        manager.get = lambda key, default=None: (
            root if key == "dumb" else {"puid": 1001, "pgid": 1001}.get(key, default)
        )

        ns["main"]()

        ns["start_fastapi_process"].assert_called_once_with()
        handler._start_process_admitted.assert_called_once()
        self.assertEqual(
            handler._start_process_admitted.call_args.args[0], "Customized dashboard"
        )
        handler.set_recovery_required.assert_called_once()
        self.assertIn(
            "InfiniDysk migration recovery",
            handler.set_recovery_required.call_args.args[0],
        )
        self.assertEqual(
            events,
            [
                "migration_repair",
                "initialize_controller",
                "major_read",
                "dependencies_recovery",
                "wait",
            ],
        )
        self.assertTrue(ns["initialize_dependencies"].call_args.kwargs["recovery_only"])
        users.create_system_user.assert_not_called()
        controller.start_scheduler.assert_not_called()
        handler.start_auto_restart_monitor.assert_not_called()
        admission.infinidysk_v2_recovery_pending.assert_not_called()
        for name in ("Example Arr", "Traefik"):
            self.assertEqual(
                handler.start_process(name),
                (False, admission.RECOVERY_PENDING_BLOCKER),
            )
        self.assertEqual(handler._start_process_admitted.call_count, 1)
        self.assertNotIn("private-secret", repr(ns["logger"].mock_calls))

    def test_unsafe_migration_metadata_repair_holds_before_first_migration_read(self):
        ns, controller, handler, manager, users, _, _ = self.namespace()
        users.repair_infinidysk_v2_state.return_value = (
            False,
            "Unsafe migration metadata requires review.",
        )
        admission = sys.modules["utils.infinidysk_migration_admission"]
        ns["_start_recovery_control_plane"] = Mock()

        ns["main"]()

        users.repair_infinidysk_v2_state.assert_called_once_with(
            str(Path(manager.file_path).parent), os.geteuid(), os.getegid(), 1001, 1001
        )
        admission.infinidysk_major_recovery_pending.assert_not_called()
        controller.initialize_controller.assert_not_called()
        users.create_system_user.assert_not_called()
        handler.start_auto_restart_monitor.assert_not_called()
        controller.start_scheduler.assert_not_called()
        self.assertTrue(ns["initialize_dependencies"].call_args.kwargs["recovery_only"])
        ns["_start_recovery_control_plane"].assert_called_once()
        self.assertIn("Unsafe migration metadata", controller.boot_error)

    def test_private_repair_only_visits_existing_fixed_state(self):
        ns, _, _, manager, users, _, _ = self.namespace()
        with tempfile.TemporaryDirectory() as root:
            manager.file_path = str(Path(root) / "config.json")
            Path(root, ".dumb-setup").mkdir()
            Path(root, "backup-storage").mkdir()
            Path(root, "some-application").mkdir()
            Path(root, "config.json").write_text("preserve")
            self.assertIsNone(ns["_repair_boot_controller_state"](manager))
            called = [
                Path(call.args[0]).name
                for call in users._repair_private_controller_tree.call_args_list
            ]
            self.assertEqual(called, [".dumb-setup", "backup-storage"])
            self.assertEqual(Path(root, "config.json").read_text(), "preserve")
            users.create_system_user.assert_not_called()

    def test_optional_private_state_failure_keeps_normal_boot_and_checks_installation_state(
        self,
    ):
        for optional in (".dumb-setup", "backup-storage"):
            with self.subTest(optional=optional):
                ns, controller, handler, manager, users, _, _ = self.namespace()
                with tempfile.TemporaryDirectory() as root:
                    manager.file_path = str(Path(root) / "config.json")
                    Path(root, optional).mkdir()
                    Path(root, "installation-backups").mkdir()
                    users._repair_private_controller_tree.side_effect = (
                        lambda path, *_: (
                            (False, "Unsafe optional private state.")
                            if Path(path).name == optional
                            else (True, None)
                        )
                    )
                    users.create_system_user.side_effect = StopBoot
                    with self.assertRaises(StopBoot):
                        ns["main"]()
                    inspected = [
                        Path(call.args[0]).name
                        for call in users._repair_private_controller_tree.call_args_list
                    ]
                    self.assertIn(optional, inspected)
                    self.assertIn("installation-backups", inspected)
                    controller.initialize_controller.assert_called_once()
                    self.assertIsNone(controller.boot_error)
                    self.assertFalse(
                        ns["initialize_dependencies"].call_args.kwargs["recovery_only"]
                    )
                    handler.start_auto_restart_monitor.assert_called_once()
                    self.assertIn(optional, repr(ns["logger"].error.call_args_list))
                    storage_module = sys.modules["utils.backup_storage"]
                    if optional == "backup-storage":
                        storage_module.get_backup_storage.assert_called_once_with(
                            manager
                        )
                        self.assertEqual(
                            storage_module.get_backup_storage.return_value.boot_error,
                            "Unsafe optional private state.",
                        )
                    else:
                        storage_module.get_backup_storage.assert_not_called()
                        self.assertIsNone(
                            storage_module.get_backup_storage.return_value.boot_error
                        )

    def test_unsafe_installation_state_still_holds_all_normal_startup(self):
        ns, controller, handler, manager, users, _, _ = self.namespace()
        with tempfile.TemporaryDirectory() as root:
            manager.file_path = str(Path(root) / "config.json")
            Path(root, ".dumb-setup").mkdir()
            Path(root, "installation-backups").mkdir()
            users._repair_private_controller_tree.return_value = (
                False,
                "Unsafe private controller state.",
            )
            ns["_start_recovery_control_plane"] = Mock()
            ns["main"]()
            controller.initialize_controller.assert_not_called()
            self.assertIn("Unsafe private controller state", controller.boot_error)
            self.assertTrue(
                ns["initialize_dependencies"].call_args.kwargs["recovery_only"]
            )
            users.create_system_user.assert_not_called()
            handler.start_auto_restart_monitor.assert_not_called()
            ns["_start_recovery_control_plane"].assert_called_once()

    def test_relocated_monitor_is_detected_before_private_repair_without_boot_hold(
        self,
    ):
        from utils import security_storage_marker as marker
        from utils import user_management

        ns, _, _, manager, users, _, _ = self.namespace()
        users.PRIVATE_CONTROLLER_CONFIG_ENTRIES = {"notice-preferences"}
        users._repair_private_controller_tree = (
            user_management._repair_private_controller_tree
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(marker, "_relocated", threading.Event()),
        ):
            manager.file_path = str(Path(tmp) / "config.json")
            store = Path(tmp) / "notice-preferences"
            store.mkdir(mode=0o700)
            (store / marker.SECURITY_MARKER).touch(mode=0o600)
            history = store / "history.sqlite3"
            history.write_bytes(b"retained")
            before = history.stat()
            with (
                patch.object(os, "fchown") as chown,
                patch.object(os, "fchmod") as chmod,
            ):
                self.assertIsNone(ns["_repair_boot_controller_state"](manager))
                chown.assert_not_called()
                chmod.assert_not_called()
            self.assertTrue(marker.relocated())
            self.assertEqual(history.stat(), before)

    def test_safe_directory_hardening_does_not_create_a_recovery_hold(self):
        from utils import user_management

        ns, controller, handler, manager, users, _, _ = self.namespace()
        users._repair_private_controller_tree = (
            user_management._repair_private_controller_tree
        )
        with tempfile.TemporaryDirectory() as temporary:
            manager.file_path = str(Path(temporary) / "config.json")
            root = Path(temporary) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            users.create_system_user.side_effect = StopBoot
            with self.assertRaises(StopBoot):
                ns["main"]()
            controller.initialize_controller.assert_called_once()
            self.assertIsNone(controller.boot_error)
            self.assertFalse(
                ns["initialize_dependencies"].call_args.kwargs["recovery_only"]
            )
            handler.start_auto_restart_monitor.assert_called_once()
            self.assertEqual(root.stat().st_mode & 0o7777, 0o700)

    def test_directory_hardening_preserves_a_retained_installation_recovery_hold(self):
        from utils import user_management

        ns, controller, handler, manager, users, _, hold = self.namespace()
        users._repair_private_controller_tree = (
            user_management._repair_private_controller_tree
        )
        with tempfile.TemporaryDirectory() as temporary:
            manager.file_path = str(Path(temporary) / "config.json")
            root = Path(temporary) / "installation-backups"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            record = root / "active.json"
            payload = b'{"job_id":"retained-example"}'
            record.write_bytes(payload)
            record.chmod(0o600)
            hold[0] = "A retained installation operation still needs recovery."
            ns["_start_recovery_control_plane"] = Mock()
            ns["main"]()
            controller.initialize_controller.assert_called_once()
            self.assertTrue(
                ns["initialize_dependencies"].call_args.kwargs["recovery_only"]
            )
            users.create_system_user.assert_not_called()
            handler.start_auto_restart_monitor.assert_not_called()
            ns["_start_recovery_control_plane"].assert_called_once()
            self.assertEqual(root.stat().st_mode & 0o7777, 0o700)
            self.assertEqual(record.read_bytes(), payload)

    def test_unsafe_private_state_latches_hold_without_initializer(self):
        ns, controller, _, _, _, _, _ = self.namespace()
        ns["_repair_boot_controller_state"] = (
            lambda _config: "Controller UID 0 cannot adopt unsafe private state from configured PUID 1001."
        )
        _, hold = ns["_initialize_installation_recovery"](ns["config"], object())
        self.assertIn("unsafe private state", hold)
        self.assertIn("restart DUMB", controller.boot_error)
        controller.initialize_controller.assert_not_called()

    def test_initialization_failure_is_safe_and_blocks_normal_boot(self):
        ns, controller, _, _, _, _, _ = self.namespace()
        controller.initialize_controller.side_effect = OSError(
            "private-password-never-log"
        )
        _, hold = ns["_initialize_installation_recovery"](ns["config"], object())
        self.assertTrue(hold)
        self.assertIn("restart", controller.boot_error)
        self.assertNotIn("private-password-never-log", repr(ns["logger"].mock_calls))

    def test_pending_restore_branches_before_global_migrations_and_workers(self):
        ns, controller, handler, _, users, events, hold = self.namespace()
        hold[0] = "Installation recovery owns managed state."
        ns["_repair_boot_controller_state"] = lambda _: events.append("repair")
        ns["_start_recovery_control_plane"] = Mock(
            side_effect=lambda *_: events.append("recovery_control")
        )
        ns["main"]()
        self.assertEqual(
            events,
            [
                "repair",
                "initialize_controller",
                "dependencies_recovery",
                "recovery_control",
                "wait",
            ],
        )
        users.create_system_user.assert_not_called()
        handler.start_auto_restart_monitor.assert_not_called()
        controller.start_scheduler.assert_not_called()
        self.assertIn("restart DUMB", controller.boot_error)

    def test_completed_restore_handoff_clears_before_normal_boot_decision(self):
        ns, controller, handler, _, users, events, hold = self.namespace()
        hold[0] = "Restart handoff pending."

        def clear():
            events.append("initialize_controller")
            hold[0] = None

        controller.initialize_controller.side_effect = clear
        ns["_repair_boot_controller_state"] = lambda _: events.append("repair")
        users.create_system_user.side_effect = StopBoot
        with self.assertRaises(StopBoot):
            ns["main"]()
        self.assertEqual(
            events[:4],
            ["repair", "initialize_controller", "dependencies_normal", "auto_restart"],
        )
        handler.start_auto_restart_monitor.assert_called_once()
        self.assertIsNone(controller.boot_error)

    def test_external_switch_is_verified_before_normal_startup(self):
        for verified in (False, True):
            with self.subTest(verified=verified):
                ns, controller, handler, manager, _, events, _ = self.namespace()
                for name in (
                    "ensure_metrics_postgres_config",
                    "configure_chaptarr_postgres_runtime",
                    "configure_cleanuparr_postgres_runtime",
                    "_apply_global_port_reservations",
                    "_collect_mount_paths",
                    "_apply_mount_waits",
                    "_apply_prowlarr_waits",
                    "_collect_arr_ping_waits",
                    "_apply_waits_to_service",
                    "_build_plex_wait_entries",
                    "_build_media_wait_entries",
                    "configure_arr_postgres_runtime",
                    "configure_service_postgres_runtime",
                ):
                    ns[name] = Mock(return_value=False)
                ns["_repair_boot_controller_state"] = Mock(return_value=None)
                ns["_start_control_plane_and_preinstall"] = Mock(side_effect=StopBoot)
                ns["_start_recovery_control_plane"] = Mock()
                native = ModuleType("utils.infinidysk_v2_postgres_startup")
                started = frozenset({"PostgreSQL", "InfiniDysk"})

                def recover(*args):
                    events.append("verify")
                    if not verified:
                        raise ValueError("private fixture")
                    return started

                native.resume_external_cutover = Mock(side_effect=recover)
                with patch.dict(sys.modules, {native.__name__: native}):
                    if verified:
                        with self.assertRaises(StopBoot):
                            ns["main"]()
                    else:
                        ns["main"]()
                native.resume_external_cutover.assert_called_once_with(handler, manager)
                if verified:
                    self.assertEqual(events[-2:], ["verify", "scheduler"])
                    self.assertEqual(handler.recovered_provider_processes, started)
                    ns["_start_recovery_control_plane"].assert_not_called()
                else:
                    controller.start_scheduler.assert_not_called()
                    ns["_start_control_plane_and_preinstall"].assert_not_called()
                    self.assertEqual(events[-2:], ["verify", "wait"])
                    reason = ns["_start_recovery_control_plane"].call_args.args[2]
                    self.assertIn("retry verification", reason)
                    self.assertNotIn("private fixture", reason)

    def test_recovery_uses_installed_frontend_and_never_applies_saved_selectors(self):
        ns, _, handler, manager, _, _, _ = self.namespace()
        frontend = {
            "enabled": True,
            "process_name": "DUMB Frontend",
            "config_dir": "/installed",
            "command": ["node", ".output/server/index.mjs"],
            "branch_enabled": True,
            "commit_sha": "a" * 40,
            "env": {"PORT": "3005"},
        }
        root = {
            "api_service": {"enabled": True, "process_name": "DUMB API"},
            "frontend": frontend,
        }
        before = copy.deepcopy(root)
        manager.get = lambda key, default=None: root if key == "dumb" else default
        ns["_start_recovery_control_plane"](
            handler, manager, "Recovery; restart required."
        )
        ns["start_fastapi_process"].assert_called_once_with()
        handler.register_external_process.assert_called_once_with(
            "DUMB API", os.getpid()
        )
        handler.start_process.assert_called_once_with(
            "DUMB Frontend",
            config_dir="/installed",
            command=frontend["command"],
            suppress_logging=False,
            env=frontend["env"],
        )
        self.assertEqual(handler.setup_tracker, {"DUMB Frontend"})
        self.assertEqual(root, before)
        handler.set_startup_expected_services.assert_called_once_with(
            ["DUMB API", "DUMB Frontend"]
        )
        self.assertIn(
            "Installation recovery", handler.set_recovery_required.call_args.args[0]
        )

    def test_recovery_status_is_terminal_without_completing_normal_startup(self):
        source = Path(__file__).parents[1] / "utils" / "processes.py"
        tree = ast.parse(source.read_text())
        handler_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "ProcessHandler"
        )
        method = next(
            node
            for node in handler_class.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "set_recovery_required"
        )
        namespace = {"time": time}
        exec(  # noqa: S102
            compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"),
            namespace,
        )
        event = threading.Event()
        event.set()
        handler = SimpleNamespace(
            startup_lock=threading.RLock(),
            startup_complete_event=event,
            _write_startup_state=Mock(),
            get_startup_status=Mock(
                return_value={"phase": "recovery_required", "terminal": True}
            ),
        )
        result = namespace["set_recovery_required"](
            handler, {"Installation recovery": "Restart required."}
        )
        self.assertFalse(event.is_set())
        self.assertEqual(handler.startup_phase, "recovery_required")
        self.assertEqual(
            handler.startup_failures, {"Installation recovery": "Restart required."}
        )
        self.assertGreater(handler.startup_completed_at, 0)
        self.assertTrue(result["terminal"])
        handler._write_startup_state.assert_called_once()
        namespace["set_recovery_required"](
            handler, {}, maintenance_kind="infinidysk_prepared"
        )
        self.assertEqual("infinidysk_prepared", handler.startup_maintenance_kind)
        self.assertFalse(event.is_set())
        namespace["set_recovery_required"](handler, {}, maintenance_kind="unrecognized")
        self.assertIsNone(handler.startup_maintenance_kind)

    def test_metrics_snapshot_and_write_share_one_persistence_reservation(self):
        source = Path(__file__).parents[1] / "main.py"
        tree = ast.parse(source.read_text())
        worker = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and node.name == "metrics_history_worker"
        )
        for allowed in (True, False):
            with self.subTest(admitted=allowed):
                events = []

                @contextmanager
                def reserve(label):
                    self.assertEqual(label, "Metrics history persistence")
                    events.append("enter")
                    yield allowed
                    events.append("exit")

                collector = SimpleNamespace(
                    snapshot=lambda **_: events.append("snapshot") or {"sample": 1}
                )
                history = SimpleNamespace(write=lambda value: events.append("write"))
                dependencies = ModuleType("utils.dependencies")
                dependencies.get_metrics_collector = lambda: collector
                dependencies.get_metrics_history_manager = lambda: history
                backup = ModuleType("utils.installation_backup")
                backup.installation_persistence_work = reserve
                namespace = {
                    "config": SimpleNamespace(
                        config={"dumb": {"metrics": {"history_enabled": True}}}
                    ),
                    "logger": Mock(),
                    "time": SimpleNamespace(sleep=Mock(side_effect=StopBoot)),
                }
                exec(  # noqa: S102
                    compile(
                        ast.Module(body=[worker], type_ignores=[]), str(source), "exec"
                    ),
                    namespace,
                )
                with patch.dict(
                    sys.modules,
                    {
                        "utils.dependencies": dependencies,
                        "utils.installation_backup": backup,
                    },
                ):
                    with self.assertRaises(StopBoot):
                        namespace["metrics_history_worker"]()
                self.assertEqual(
                    events,
                    (
                        ["enter", "snapshot", "write", "exit"]
                        if allowed
                        else ["enter", "exit"]
                    ),
                )

    def test_missing_frontend_stays_unavailable_without_installing(self):
        ns, _, handler, manager, _, _, _ = self.namespace()
        manager.get = lambda *_: {
            "api_service": {"enabled": True},
            "frontend": {"enabled": True},
        }
        ns["frontend_entrypoint_exists"].return_value = False
        ns["_start_recovery_control_plane"](handler, manager, "Recovery hold.")
        handler.start_process.assert_not_called()
        failures = handler.set_recovery_required.call_args.args[0]
        self.assertIn("artifacts are missing", failures["DUMB Frontend"])
        self.assertEqual(handler.setup_tracker, set())

    def test_consumer_waits_and_disabled_control_services_never_start(self):
        ns, _, handler, manager, _, _, _ = self.namespace()
        manager.get = lambda *_: {
            "api_service": {"enabled": False},
            "frontend": {"enabled": True, "wait_for_mounts": ["/consumer"]},
        }
        ns["_start_recovery_control_plane"](handler, manager, "Recovery hold.")
        ns["start_fastapi_process"].assert_not_called()
        handler.start_process.assert_not_called()
        failures = handler.set_recovery_required.call_args.args[0]
        self.assertIn("disabled", failures["DUMB API"])
        self.assertIn("consumer readiness dependencies", failures["DUMB Frontend"])


class RecoveryHealthTests(unittest.TestCase):
    def check(self, running, expected, failures=None):
        verify = Mock(return_value=[])
        namespace = definitions(
            "healthcheck.py",
            {"main"},
            {
                "sys": sys,
                "load_startup_state": lambda: {
                    "phase": "recovery_required",
                    "expected_services": expected,
                    "failures": failures
                    or {"Installation recovery": "Restart required."},
                },
                "load_running_processes": lambda _: running,
                "verify_processes": verify,
            },
        )
        with (
            self.assertRaises(SystemExit) as stopped,
            patch("builtins.print") as output,
        ):
            namespace["main"]()
        return stopped.exception.code, verify, output

    def test_healthy_recovery_checks_only_actual_expected_control_processes(self):
        code, verify, output = self.check(
            {"API": 11, "Frontend": 12, "stale-consumer": 13}, ["API", "Frontend"]
        )
        self.assertEqual(code, 0)
        verify.assert_called_once_with({"API": 11, "Frontend": 12})
        self.assertIn(
            "normal services await recovery and restart", str(output.call_args)
        )

    def test_missing_control_process_is_unhealthy(self):
        code, _, _ = self.check({"API": 11}, ["API", "Frontend"])
        self.assertEqual(code, 1)

    def test_disabled_or_unavailable_control_plane_is_not_reported_healthy(self):
        code, _, _ = self.check(
            {"API": 11},
            ["API"],
            {"Installation recovery": "Hold", "Frontend": "Disabled frontend."},
        )
        self.assertEqual(code, 1)
        code, _, _ = self.check({}, [])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
