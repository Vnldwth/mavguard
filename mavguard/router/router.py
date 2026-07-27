"""The router loop: read a vehicle locally, hand it to a hub remotely."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field

from mavguard.router.sources import Source, build_source

log = logging.getLogger(__name__)

try:
    from aiohttp import ClientError, ClientSession, WSMsgType

    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False

# A field link flaps. Retry hard at first for the common brief outage, then
# back off so a genuinely absent hub doesn't spin.
BACKOFF = (1, 2, 5, 10, 20, 30, 60)


@dataclass
class RouterConfig:
    hub_url: str = "ws://localhost:5800"
    name: str = ""
    source: str = "serial:/dev/ttyUSB0@57600"
    token: str = ""
    agent_id: str = ""
    notes: str = ""
    # Buffer while the hub is unreachable. Telemetry is only useful live, so
    # this is small on purpose: better to drop old frames than to flood the
    # hub with a stale backlog the moment the link returns.
    max_queue: int = 256
    verify_tls: bool = True
    # What this router can enforce on commands heading for the vehicle. The
    # hub refuses to relay commands to a router that claims nothing, because
    # a bare radio feed has no broker behind it to refuse them.
    capabilities: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)


class Router:
    def __init__(self, config: RouterConfig):
        if not HAS_AIOHTTP:
            raise RuntimeError(
                "aiohttp is required: pip install 'mavguard[router]'")
        self._config = config
        self._source: Source | None = None
        self._ws = None
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(
            maxsize=max(config.max_queue, 1))
        self._running = False
        self._dropped = 0
        self._sent = 0
        self._received = 0

    @property
    def stats(self) -> dict:
        return {"sent": self._sent, "received": self._received,
                "dropped": self._dropped}

    async def run(self) -> None:
        self._running = True
        self._source = build_source(self._config.source)
        await self._source.start(self._on_local_data)
        log.info("Reading %s", self._source.describe())

        attempt = 0
        try:
            while self._running:
                connected = await self._attach()
                if connected:
                    attempt = 0
                    continue
                delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                log.warning("Hub unreachable — retrying in %ds", delay)
                # Cancellation must propagate. Suppressing it here leaves a
                # router that ignores shutdown and retries forever.
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    self._running = False
                    raise
        finally:
            await self.stop()

    async def stop(self) -> None:
        self._running = False
        if self._source:
            await self._source.stop()
            self._source = None

    # ── local vehicle → queue ────────────────────────────────────

    def _on_local_data(self, data: bytes) -> None:
        self._received += len(data)
        try:
            self._queue.put_nowait(data)
        except asyncio.QueueFull:
            # Drop the oldest: a live frame beats a stale one.
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
                self._dropped += 1
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(data)

    # ── hub attachment ───────────────────────────────────────────

    async def _attach(self) -> bool:
        """One connection attempt. Returns True if we were connected at all."""
        url = self._config.hub_url.rstrip("/") + "/agent"
        try:
            async with ClientSession() as http:
                async with http.ws_connect(
                        url, heartbeat=20, ssl=True if self._config.verify_tls else False,
                        max_msg_size=4 * 1024 * 1024) as ws:
                    self._ws = ws
                    await ws.send_json({
                        "op": "register",
                        "name": self._config.name,
                        "token": self._config.token,
                        "agent_id": self._config.agent_id,
                        "source": self._source.describe() if self._source else "",
                        "notes": self._config.notes,
                        "capabilities": list(self._config.capabilities),
                        **self._config.extra,
                    })

                    reply = await asyncio.wait_for(ws.receive_json(), timeout=15)
                    if reply.get("op") != "registered":
                        log.error("Hub refused registration: %s",
                                  reply.get("reason", reply))
                        return False
                    log.info("Attached to hub as device %r", reply.get("device_id"))
                    if not reply.get("command_relay"):
                        log.warning(
                            "Telemetry-only: this router enforces no authority, "
                            "so the hub will not relay commands to the vehicle.")

                    await self._pump(ws)
                    return True
        except (ClientError, OSError, asyncio.TimeoutError) as e:
            log.debug("Hub connection failed: %s", e)
            return False
        except asyncio.CancelledError:
            raise
        finally:
            self._ws = None

    async def _pump(self, ws) -> None:
        """Vehicle → hub in one task, hub → vehicle in this one."""

        async def upstream():
            try:
                while True:
                    data = await self._queue.get()
                    if ws.closed:
                        return
                    await ws.send_bytes(data)
                    self._sent += len(data)
            except (asyncio.CancelledError, ConnectionResetError):
                return

        task = asyncio.create_task(upstream())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY and self._source:
                    # Commands from an operator, straight out to the vehicle.
                    await self._source.send(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        log.warning("Hub link closed")
