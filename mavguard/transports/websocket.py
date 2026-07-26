"""WebSocket client transport for browser-based GCS connections.

Uses aiohttp for the WebSocket server. Binary frames carry raw MAVLink;
text frames are ignored (control channel uses its own TCP port).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from mavguard.transports.base import ClientTransport

log = logging.getLogger(__name__)

try:
    from aiohttp import web

    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


class WebSocketClientTransport(ClientTransport):
    def __init__(self, bind: str, port: int):
        if not HAS_AIOHTTP:
            raise RuntimeError("aiohttp required for WebSocket transport: pip install 'mavguard[websocket]'")
        self._bind = bind
        self._port = port
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._clients: dict[str, web.WebSocketResponse] = {}
        self._on_connect: Callable | None = None
        self._on_data: Callable | None = None
        self._on_disconnect: Callable | None = None
        self._counter = 0

    async def start(
        self,
        on_connect: Callable[[str, None], None],
        on_data: Callable[[str, bytes], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        self._on_connect = on_connect
        self._on_data = on_data
        self._on_disconnect = on_disconnect

        self._app = web.Application()
        self._app.router.add_get("/mavlink", self._handle_ws)

        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._bind, self._port)
        await site.start()
        log.info("WebSocket client listener on ws://%s:%d/mavlink", self._bind, self._port)

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        self._counter += 1
        peer = request.remote or "unknown"
        client_id = f"ws-{peer}:{self._counter}"
        self._clients[client_id] = ws
        log.info("WebSocket client connected: %s", client_id)

        if self._on_connect:
            self._on_connect(client_id, None)

        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.BINARY:
                    if self._on_data:
                        self._on_data(client_id, msg.data)
                elif msg.type == web.WSMsgType.ERROR:
                    log.warning("WebSocket error %s: %s", client_id, ws.exception())
                    break
        except Exception:
            log.exception("WebSocket %s error", client_id)
        finally:
            self._clients.pop(client_id, None)
            log.info("WebSocket client disconnected: %s", client_id)
            if self._on_disconnect:
                self._on_disconnect(client_id)

        return ws

    async def send(self, client_id: str, data: bytes) -> None:
        ws = self._clients.get(client_id)
        if ws and not ws.closed:
            try:
                await ws.send_bytes(data)
            except (ConnectionResetError, RuntimeError):
                self._clients.pop(client_id, None)

    async def broadcast(self, data: bytes) -> None:
        dead = []
        for cid, ws in self._clients.items():
            if ws.closed:
                dead.append(cid)
                continue
            try:
                await ws.send_bytes(data)
            except (ConnectionResetError, RuntimeError):
                dead.append(cid)
        for cid in dead:
            self._clients.pop(cid, None)

    async def stop(self) -> None:
        for ws in self._clients.values():
            await ws.close()
        self._clients.clear()
        if self._runner:
            await self._runner.cleanup()
        log.info("WebSocket client listener closed")
