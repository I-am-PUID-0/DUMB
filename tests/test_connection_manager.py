import asyncio
import unittest

from starlette.websockets import WebSocketState

from api.connection_manager import ConnectionManager


class _FakeWebSocket:
    def __init__(self, send_error=None, send_delay=0, send_gate=None):
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.send_error = send_error
        self.send_delay = send_delay
        self.send_gate = send_gate
        self.messages = []
        self.send_loop = None
        self.sent = asyncio.Event()
        self.send_started = asyncio.Event()
        self.active_sends = 0
        self.max_active_sends = 0

    async def accept(self):
        return None

    async def close(self):
        self.application_state = WebSocketState.DISCONNECTED

    async def send_text(self, message):
        self.send_loop = asyncio.get_running_loop()
        self.active_sends += 1
        self.max_active_sends = max(self.max_active_sends, self.active_sends)
        try:
            self.send_started.set()
            if self.send_gate:
                await self.send_gate.wait()
            if self.send_delay:
                await asyncio.sleep(self.send_delay)
            if self.send_error:
                raise self.send_error
            self.messages.append(message)
            self.sent.set()
        finally:
            self.active_sends -= 1


class ConnectionManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_metrics_consumer_receives_only_latest_pending_sample(self):
        manager = ConnectionManager()
        socket = _FakeWebSocket()
        await manager.connect(socket)
        for n in range(100):
            manager.schedule_broadcast(str(n), latest_only=True)
        await asyncio.wait_for(socket.sent.wait(), 2)
        self.assertEqual(socket.messages, ["99"])
        await manager.shutdown()

    async def test_slow_consumer_keeps_only_recent_logs_and_stops_cleanly(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket()
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def slow_send(message):
            started.set()
            await release.wait()
            websocket.messages.append(message)
            if message == "299":
                finished.set()

        websocket.send_text = slow_send
        self.assertFalse(manager.schedule_broadcast("no listeners"))
        await manager.connect(websocket)
        manager.schedule_broadcast("first")
        await asyncio.wait_for(started.wait(), 2)
        for index in range(300):
            manager.schedule_broadcast(str(index))
        self.assertEqual(manager.dropped_broadcasts, 172)
        release.set()
        await asyncio.wait_for(finished.wait(), 5)
        self.assertEqual(
            websocket.messages, ["first"] + list(map(str, range(172, 300)))
        )
        started.clear()
        release.clear()
        manager.schedule_broadcast("blocked")
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(manager.shutdown(), 2)
        self.assertFalse(manager.schedule_broadcast("late"))
        self.assertNotIn("blocked", websocket.messages)

    async def test_blocked_listener_does_not_delay_healthy_listener(self):
        manager = ConnectionManager()
        slow = _FakeWebSocket(send_delay=60)
        fast = _FakeWebSocket()
        await manager.connect(slow)
        await manager.connect(fast)
        try:
            for message in ("one", "two"):
                fast.sent.clear()
                manager.schedule_broadcast(message)
                await asyncio.wait_for(fast.sent.wait(), 2)
            self.assertEqual(fast.messages, ["one", "two"])
            self.assertFalse(slow.messages)
        finally:
            await manager.shutdown()

    async def test_threaded_broadcast_runs_on_websocket_owner_loop(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket()
        await manager.connect(websocket)
        owner_loop = asyncio.get_running_loop()

        scheduled = await asyncio.to_thread(manager.schedule_broadcast, "hello")
        await asyncio.wait_for(websocket.sent.wait(), timeout=1)

        self.assertTrue(scheduled)
        self.assertIs(websocket.send_loop, owner_loop)
        self.assertEqual(websocket.messages, ["hello"])

    async def test_slow_websocket_drops_oldest_broadcasts_when_queue_is_full(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket(send_gate=asyncio.Event())
        await manager.connect(websocket)
        self.addAsyncCleanup(manager.shutdown)

        manager.schedule_broadcast("in-flight")
        await asyncio.wait_for(websocket.send_started.wait(), timeout=1)

        for index in range(130):
            manager.schedule_broadcast(f"log-{index}")

        websocket.send_gate.set()

        async def wait_for_last_message():
            while "log-129" not in websocket.messages:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_last_message(), timeout=1)
        await asyncio.sleep(0.05)

        self.assertEqual(
            websocket.messages,
            ["in-flight"] + [f"log-{index}" for index in range(2, 130)],
        )
        self.assertEqual(manager.dropped_broadcasts, 2)

    async def test_logs_are_not_queued_without_active_websockets(self):
        manager = ConnectionManager()
        self.assertFalse(manager.schedule_broadcast("without active connections"))

        websocket = _FakeWebSocket()
        await manager.connect(websocket)
        await manager.disconnect(websocket)

        scheduled = manager.schedule_broadcast("ignored")

        self.assertFalse(scheduled)
        self.assertEqual(manager._pending, {})
        self.assertEqual(manager._workers, {})

    async def test_shutdown_ignores_a_delayed_broadcast_worker_start(self):
        manager = ConnectionManager()
        await manager.connect(_FakeWebSocket())
        await manager.shutdown()

        manager._start_drain()

        self.assertEqual(manager._workers, {})

    async def test_shutdown_drops_queued_broadcast_and_rejects_late_schedule(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket(send_gate=asyncio.Event())
        await manager.connect(websocket)
        self.assertTrue(manager.schedule_broadcast("blocked"))
        await asyncio.wait_for(websocket.send_started.wait(), timeout=1)

        await manager.shutdown()

        self.assertNotIn("blocked", websocket.messages)
        self.assertFalse(manager.schedule_broadcast("late"))

    async def test_broadcast_prunes_disconnected_websocket(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket()
        await manager.connect(websocket)
        websocket.client_state = WebSocketState.DISCONNECTED

        await manager.broadcast("ignored")

        self.assertEqual(websocket.messages, [])
        self.assertNotIn(websocket, manager.active_connections)

    async def test_broadcast_prunes_websocket_after_transport_error(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket(send_error=BrokenPipeError())
        await manager.connect(websocket)

        await manager.broadcast("ignored")

        self.assertNotIn(websocket, manager.active_connections)

    async def test_direct_send_prunes_websocket_after_transport_error(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket(send_error=BrokenPipeError())
        await manager.connect(websocket)

        sent = await manager.send(websocket, "ignored")

        self.assertFalse(sent)
        self.assertNotIn(websocket, manager.active_connections)

    async def test_direct_and_broadcast_sends_are_serialized_per_connection(self):
        manager = ConnectionManager()
        websocket = _FakeWebSocket(send_delay=0.01)
        await manager.connect(websocket)

        await asyncio.gather(
            manager.send(websocket, "direct"),
            manager.broadcast("broadcast"),
        )

        self.assertEqual(websocket.max_active_sends, 1)
        self.assertCountEqual(websocket.messages, ["direct", "broadcast"])


if __name__ == "__main__":
    unittest.main()
