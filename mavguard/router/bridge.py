"""Plumbing that lets a full mavguard broker run inside the router.

The broker enforces both gates — role and ownership — and it does so by
talking to a flight controller on one side and clients on the other. Out here
the flight controller is a serial radio and the clients are browsers on the
far side of a hub, so this module supplies transports of those shapes and
hands the broker its usual world.

Doing it this way rather than reimplementing the gates matters: a second
implementation of "who may command this aircraft" is a second implementation
to get wrong, and the two would drift.

## Framing on the agent WebSocket

Binary frames carry MAVLink and must say *which* client they belong to,
because the broker gates per client — an unattributed command cannot be
judged against a role or an ownership claim.

    0x00 | <mavlink>                        broadcast (telemetry)
    0x01 | len | <client_id> | <mavlink>    attributed to one client

Text frames carry the JSON control protocol and browser lifecycle:

    {"op": "control",      "ctrl_id": "...", "msg": {...}}
    {"op": "client_open",  "client_id": "..."}
    {"op": "client_close", "client_id": "..."}
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

from mavguard.transports.base import ClientTransport, FcTransport

log = logging.getLogger(__name__)

FRAME_BROADCAST = 0x00
FRAME_TARGETED = 0x01


def encode(data: bytes, client_id: str | None = None) -> bytes:
    if client_id is None:
        return bytes([FRAME_BROADCAST]) + data
    ident = client_id.encode()[:255]
    return bytes([FRAME_TARGETED, len(ident)]) + ident + data


def decode(frame: bytes) -> tuple[str | None, bytes]:
    """Returns (client_id or None, mavlink bytes)."""
    if not frame:
        return None, b""
    if frame[0] == FRAME_BROADCAST:
        return None, frame[1:]
    if frame[0] == FRAME_TARGETED and len(frame) >= 2:
        n = frame[1]
        if len(frame) >= 2 + n:
            return frame[2:2 + n].decode("utf-8", "replace"), frame[2 + n:]
    return None, b""


class SourceFcTransport(FcTransport):
    """Presents the router's local source to the broker as its flight
    controller."""

    def __init__(self, source):
        self._source = source
        self._on_data: Callable[[bytes], None] | None = None
        self._taps: list[Callable[[bytes], None]] = []

    def add_tap(self, callback: Callable[[bytes], None]) -> None:
        """Register a passive listener that sees every byte from the FC."""
        self._taps.append(callback)

    async def start(self, on_data: Callable[[bytes], None]) -> None:
        self._on_data = on_data
        await self._source.start(self._feed)

    def _feed(self, data: bytes) -> None:
        if self._on_data:
            self._on_data(data)
        for tap in self._taps:
            tap(data)

    async def write(self, data: bytes) -> None:
        await self._source.send(data)

    async def stop(self) -> None:
        await self._source.stop()


class HubClientTransport(ClientTransport):
    """Browsers attached at the hub, presented to the broker as its clients."""

    def __init__(self, send_binary: Callable[[bytes], Awaitable[bool]]):
        self._send_binary = send_binary
        self._on_connect: Callable | None = None
        self._on_data: Callable | None = None
        self._on_disconnect: Callable | None = None
        self._clients: set[str] = set()

    async def start(self, on_connect, on_data, on_disconnect) -> None:
        self._on_connect = on_connect
        self._on_data = on_data
        self._on_disconnect = on_disconnect

    # ── driven by the hub link ───────────────────────────────────

    def client_opened(self, client_id: str) -> None:
        if client_id in self._clients:
            return
        self._clients.add(client_id)
        if self._on_connect:
            self._on_connect(client_id, None)

    def client_closed(self, client_id: str) -> None:
        if client_id not in self._clients:
            return
        self._clients.discard(client_id)
        if self._on_disconnect:
            self._on_disconnect(client_id)

    def client_data(self, client_id: str, data: bytes) -> None:
        # A client the broker has never seen cannot be gated, so register it
        # first — it will hold the default role until it identifies.
        self.client_opened(client_id)
        if self._on_data:
            self._on_data(client_id, data)

    def drop_all(self) -> None:
        for cid in list(self._clients):
            self.client_closed(cid)

    # ── broker → browsers ────────────────────────────────────────

    async def send(self, client_id: str, data: bytes) -> None:
        await self._send_binary(encode(data, client_id))

    async def broadcast(self, data: bytes) -> None:
        await self._send_binary(encode(data))

    async def stop(self) -> None:
        self.drop_all()


class HubControlServer:
    """Stands in for the broker's TCP control server.

    Same surface the broker uses — start/stop/send_to/broadcast — but the
    messages travel over the agent WebSocket instead of a listening socket,
    because nothing can dial into a field kit.
    """

    def __init__(self, send_text: Callable[[dict], Awaitable[bool]],
                 handler: Callable[[dict, str], Awaitable[dict | None]]):
        self._send_text = send_text
        self._handler = handler

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def handle(self, ctrl_id: str, msg: dict) -> None:
        reply = await self._handler(msg, ctrl_id)
        if reply is not None:
            await self._send_text({"op": "control", "ctrl_id": ctrl_id,
                                   "msg": reply})

    async def send_to(self, ctrl_id: str, msg: dict) -> None:
        await self._send_text({"op": "control", "ctrl_id": ctrl_id, "msg": msg})

    async def broadcast(self, msg: dict) -> None:
        await self._send_text({"op": "control", "ctrl_id": None, "msg": msg})
