"""A reset must see start-service setup/update work before process spawn."""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api.routers import process
from utils import metrics_postgres
from utils.processes import ProcessHandler
from utils.service_lifecycle import ServiceLifecycleBusy


class ServiceStartAdmissionTests(unittest.TestCase):
    @staticmethod
    def _handler():
        handler = object.__new__(ProcessHandler)
        handler._service_lifecycle_lock = threading.Lock()
        handler._service_start_inflight = 0
        handler._service_reset_in_progress = False
        handler._thread_state = threading.local()
        handler.setup_tracker = set()
        return handler

    def test_reset_refuses_while_start_service_is_still_doing_setup(self):
        handler = self._handler()
        handler.setup_tracker = {"Example"}

        manager = SimpleNamespace(
            config={
                "example": {
                    "enabled": False,
                    "process_name": "Example",
                    "command": [],
                    "env": {},
                    "auto_update": False,
                }
            },
            find_key_for_process=lambda _process_name: ("example", None),
            save_config=Mock(),
        )
        updater = SimpleNamespace(auto_update=Mock(return_value=(object(), None)))
        setup_entered = threading.Event()
        release_setup = threading.Event()
        response = []
        errors = []

        def block_setup(*_args):
            setup_entered.set()
            if not release_setup.wait(timeout=5):
                raise AssertionError("setup was not released")
            return True, None

        async def invoke_start():
            return await process.start_service(
                process.ServiceRequest(process_name="Example"),
                process_handler=handler,
                updater=updater,
                logger=Mock(),
                current_user="test",
            )

        def run_start():
            try:
                response.append(asyncio.run(invoke_start()))
            except BaseException as error:
                errors.append(error)

        with (
            patch.object(process, "CONFIG_MANAGER", manager),
            patch.object(process, "setup_project", side_effect=block_setup),
            patch.object(process, "record_diagnostic_event"),
            patch.object(process, "_reconcile_cleanuparr_connections"),
        ):
            start_worker = threading.Thread(target=run_start, name="start-service")
            start_worker.start()
            try:
                self.assertTrue(setup_entered.wait(timeout=3))
                with self.assertRaisesRegex(ServiceLifecycleBusy, "still starting"):
                    with handler.service_reset_guard(
                        "Example", require_siblings_stopped=False
                    ):
                        self.fail("reset guard entered while start-service setup ran")
            finally:
                release_setup.set()
                start_worker.join(timeout=5)

        self.assertFalse(start_worker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(
            {
                "status": "Service started successfully",
                "process_name": "Example",
            },
            response[0],
        )
        self.assertEqual(0, handler._service_start_inflight)
        updater.auto_update.assert_called_once_with(
            "Example", enable_update=False, force_update_check=True
        )

    def test_reset_refuses_while_onboarding_setup_is_inflight(self):
        handler = self._handler()
        setup_entered = threading.Event()
        release_setup = threading.Event()
        responses = []
        errors = []

        def block_setup(*_args):
            setup_entered.set()
            if not release_setup.wait(timeout=10):
                raise AssertionError("onboarding setup was not released")
            return True, None

        def simulate_startup(*_args):
            success, error = process.setup_project(handler, "Example")
            if not success:
                raise AssertionError(error)
            return {"status": "Onboarding complete"}

        async def invoke_startup():
            return await process.start_core_services(
                process.UnifiedStartRequest(core_services=[], optional_services=[]),
                process_handler=handler,
                updater=Mock(),
                api_state=Mock(),
                logger=Mock(),
                current_user="test",
            )

        def run_startup():
            try:
                responses.append(asyncio.run(invoke_startup()))
            except BaseException as error:
                errors.append(error)

        with (
            patch.object(process, "setup_project", side_effect=block_setup),
            patch.object(process, "_run_startup", side_effect=simulate_startup),
        ):
            startup_worker = threading.Thread(target=run_startup, name="onboarding")
            startup_worker.start()
            try:
                self.assertTrue(setup_entered.wait(timeout=5))
                with self.assertRaisesRegex(ServiceLifecycleBusy, "still starting"):
                    with handler.service_reset_guard(
                        "Example", require_siblings_stopped=False
                    ):
                        self.fail("reset guard entered during onboarding setup")
            finally:
                release_setup.set()
                startup_worker.join(timeout=10)

        self.assertFalse(startup_worker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual([{"status": "Onboarding complete"}], responses)
        self.assertEqual(0, handler._service_start_inflight)

    def test_reset_refuses_while_restart_auto_update_is_inflight(self):
        from contextlib import nullcontext

        handler = self._handler()
        handler.stop_process = Mock(return_value=None)
        update_entered = threading.Event()
        release_update = threading.Event()
        responses = []
        errors = []
        manager = SimpleNamespace(
            config={
                "example": {
                    "enabled": True,
                    "process_name": "Example",
                    "command": [],
                    "env": {},
                    "auto_update": False,
                }
            },
            find_key_for_process=lambda _process_name: ("example", None),
            get_instance=Mock(),
            save_config=Mock(),
        )
        updater = SimpleNamespace()

        def block_update(*_args, **_kwargs):
            update_entered.set()
            if not release_update.wait(timeout=10):
                raise AssertionError("restart update was not released")
            return object(), None

        updater.auto_update = Mock(side_effect=block_update)
        api_state = SimpleNamespace(get_status=lambda _name: "running")
        media_protection = SimpleNamespace(
            begin_planned=lambda *_args: {"status": "ready", "token": "test"},
            complete_planned=Mock(),
        )

        async def invoke_restart():
            return await process.restart_service(
                process.ServiceRequest(process_name="Example"),
                process_handler=handler,
                updater=updater,
                logger=Mock(),
                api_state=api_state,
                current_user="test",
                media_protection=media_protection,
            )

        def run_restart():
            try:
                responses.append(asyncio.run(invoke_restart()))
            except BaseException as error:
                errors.append(error)

        with (
            patch.object(process, "CONFIG_MANAGER", manager),
            patch.object(
                process, "startup_attempt_scope", side_effect=lambda *_: nullcontext()
            ),
            patch.object(
                process,
                "_run_migration_lifecycle_admitted",
                side_effect=lambda *_args: _args[-1](),
            ),
            patch.object(process, "_reconcile_cleanuparr_connections"),
            patch.object(process, "record_diagnostic_event"),
        ):
            restart_worker = threading.Thread(
                target=run_restart, name="restart-service"
            )
            restart_worker.start()
            try:
                self.assertTrue(update_entered.wait(timeout=5))
                with self.assertRaisesRegex(ServiceLifecycleBusy, "still starting"):
                    with handler.service_reset_guard(
                        "Example", require_siblings_stopped=False
                    ):
                        self.fail("reset guard entered while restart update ran")
            finally:
                release_update.set()
                restart_worker.join(timeout=10)

        self.assertFalse(restart_worker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual("Service restarted successfully", responses[0]["status"])
        self.assertEqual(0, handler._service_start_inflight)

    def test_reset_refuses_while_metrics_activation_is_in_setup(self):
        handler = self._handler()
        handler.setup_tracker_lock = threading.Lock()
        setup_entered = threading.Event()
        release_setup = threading.Event()
        results = []
        errors = []
        manager = SimpleNamespace(
            config={
                "dumb": {
                    "metrics": {
                        "storage": {
                            "provider": "postgresql",
                            "postgresql": {"database": "dumb_metrics"},
                        }
                    }
                },
                "postgres": {
                    "enabled": False,
                    "process_name": "PostgreSQL",
                    "databases": [],
                },
            },
            save_config=Mock(),
        )
        api_state = SimpleNamespace(get_status=lambda _name: "stopped")
        history_manager = SimpleNamespace(
            activate_postgresql=Mock(return_value={"synced_samples": 0})
        )

        def block_setup(*_args):
            setup_entered.set()
            if not release_setup.wait(timeout=10):
                raise AssertionError("metrics PostgreSQL setup was not released")
            return True, None

        def activate():
            try:
                results.append(
                    metrics_postgres.activate_metrics_postgresql(
                        manager,
                        handler,
                        api_state,
                        history_manager,
                        Mock(),
                    )
                )
            except BaseException as error:
                errors.append(error)

        with patch.object(metrics_postgres, "setup_project", side_effect=block_setup):
            worker = threading.Thread(target=activate, name="metrics-activation")
            worker.start()
            try:
                self.assertTrue(setup_entered.wait(timeout=5))
                with self.assertRaisesRegex(ServiceLifecycleBusy, "still starting"):
                    with handler.service_reset_guard(
                        "PostgreSQL", require_siblings_stopped=False
                    ):
                        self.fail("reset entered while metrics setup was in flight")
            finally:
                release_setup.set()
                worker.join(timeout=10)

        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual("active", results[0]["status"])
        self.assertEqual(0, handler._service_start_inflight)
        history_manager.activate_postgresql.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
