import asyncio
import threading
from collections import deque
from typing import Dict, Set
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState


class ConnectionManager:
    BROADCAST_QUEUE_CAPACITY = 128

    def __init__(self):
        self.active_connections: Set[WebSocket] = set()
        self.lock = asyncio.Lock()
        self.broadcast_lock = asyncio.Lock()
        self.send_locks: Dict[WebSocket, asyncio.Lock] = {}
        self.event_loop = None
        self._pending_broadcasts = deque(maxlen=self.BROADCAST_QUEUE_CAPACITY)
        self._broadcast_queue_lock = threading.Lock()
        self._has_active_connections = False
        self._broadcast_worker_running = False
        self._broadcast_tasks: Set[asyncio.Task] = set()
        self.dropped_broadcasts = 0

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.event_loop = asyncio.get_running_loop()
        async with self.lock:
            self.active_connections.add(websocket)
            self.send_locks[websocket] = asyncio.Lock()
            with self._broadcast_queue_lock:
                self._has_active_connections = True

    async def disconnect(self, websocket: WebSocket):
        async with self.lock:
            self.active_connections.discard(websocket)
            self.send_locks.pop(websocket, None)
            with self._broadcast_queue_lock:
                self._has_active_connections = bool(self.active_connections)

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

    def schedule_broadcast(self, message: str) -> bool:
        loop = self.event_loop
        if loop is None or loop.is_closed():
            return False
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        with self._broadcast_queue_lock:
            if not self._has_active_connections:
                return True
            if len(self._pending_broadcasts) == self._pending_broadcasts.maxlen:
                self.dropped_broadcasts += 1
            self._pending_broadcasts.append(message)
            should_start_worker = not self._broadcast_worker_running
            if should_start_worker:
                self._broadcast_worker_running = True

        if should_start_worker:
            try:
                if running_loop is loop:
                    self._start_broadcast_worker()
                else:
                    loop.call_soon_threadsafe(self._start_broadcast_worker)
            except RuntimeError:
                with self._broadcast_queue_lock:
                    self._pending_broadcasts.clear()
                    self._broadcast_worker_running = False
                return False
        return True

    def _start_broadcast_worker(self):
        with self._broadcast_queue_lock:
            if (
                not self._has_active_connections
                or not self._broadcast_worker_running
                or not self._pending_broadcasts
            ):
                return
        task = asyncio.create_task(self._drain_broadcasts())
        self._broadcast_tasks.add(task)
        task.add_done_callback(self._broadcast_tasks.discard)
        task.add_done_callback(self._consume_broadcast_result)

    async def _drain_broadcasts(self):
        while True:
            with self._broadcast_queue_lock:
                if not self._pending_broadcasts:
                    self._broadcast_worker_running = False
                    return
                message = self._pending_broadcasts.popleft()

            try:
                await self.broadcast(message)
            except asyncio.CancelledError:
                with self._broadcast_queue_lock:
                    self._pending_broadcasts.clear()
                    self._broadcast_worker_running = False
                raise
            except Exception:
                continue

    @staticmethod
    def _consume_broadcast_result(task):
        try:
            task.result()
        except (asyncio.CancelledError, Exception):
            pass

    async def shutdown(self):
        async with self.lock:
            connections = list(self.active_connections)
            self.active_connections.clear()
            self.send_locks.clear()
            with self._broadcast_queue_lock:
                self._has_active_connections = False
                self._pending_broadcasts.clear()
                self._broadcast_worker_running = False
        broadcast_tasks = list(self._broadcast_tasks)
        for task in broadcast_tasks:
            task.cancel()
        if broadcast_tasks:
            await asyncio.gather(*broadcast_tasks, return_exceptions=True)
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
