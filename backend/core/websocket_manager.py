import asyncio
import json
import logging
from typing import Dict, Optional, Callable

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class WebSocketManager:
    """Manage task-scoped WebSocket connections and input queues.

    Sends never raise: a dead socket is dropped so the installation keeps running,
    and the browser reconnects and gets the full history from disk.
    """

    def __init__(self) -> None:
        self.active_connections: Dict[str, WebSocket] = {}
        self.input_queues: Dict[str, asyncio.Queue[str]] = {}
        self._send_locks: Dict[str, asyncio.Lock] = {}
        self.on_connect_callback: Optional[Callable] = None  # Called when client connects to send historical logs

    async def connect(self, task_id: str, websocket: WebSocket, on_connect_callback: Optional[Callable] = None) -> None:
        await websocket.accept()
        self.active_connections[task_id] = websocket  # a newer connection replaces an older one
        self.input_queues.setdefault(task_id, asyncio.Queue())

        # Call callback to send historical logs to newly connected client
        if on_connect_callback:
            await on_connect_callback(task_id, websocket)

    def disconnect(self, task_id: str, websocket: Optional[WebSocket] = None) -> None:
        """Forget the connection. With `websocket`, only if it is still the current one,
        so an old tab/socket closing does not remove a newer connection."""
        if websocket is None or self.active_connections.get(task_id) is websocket:
            self.active_connections.pop(task_id, None)

    async def _send(self, task_id: str, message: dict) -> None:
        websocket = self.active_connections.get(task_id)
        if websocket is None:
            return
        lock = self._send_locks.setdefault(task_id, asyncio.Lock())
        try:
            async with lock:  # one writer per socket at a time
                await websocket.send_text(json.dumps(message))
        except Exception as exc:  # closed/broken socket must never break the task
            logger.info("WebSocket send failed for task %s (%s); waiting for reconnect", task_id, exc)
            self.disconnect(task_id, websocket)

    async def send_output(self, task_id: str, text: str) -> None:
        await self._send(task_id, {"type": "output", "data": text})

    async def send_prompt(self, task_id: str, prompt: str) -> None:
        await self._send(task_id, {"type": "prompt", "data": prompt})

    async def send_status(
        self,
        task_id: str,
        status: str,
        step: Optional[str] = None,
        progress: Optional[int] = None,
        module: Optional[str] = None,
    ) -> None:
        payload: dict[str, object] = {"status": status}
        if step is not None:
            payload["step"] = step
        if progress is not None:
            payload["progress"] = progress
        if module is not None:
            payload["module"] = module
        await self._send(task_id, {"type": "status", "data": payload})

    async def send_historical_logs(self, task_id: str, logs: list[str]) -> None:
        """Send cached historical logs to a newly connected WebSocket client."""
        if not logs:
            return
        # Send logs as a bulk batch so client receives full history before continuing
        await self._send(task_id, {"type": "historical_logs", "data": logs})

    async def wait_for_user_input(self, task_id: str, timeout: Optional[int] = None) -> str:
        queue = self.input_queues.setdefault(task_id, asyncio.Queue())
        if timeout:
            return await asyncio.wait_for(queue.get(), timeout=timeout)
        return await queue.get()

    def enqueue_user_input(self, task_id: str, text: str) -> None:
        queue = self.input_queues.setdefault(task_id, asyncio.Queue())
        queue.put_nowait(text)
