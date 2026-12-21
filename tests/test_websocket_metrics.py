import asyncio
import json
import threading
import unittest
from unittest.mock import AsyncMock, patch

from starlette.websockets import WebSocketDisconnect

from api.routers import websocket_metrics as websocket_metrics_router


class WebSocketMetricsConcurrencyTests(unittest.TestCase):
    def test_bootstrap_snapshot_does_not_block_the_event_loop(self):
        release_snapshot = threading.Event()
        snapshot_entered = threading.Event()

        def held_snapshot():
            snapshot_entered.set()
            release_snapshot.wait()
            return {"system": {"cpu_percent": 7.0}}

        class FakeWebSocket:
            query_params = {"bootstrap": "true"}

            async def receive_text(self):
                raise WebSocketDisconnect()

        class FakeHistoryManager:
            def read(self, **_kwargs):
                return [], False

        class FakeMetricsManager:
            def __init__(self):
                self.sent = []

            async def connect(self, _websocket):
                return None

            async def send(self, _websocket, payload):
                self.sent.append(payload)
                return True

            async def disconnect(self, _websocket):
                return None

        async def verify_responsiveness(manager):
            request = asyncio.create_task(
                websocket_metrics_router.websocket_metrics(
                    FakeWebSocket(),
                    type(
                        "FakeCollector", (), {"snapshot": staticmethod(held_snapshot)}
                    )(),
                    FakeHistoryManager(),
                    manager,
                    "test-user",
                )
            )
            entered = await asyncio.to_thread(snapshot_entered.wait, 1)
            await asyncio.sleep(0.02)
            responsive = not release_snapshot.is_set()
            release_snapshot.set()
            await request
            return entered, responsive

        manager = FakeMetricsManager()
        release_timer = threading.Timer(2, release_snapshot.set)
        release_timer.start()
        try:
            with (
                patch.object(websocket_metrics_router, "_latest_snapshot", None),
                patch.object(
                    websocket_metrics_router, "_ensure_publisher", new=AsyncMock()
                ),
                patch.object(
                    websocket_metrics_router,
                    "prepare_history_series",
                    return_value=([], [], False, {}, 60),
                ),
            ):
                entered, responsive = asyncio.run(verify_responsiveness(manager))
        finally:
            release_snapshot.set()
            release_timer.cancel()

        self.assertTrue(entered)
        self.assertTrue(responsive)
        self.assertEqual(len(manager.sent), 1)
        self.assertEqual(
            json.loads(manager.sent[0])["snapshot"],
            {"system": {"cpu_percent": 7.0}},
        )


if __name__ == "__main__":
    unittest.main()
