"""Sideband JSON control protocol for ownership operations.

Runs on a separate TCP port (default 5790). Each message is a
newline-delimited JSON object.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable

log = logging.getLogger(__name__)


class ControlServer:
    def __init__(self, bind: str, port: int, on_message: Callable):
        self._bind = bind
        self._port = port
        self._on_message = on_message
        self._server: asyncio.Server | None = None
        self._clients: dict[str, asyncio.StreamWriter] = {}
        self._counter = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client, self._bind, self._port
        )
        log.info("Control channel on %s:%d", self._bind, self._port)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._counter += 1
        peer = writer.get_extra_info("peername")
        ctrl_id = f"ctrl-{peer[0]}:{peer[1]}" if peer else f"ctrl-{self._counter}"
        self._clients[ctrl_id] = writer
        log.info("Control client connected: %s", ctrl_id)

        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8").strip())
                except (json.JSONDecodeError, UnicodeDecodeError):
                    await self._send(writer, {"error": "invalid JSON"})
                    continue

                msg["_ctrl_id"] = ctrl_id
                response = await self._on_message(msg, ctrl_id)
                if response:
                    await self._send(writer, response)

        except (ConnectionResetError, BrokenPipeError):
            pass
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Control client %s error", ctrl_id)
        finally:
            self._clients.pop(ctrl_id, None)
            writer.close()
            log.info("Control client disconnected: %s", ctrl_id)

    async def send_to(self, ctrl_id: str, msg: dict) -> None:
        writer = self._clients.get(ctrl_id)
        if writer and not writer.is_closing():
            await self._send(writer, msg)

    async def broadcast(self, msg: dict) -> None:
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
        dead = []
        for ctrl_id, writer in self._clients.items():
            if writer.is_closing():
                dead.append(ctrl_id)
                continue
            try:
                writer.write(data)
            except (ConnectionResetError, BrokenPipeError):
                dead.append(ctrl_id)
        for ctrl_id in dead:
            self._clients.pop(ctrl_id, None)

    async def _send(self, writer: asyncio.StreamWriter, msg: dict) -> None:
        try:
            data = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
            writer.write(data)
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        for writer in self._clients.values():
            writer.close()
        self._clients.clear()
        log.info("Control channel closed")
