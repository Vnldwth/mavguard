"""Where a router reads MAVLink from.

Three shapes cover the field cases:

  serial — a SiK/RFD900x telemetry radio or a USB cable to the flight
           controller. The common one.
  udp    — a radio or autopilot already emitting UDP, or another GCS sharing
           its stream.
  tcp    — SITL, or a mavlink-router already running on the host.

Each yields raw bytes and accepts raw bytes back. No parsing happens here:
the router is a pipe, and MAVLink v2 signatures only survive if the bytes do.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

log = logging.getLogger(__name__)

# A radio or a USB cable comes and goes. Retry quickly at first for the
# common brief drop, then back off.
SOURCE_BACKOFF = (1, 2, 5, 10, 20, 30)

try:
    import serial_asyncio

    HAS_SERIAL = True
except ImportError:
    HAS_SERIAL = False


class Source:
    """A bidirectional MAVLink byte stream."""

    name = "source"

    async def start(self, on_data: Callable[[bytes], None]) -> None:
        raise NotImplementedError

    async def send(self, data: bytes) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError

    def describe(self) -> str:
        return self.name


class SerialSource(Source):
    name = "serial"

    def __init__(self, port: str, baud: int = 57600):
        if not HAS_SERIAL:
            raise RuntimeError(
                "pyserial-asyncio is required for serial: "
                "pip install 'mavguard[router]'")
        self._port = port
        self._baud = baud
        self._reader = None
        self._writer = None
        self._task: asyncio.Task | None = None

    async def start(self, on_data) -> None:
        # A USB radio unplugged and replugged must come back on its own.
        self._task = asyncio.create_task(self._connect_loop(on_data))

    async def _connect_loop(self, on_data) -> None:
        attempt = 0
        while True:
            try:
                self._reader, self._writer = \
                    await serial_asyncio.open_serial_connection(
                        url=self._port, baudrate=self._baud)
            except Exception as e:  # noqa: BLE001 — pyserial raises broadly
                delay = SOURCE_BACKOFF[min(attempt, len(SOURCE_BACKOFF) - 1)]
                if attempt == 0:
                    log.warning("Serial %s unavailable (%s) — retrying",
                                self._port, e)
                attempt += 1
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return
                continue

            log.info("Serial open: %s @ %d", self._port, self._baud)
            attempt = 0
            try:
                while True:
                    data = await self._reader.read(1024)
                    if not data:
                        await asyncio.sleep(0.05)
                        continue
                    on_data(data)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("Serial read error on %s — reopening",
                              self._port)
            finally:
                if self._writer:
                    self._writer.close()
                    self._reader = self._writer = None

    async def send(self, data: bytes) -> None:
        if self._writer:
            self._writer.write(data)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._writer:
            self._writer.close()

    def describe(self) -> str:
        return f"serial:{self._port}@{self._baud}"


class UdpSource(Source):
    """Listens on a UDP port and talks back to whoever last sent to it —
    the usual behaviour for a radio or autopilot that just starts emitting."""

    name = "udp"

    def __init__(self, bind: str = "0.0.0.0", port: int = 14550):
        self._bind = bind
        self._port = port
        self._transport = None
        self._peer = None

    async def start(self, on_data) -> None:
        source = self

        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                source._peer = addr
                on_data(data)

        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            Proto, local_addr=(self._bind, self._port))
        log.info("UDP listening on %s:%d", self._bind, self._port)

    async def send(self, data: bytes) -> None:
        # Nowhere to send until the far side has spoken once.
        if self._transport and self._peer:
            self._transport.sendto(data, self._peer)

    async def stop(self) -> None:
        if self._transport:
            self._transport.close()

    def describe(self) -> str:
        return f"udp:{self._bind}:{self._port}"


class TcpSource(Source):
    name = "tcp"

    def __init__(self, host: str = "127.0.0.1", port: int = 5760):
        self._host = host
        self._port = port
        self._reader = None
        self._writer = None
        self._task: asyncio.Task | None = None

    async def start(self, on_data) -> None:
        # Reconnect rather than ending on EOF. A source that dies silently
        # leaves the router still attached to the hub and still emitting its
        # broker's heartbeat, so the roster shows a healthy device for a
        # vehicle that is no longer there.
        self._task = asyncio.create_task(self._connect_loop(on_data))

    async def _connect_loop(self, on_data) -> None:
        attempt = 0
        while True:
            try:
                self._reader, self._writer = await asyncio.open_connection(
                    self._host, self._port)
            except (OSError, asyncio.TimeoutError) as e:
                delay = SOURCE_BACKOFF[min(attempt, len(SOURCE_BACKOFF) - 1)]
                if attempt == 0:
                    log.warning("TCP source %s:%d unreachable (%s) — retrying",
                                self._host, self._port, e)
                attempt += 1
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return
                continue
            except asyncio.CancelledError:
                return

            log.info("TCP connected: %s:%d", self._host, self._port)
            attempt = 0
            try:
                while True:
                    data = await self._reader.read(4096)
                    if not data:
                        log.warning("TCP source EOF — reconnecting")
                        break
                    on_data(data)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("TCP source read error — reconnecting")
            finally:
                if self._writer:
                    self._writer.close()
                    self._reader = self._writer = None

    async def send(self, data: bytes) -> None:
        if self._writer and not self._writer.is_closing():
            self._writer.write(data)
            await self._writer.drain()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._writer:
            self._writer.close()

    def describe(self) -> str:
        return f"tcp:{self._host}:{self._port}"


def build_source(spec: str) -> Source:
    """Parse a source spec.

        serial:/dev/ttyUSB0@57600
        udp:0.0.0.0:14550
        tcp:127.0.0.1:5760
    """
    kind, _, rest = spec.partition(":")
    kind = kind.lower()

    if kind == "serial":
        port, _, baud = rest.partition("@")
        if not port:
            raise ValueError("serial source needs a port, e.g. serial:/dev/ttyUSB0@57600")
        return SerialSource(port, int(baud) if baud else 57600)

    if kind == "udp":
        # Bare "udp" means listen on the conventional GCS port, which is the
        # common case for a radio that just starts emitting.
        host, _, port = rest.rpartition(":")
        return UdpSource(host or "0.0.0.0", int(port) if port else 14550)

    if kind == "tcp":
        host, _, port = rest.rpartition(":")
        if not host:
            raise ValueError("tcp source needs host:port, e.g. tcp:127.0.0.1:5760")
        return TcpSource(host, int(port) if port else 5760)

    raise ValueError(f"unknown source kind: {kind!r} (expected serial, udp, or tcp)")
