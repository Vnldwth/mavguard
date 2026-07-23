from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from mavguard.transports.base import ClientTransport

log = logging.getLogger(__name__)


class UdpClientTransport(ClientTransport):
    """Accept GCS clients over UDP (connectionless)."""

    def __init__(self, bind: str, port: int, stale_timeout: float = 30.0):
        self._bind = bind
        self._port = port
        self._stale_timeout = stale_timeout
        self._transport: asyncio.DatagramTransport | None = None
        self._clients: dict[str, tuple[str, int]] = {}
        self._last_seen: dict[str, float] = {}
        self._on_connect: Callable | None = None
        self._on_data: Callable | None = None
        self._on_disconnect: Callable | None = None
        self._cleanup_task: asyncio.Task | None = None

    async def start(
        self,
        on_connect: Callable[[str, asyncio.StreamWriter], None],
        on_data: Callable[[str, bytes], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        self._on_connect = on_connect
        self._on_data = on_data
        self._on_disconnect = on_disconnect

        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self),
            local_addr=(self._bind, self._port),
        )
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        log.info("UDP client listener on %s:%d", self._bind, self._port)

    def _handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        client_id = f"udp-{addr[0]}:{addr[1]}"
        now = time.monotonic()

        if client_id not in self._clients:
            self._clients[client_id] = addr
            log.info("UDP client appeared: %s", client_id)
            if self._on_connect:
                self._on_connect(client_id, None)

        self._last_seen[client_id] = now
        if self._on_data:
            self._on_data(client_id, data)

    async def _cleanup_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(5.0)
                now = time.monotonic()
                stale = [
                    cid for cid, ts in self._last_seen.items()
                    if now - ts > self._stale_timeout
                ]
                for cid in stale:
                    self._clients.pop(cid, None)
                    self._last_seen.pop(cid, None)
                    log.info("UDP client stale: %s", cid)
                    if self._on_disconnect:
                        self._on_disconnect(cid)
        except asyncio.CancelledError:
            pass

    async def send(self, client_id: str, data: bytes) -> None:
        addr = self._clients.get(client_id)
        if addr and self._transport:
            self._transport.sendto(data, addr)

    async def broadcast(self, data: bytes) -> None:
        if not self._transport:
            return
        for addr in self._clients.values():
            self._transport.sendto(data, addr)

    async def stop(self) -> None:
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        if self._transport:
            self._transport.close()
        self._clients.clear()
        log.info("UDP client listener closed")


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, transport_obj: UdpClientTransport):
        self._transport_obj = transport_obj

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._transport_obj._handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.warning("UDP error: %s", exc)
