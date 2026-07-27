from __future__ import annotations

import asyncio
import logging
from typing import Callable

from mavguard.transports.base import ClientTransport, FcTransport

log = logging.getLogger(__name__)


class TcpFcTransport(FcTransport):
    """Connect to FC (or SITL) over TCP as a client."""

    def __init__(self, host: str, port: int):
        self._host = host
        self._port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None

    async def start(self, on_data: Callable[[bytes], None]) -> None:
        self._on_data = on_data
        self._read_task = asyncio.create_task(self._connect_loop())

    async def _connect_loop(self) -> None:
        while True:
            try:
                self._reader, self._writer = await asyncio.open_connection(self._host, self._port)
                log.info("FC TCP connected: %s:%d", self._host, self._port)
                await self._read_loop()
            except asyncio.CancelledError:
                return
            except OSError as e:
                log.warning("FC TCP connection failed (%s:%d): %s — retrying in 5s", self._host, self._port, e)
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    return

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                data = await self._reader.read(4096)
                if not data:
                    log.warning("FC TCP EOF — reconnecting")
                    break
                if self._on_data:
                    self._on_data(data)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("FC TCP read error")

    async def write(self, data: bytes) -> None:
        if self._writer and not self._writer.is_closing():
            self._writer.write(data)
            await self._writer.drain()

    async def stop(self) -> None:
        if self._read_task:
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        if self._writer:
            self._writer.close()
        log.info("FC TCP closed")


class TcpClientTransport(ClientTransport):
    """Accept GCS clients over TCP."""

    def __init__(self, bind: str, port: int):
        self._bind = bind
        self._port = port
        self._server: asyncio.Server | None = None
        self._clients: dict[str, asyncio.StreamWriter] = {}
        self._on_connect: Callable | None = None
        self._on_data: Callable | None = None
        self._on_disconnect: Callable | None = None
        self._counter = 0

    async def start(
        self,
        on_connect: Callable[[str, asyncio.StreamWriter], None],
        on_data: Callable[[str, bytes], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        self._on_connect = on_connect
        self._on_data = on_data
        self._on_disconnect = on_disconnect
        self._server = await asyncio.start_server(
            self._handle_client, self._bind, self._port
        )
        log.info("TCP client listener on %s:%d", self._bind, self._port)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._counter += 1
        peer = writer.get_extra_info("peername")
        client_id = f"tcp-{peer[0]}:{peer[1]}" if peer else f"tcp-{self._counter}"
        self._clients[client_id] = writer
        log.info("Client connected: %s", client_id)

        if self._on_connect:
            self._on_connect(client_id, writer)

        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                if self._on_data:
                    self._on_data(client_id, data)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Client %s read error", client_id)
        finally:
            self._clients.pop(client_id, None)
            writer.close()
            log.info("Client disconnected: %s", client_id)
            if self._on_disconnect:
                self._on_disconnect(client_id)

    async def send(self, client_id: str, data: bytes) -> None:
        writer = self._clients.get(client_id)
        if writer and not writer.is_closing():
            try:
                writer.write(data)
                await writer.drain()
            except (ConnectionResetError, BrokenPipeError):
                self._clients.pop(client_id, None)

    async def broadcast(self, data: bytes) -> None:
        dead = []
        for cid, writer in self._clients.items():
            if writer.is_closing():
                dead.append(cid)
                continue
            try:
                writer.write(data)
            except (ConnectionResetError, BrokenPipeError):
                dead.append(cid)
        for cid in dead:
            self._clients.pop(cid, None)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        for writer in self._clients.values():
            writer.close()
        self._clients.clear()
        log.info("TCP client listener closed")
