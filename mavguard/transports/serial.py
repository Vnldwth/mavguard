from __future__ import annotations

import asyncio
import logging
from typing import Callable

from mavguard.transports.base import FcTransport

log = logging.getLogger(__name__)


class SerialFcTransport(FcTransport):
    def __init__(self, port: str, baud: int):
        self._port = port
        self._baud = baud
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None

    async def start(self, on_data: Callable[[bytes], None]) -> None:
        import serial_asyncio

        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self._port, baudrate=self._baud
        )
        log.info("FC serial connected: %s @ %d", self._port, self._baud)
        self._read_task = asyncio.create_task(self._read_loop(on_data))

    async def _read_loop(self, on_data: Callable[[bytes], None]) -> None:
        assert self._reader is not None
        try:
            while True:
                data = await self._reader.read(4096)
                if not data:
                    log.warning("FC serial EOF")
                    break
                on_data(data)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("FC serial read error")

    async def write(self, data: bytes) -> None:
        if self._writer:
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
        log.info("FC serial closed")
