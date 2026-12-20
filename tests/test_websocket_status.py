import asyncio
import threading
import unittest

from api.routers import websocket_status as websocket_status_router


class WebSocketStatusConcurrencyTests(unittest.TestCase):
    def test_running_process_snapshot_does_not_block_the_event_loop(self):
        release_snapshot = threading.Event()
        calls = []

        def held_snapshot():
            calls.append(True)
            release_snapshot.wait()
            return []

        class FakeWebSocket:
            query_params = {}

        class FakeStatusManager:
            async def connect(self, _websocket):
                return None

            async def send(self, _websocket, _payload):
                return False

            async def disconnect(self, _websocket):
                return None

        async def verify_responsiveness():
            request = asyncio.create_task(
                websocket_status_router.websocket_status(
                    FakeWebSocket(),
                    type(
                        "FakeApiState",
                        (),
                        {"get_running_processes": staticmethod(held_snapshot)},
                    )(),
                    FakeStatusManager(),
                    "test-user",
                )
            )
            await asyncio.sleep(0.02)
            responsive = not release_snapshot.is_set()
            release_snapshot.set()
            await request
            return responsive

        release_timer = threading.Timer(1, release_snapshot.set)
        release_timer.start()
        try:
            responsive = asyncio.run(verify_responsiveness())
        finally:
            release_snapshot.set()
            release_timer.cancel()

        self.assertTrue(responsive)
        self.assertEqual(calls, [True])

    def test_health_snapshot_does_not_block_the_event_loop(self):
        release_snapshot = threading.Event()
        observed_health_options = []

        def held_snapshot(*, include_health):
            observed_health_options.append(include_health)
            release_snapshot.wait()
            return []

        class FakeWebSocket:
            query_params = {"health": "true"}

        class FakeStatusManager:
            async def connect(self, _websocket):
                return None

            async def send(self, _websocket, _payload):
                return False

            async def disconnect(self, _websocket):
                return None

        async def verify_responsiveness():
            request = asyncio.create_task(
                websocket_status_router.websocket_status(
                    FakeWebSocket(),
                    type(
                        "FakeApiState",
                        (),
                        {"get_running_status_snapshot": staticmethod(held_snapshot)},
                    )(),
                    FakeStatusManager(),
                    "test-user",
                )
            )
            await asyncio.sleep(0.02)
            responsive = not release_snapshot.is_set()
            release_snapshot.set()
            await request
            return responsive

        release_timer = threading.Timer(2, release_snapshot.set)
        release_timer.start()
        try:
            responsive = asyncio.run(verify_responsiveness())
        finally:
            release_snapshot.set()
            release_timer.cancel()

        self.assertTrue(responsive)
        self.assertEqual(observed_health_options, [True])


if __name__ == "__main__":
    unittest.main()
