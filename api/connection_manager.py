import asyncio
from collections import deque
from threading import Lock
from typing import Dict, Set
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState


class ConnectionManager:
    def __init__(self):
        self.active_connections: Set[WebSocket] = set()
        self.lock = asyncio.Lock()
        self.broadcast_lock = asyncio.Lock()
        self.send_locks: Dict[WebSocket, asyncio.Lock] = {}
        self.event_loop = None
        self._pending = {}
        self._pending_lock = Lock()
        self._drain_scheduled = False
        self._workers = {}
        self.dropped_broadcasts = 0

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        async with self.lock:
            self.active_connections.add(websocket)
            self.send_locks[websocket] = asyncio.Lock()
            with self._pending_lock:
                self.event_loop = asyncio.get_running_loop()
                self._pending[websocket] = deque(maxlen=128)

    async def disconnect(self, websocket: WebSocket):
        async with self.lock:
            self.active_connections.discard(websocket)
            self.send_locks.pop(websocket, None)
            with self._pending_lock:
                self._pending.pop(websocket, None)
                worker = self._workers.pop(websocket, None)
                if not self.active_connections:
                    self.event_loop = None
        if worker is not None and worker is not asyncio.current_task():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def send(self, websocket: WebSocket, message: str) -> bool:
        async with self.lock:
            send_lock = self.send_locks.get(websocket)
        if send_lock is None:
            return False

        async with send_lock:
            sent = await self._safe_send(websocket, message)
        if not sent:
            await self.disconnect(websocket)
        return sent

    async def broadcast(self, message: str):
        async with self.broadcast_lock:
            async with self.lock:
                connections = list(self.active_connections)
            if not connections:
                return
            tasks = [
                asyncio.create_task(self.send(conn, message)) for conn in connections
            ]
            await asyncio.gather(*tasks)

    def schedule_broadcast(self, message: str, *, latest_only=False) -> bool:
        # Bound the producer side too: one callback per log line can overwhelm
        # the event loop before a consumer-side queue even sees the messages.
        with self._pending_lock:
            loop = self.event_loop
            if loop is None or loop.is_closed():
                return False
            if not self._drain_scheduled and len(self._workers) < len(self._pending):
                try:
                    loop.call_soon_threadsafe(self._start_drain)
                except RuntimeError:
                    return False
                self._drain_scheduled = True
            for queue in self._pending.values():
                if latest_only:
                    queue.clear()
                if len(queue) == queue.maxlen:
                    self.dropped_broadcasts += 1
                queue.append(message)
            return True

    def _start_drain(self):
        with self._pending_lock:
            self._drain_scheduled = False
            for socket, queue in self._pending.items():
                if queue and socket not in self._workers:
                    self._workers[socket] = asyncio.create_task(
                        self._drain(socket, queue)
                    )

    async def _timed_send(self, socket, message):
        async with asyncio.timeout(10):
            return await self.send(socket, message)

    async def _drain(self, socket, queue):
        while True:
            with self._pending_lock:
                if self._pending.get(socket) is not queue:
                    return
                if not queue:
                    self._workers.pop(socket, None)
                    return
                message = queue.popleft()
            try:
                if not await self._timed_send(socket, message):
                    return
            except Exception:
                # Never log a delivery error through this same log handler.
                await self.disconnect(socket)
                try:
                    await asyncio.wait_for(socket.close(), timeout=1)
                except Exception:
                    pass
                return

    async def shutdown(self):
        async with self.lock:
            with self._pending_lock:
                self.event_loop = None
                self._pending.clear()
                self._drain_scheduled = False
                workers = list(self._workers.values())
                self._workers.clear()
            connections = list(self.active_connections)
            self.active_connections.clear()
            self.send_locks.clear()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if connections:
            tasks = [asyncio.create_task(conn.close()) for conn in connections]
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _safe_send(self, websocket: WebSocket, message: str) -> bool:
        if (
            getattr(websocket, "client_state", WebSocketState.CONNECTED)
            is not WebSocketState.CONNECTED
            or getattr(websocket, "application_state", WebSocketState.CONNECTED)
            is not WebSocketState.CONNECTED
        ):
            return False
        try:
            await websocket.send_text(message)
            return True
        except (WebSocketDisconnect, RuntimeError, OSError):
            return False
