"""WebSocket client transport for browser-based GCS connections.

Uses aiohttp for the WebSocket server. Binary frames on /mavlink carry raw
MAVLink. Text frames on /control carry JSON control-channel messages
(ownership ops, status) so browsers can participate without raw TCP.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Callable

from mavguard.transports.base import ClientTransport

log = logging.getLogger(__name__)

try:
    from aiohttp import web

    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


class WebSocketClientTransport(ClientTransport):
    def __init__(self, bind: str, port: int, auth_info: dict | None = None,
                 sim: bool = False):
        if not HAS_AIOHTTP:
            raise RuntimeError("aiohttp required for WebSocket transport: pip install 'mavguard[websocket]'")
        self._bind = bind
        self._port = port
        self._sim = sim
        # What the UI needs to start a login, or None when this broker doesn't
        # require one (offline/field use).
        self._auth_info = auth_info or {"required": False}
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._clients: dict[str, web.WebSocketResponse] = {}
        self._control_clients: dict[str, web.WebSocketResponse] = {}
        self._on_connect: Callable | None = None
        self._on_data: Callable | None = None
        self._on_disconnect: Callable | None = None
        self._on_control_message: Callable | None = None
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
        self._app.router.add_get("/control", self._handle_control_ws)
        self._app.router.add_get("/api/mode", self._api_mode)
        self._app.router.add_get("/auth/callback", self._serve_ui)

        ui_dir = Path(__file__).parent.parent / "ui"
        if ui_dir.is_dir():
            self._app.router.add_get("/", self._serve_ui)
            self._app.router.add_static("/ui", ui_dir)

        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._bind, self._port)
        await site.start()
        log.info("WebSocket listener on ws://%s:%d/mavlink + /control", self._bind, self._port)

    async def _serve_ui(self, request: web.Request) -> web.FileResponse:
        ui_file = Path(__file__).parent.parent / "ui" / "index.html"
        return web.FileResponse(ui_file)

    async def _api_mode(self, request: web.Request) -> web.Response:
        """Tell the UI it's talking to a single broker, not a hub.

        The same page is served by both; this is how it decides whether to
        show a device roster or connect straight to whoever served it. A
        field laptop with no hub gets the direct path automatically.

        The auth block tells the UI whether to log in and where. It carries
        no secret — the client_id is public by design in a PKCE flow.
        """
        return web.json_response({
            "mode": "direct", "auth": self._auth_info, "sim": self._sim,
        })

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        self._counter += 1
        peer = request.remote or "unknown"

        # A client may name itself, so that the identity it authenticates on
        # the control channel refers to *this* stream. Without that link the
        # authenticated role attaches to nothing, ownership is recorded
        # against an id that never sends a command, and every command from a
        # legitimate pilot is judged by the default role.
        requested = (request.query.get("client_id") or "").strip()
        if requested and requested not in self._clients and len(requested) <= 128:
            client_id = requested
        else:
            if requested:
                log.warning("Rejecting client_id %r (in use or invalid) for %s",
                            requested, peer)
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

    def set_control_handler(self, handler: Callable) -> None:
        self._on_control_message = handler

    async def _handle_control_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        self._counter += 1
        peer = request.remote or "unknown"
        ctrl_id = f"ws-ctrl-{peer}:{self._counter}"
        self._control_clients[ctrl_id] = ws
        log.info("Control WebSocket connected: %s", ctrl_id)

        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await ws.send_json({"error": "invalid JSON"})
                        continue
                    if self._on_control_message:
                        response = await self._on_control_message(data, ctrl_id)
                        if response:
                            await ws.send_json(response)
                elif msg.type == web.WSMsgType.ERROR:
                    break
        except Exception:
            log.exception("Control WebSocket %s error", ctrl_id)
        finally:
            self._control_clients.pop(ctrl_id, None)
            log.info("Control WebSocket disconnected: %s", ctrl_id)

        return ws

    async def send_control(self, ctrl_id: str, msg: dict) -> None:
        ws = self._control_clients.get(ctrl_id)
        if ws and not ws.closed:
            try:
                await ws.send_json(msg)
            except (ConnectionResetError, RuntimeError):
                self._control_clients.pop(ctrl_id, None)

    async def broadcast_control(self, msg: dict) -> None:
        dead = []
        for cid, ws in self._control_clients.items():
            if ws.closed:
                dead.append(cid)
                continue
            try:
                await ws.send_json(msg)
            except (ConnectionResetError, RuntimeError):
                dead.append(cid)
        for cid in dead:
            self._control_clients.pop(cid, None)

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
