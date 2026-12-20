import asyncio
import threading
import types
import unittest
from unittest.mock import patch

from api.routers import metrics as metrics_router


class MetricsRouterConcurrencyTests(unittest.TestCase):
    def test_metrics_snapshot_collection_does_not_block_the_event_loop(self):
        release_snapshot = threading.Event()
        payload = {"timestamp": 1.0, "system": {"cpu_percent": 12.5}}

        class Collector:
            def snapshot(self):
                release_snapshot.wait()
                return payload

        async def verify_responsiveness():
            request = asyncio.create_task(
                metrics_router.get_metrics_snapshot(Collector(), None)
            )
            heartbeat = asyncio.create_task(asyncio.sleep(0.02))
            await heartbeat
            responsive = not release_snapshot.is_set()
            release_snapshot.set()
            return responsive, await request

        release_timer = threading.Timer(5, release_snapshot.set)
        release_timer.start()
        try:
            responsive, response = asyncio.run(verify_responsiveness())
        finally:
            release_snapshot.set()
            release_timer.cancel()

        self.assertTrue(responsive)
        self.assertEqual(response, payload)

    def test_database_health_collection_does_not_block_the_event_loop(self):
        release_snapshot = threading.Event()
        payload = {"services": [{"name": "postgres", "healthy": True}]}

        class DatabaseHealth:
            def snapshot(self, *_args, **_kwargs):
                release_snapshot.wait()
                return payload

        collector = types.SimpleNamespace(database_health=DatabaseHealth())

        async def verify_responsiveness():
            request = asyncio.create_task(
                metrics_router.get_database_health(
                    refresh=False,
                    process_name=None,
                    collector=collector,
                    current_user=None,
                )
            )
            heartbeat = asyncio.create_task(asyncio.sleep(0.02))
            await heartbeat
            responsive = not release_snapshot.is_set()
            release_snapshot.set()
            return responsive, await request

        release_timer = threading.Timer(5, release_snapshot.set)
        release_timer.start()
        try:
            with patch.object(metrics_router, "CONFIG_MANAGER") as config_manager:
                config_manager.config = {}
                responsive, response = asyncio.run(verify_responsiveness())
        finally:
            release_snapshot.set()
            release_timer.cancel()

        self.assertTrue(responsive)
        self.assertEqual(response, payload)


if __name__ == "__main__":
    unittest.main()
