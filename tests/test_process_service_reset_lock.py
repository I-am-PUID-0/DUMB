"""Concurrency coverage for service reset schedule rollback."""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from api.routers import process as process_router
from utils.config_write_lock import CONFIGURATION_WRITE_LOCK
from utils.service_reset import ServiceResetError


class ProcessServiceResetScheduleLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_reset_restores_schedule_before_waiting_config_write(self):
        manager = SimpleNamespace(config={"sonarr": {"auto_update_interval": 15}})
        process_handler = mock.Mock()
        updater = mock.Mock()
        updater.cancel_service_schedules.return_value = {"old_schedule": True}
        stop_entered = threading.Event()
        release_stop = threading.Event()
        writer_entered = threading.Event()
        writer_finished = threading.Event()
        restored_values = []

        def restore_schedules(_process_name, _snapshot):
            restored_values.append(manager.config["sonarr"]["auto_update_interval"])

        updater.reschedule_service_schedules.side_effect = restore_schedules

        def fail_after_schedule_cancel(
            _manager,
            _handler,
            _process_name,
            _action,
            _confirmation,
            *,
            before_stop,
            **_kwargs,
        ):
            before_stop()
            stop_entered.set()
            if not release_stop.wait(timeout=5):
                raise AssertionError("reset test did not release its stop barrier")
            raise ServiceResetError("synthetic stop failure")

        preview = {
            "action": "reset",
            "confirmation": "Sonarr",
            "preview_token": "fixture-token",
        }
        request = process_router.ServiceResetRequest(
            process_name="Sonarr",
            action="reset",
            confirmation="Sonarr",
            preview_token="fixture-token",
        )
        logger = mock.Mock()

        def write_config():
            writer_entered.set()
            with CONFIGURATION_WRITE_LOCK:
                manager.config["sonarr"]["auto_update_interval"] = 60
            writer_finished.set()

        async def run_reset():
            return await process_router.reset_or_remove_service(
                request,
                process_handler=process_handler,
                updater=updater,
                logger=logger,
                current_user="fixture-user",
            )

        def run_admitted(_process_name, _action, operation):
            return operation()

        with (
            mock.patch.object(process_router, "CONFIG_MANAGER", manager),
            mock.patch.object(
                process_router, "build_service_reset_preview", return_value=preview
            ),
            mock.patch.object(
                process_router, "service_reset_preview_token_matches", return_value=True
            ),
            mock.patch.object(process_router, "get_jwt_secret", return_value="secret"),
            mock.patch.object(
                process_router,
                "execute_service_reset",
                side_effect=fail_after_schedule_cancel,
            ),
            mock.patch.object(
                process_router,
                "_run_migration_lifecycle_admitted",
                side_effect=run_admitted,
            ),
        ):
            reset_task = asyncio.create_task(run_reset())
            self.assertTrue(await asyncio.to_thread(stop_entered.wait, 3))
            writer_task = asyncio.create_task(asyncio.to_thread(write_config))
            self.assertTrue(await asyncio.to_thread(writer_entered.wait, 3))
            self.assertFalse(writer_finished.is_set())

            release_stop.set()
            with self.assertRaises(process_router.HTTPException) as raised:
                await reset_task
            await writer_task

        self.assertEqual(400, raised.exception.status_code)
        updater.cancel_service_schedules.assert_called_once_with("Sonarr")
        updater.reschedule_service_schedules.assert_called_once_with(
            "Sonarr", {"old_schedule": True}
        )
        self.assertEqual([15], restored_values)
        self.assertEqual(60, manager.config["sonarr"]["auto_update_interval"])
        self.assertTrue(writer_finished.is_set())


if __name__ == "__main__":
    unittest.main()
