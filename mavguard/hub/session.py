"""One long-lived connection to one remote mavguard.

The session owns the link, not the browser. It dials out, reconnects with
backoff when the link drops, decodes telemetry as it relays, and writes the
log — all whether or not anyone is watching. That's the whole point: a bench
test running overnight keeps running when you close the laptop.

Browsers attach and detach as subscribers. Zero subscribers changes nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from enum import Enum
from typing import Awaitable, Callable

from aiohttp import ClientSession, ClientTimeout

from mavguard.hub.logstore import DeviceLog
from mavguard.hub.registry import Device
from mavguard.hub.telemetry import TelemetryDecoder
from mavguard.mavlink_util import extract_frames

# Messages only a vehicle produces. HEARTBEAT is deliberately absent:
# mavguard sends its own, so counting it would mask a vanished aircraft.
VEHICLE_MSG_IDS = frozenset({
    1,    # SYS_STATUS
    24,   # GPS_RAW_INT
    30,   # ATTITUDE
    33,   # GLOBAL_POSITION_INT
    74,   # VFR_HUD
})

log = logging.getLogger(__name__)

# Backoff schedule for a dropped link. A radio link on a bench flaps; retrying
# hard for the first few seconds catches the common case, then we back off so
# a genuinely powered-down rig doesn't generate a connection storm.
BACKOFF_SCHEDULE = (1, 2, 5, 10, 20, 30, 60)

# How long without a message *from the aircraft* before the roster stops
# calling it healthy. Bytes alone are not evidence: mavguard emits its own
# heartbeat, so a link whose vehicle has vanished still carries traffic.
VEHICLE_SILENT_AFTER_S = 5.0


class LinkState(str, Enum):
    IDLE = "idle"              # device disabled — hub isn't dialing
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    ERROR = "error"


class DeviceSession:
    """Holds the link to one device and fans its stream out to subscribers."""

    def __init__(self, device: Device, device_log: DeviceLog,
                 on_change: Callable[[str], Awaitable[None]] | None = None,
                 on_telemetry: Callable[[str, str, dict, dict, float], None] | None = None):
        self.device = device
        self._log = device_log
        self._on_change = on_change
        self._on_telemetry = on_telemetry

        self.state = LinkState.IDLE
        self.connected_since: float | None = None
        self.last_error: str = ""
        self.last_rx: float | None = None
        self.reconnects = 0
        self.bytes_rx = 0
        self.bytes_tx = 0
        # Last time the *aircraft* said something, as distinct from the last
        # time any byte arrived.
        self.last_vehicle_rx: float | None = None

        self.decoder = TelemetryDecoder()
        self.sim: bool = False

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._buffer = bytearray()
        self._running = False

        # Browser subscribers: each is a callback taking raw MAVLink bytes.
        self._subscribers: dict[str, Callable[[bytes], None]] = {}

    # ── lifecycle ────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return self._running

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._connect_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._close_link()
        if self.state != LinkState.IDLE:
            self._log.write_event("link_down", {"reason": "session stopped"})
        self._set_state(LinkState.IDLE)
        self._log.close()

    async def _probe_sim(self) -> None:
        """Ask the broker whether it's running a simulator."""
        url = f"http://{self.device.host}:{self.device.ws_port}/api/mode"
        try:
            async with ClientSession(timeout=ClientTimeout(total=3)) as http:
                async with http.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        self.sim = bool(data.get("sim", False))
        except Exception:  # noqa: BLE001
            pass

    async def _close_link(self) -> None:
        if self._writer:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
        self._reader = self._writer = None
        self._buffer.clear()

    # ── connection loop ──────────────────────────────────────────

    async def _connect_loop(self) -> None:
        attempt = 0
        while self._running:
            self._set_state(LinkState.CONNECTING if attempt == 0
                            else LinkState.RECONNECTING)
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(self.device.host, self.device.port),
                    timeout=10.0,
                )
            except (OSError, asyncio.TimeoutError) as e:
                self.last_error = str(e) or type(e).__name__
                self._set_state(LinkState.ERROR)
                if attempt == 0:
                    self._log.write_event("link_error", {"error": self.last_error})
                delay = BACKOFF_SCHEDULE[min(attempt, len(BACKOFF_SCHEDULE) - 1)]
                attempt += 1
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return
                continue
            except asyncio.CancelledError:
                return

            if attempt > 0:
                self.reconnects += 1
            attempt = 0
            self.connected_since = time.time()
            self.last_error = ""
            self._set_state(LinkState.CONNECTED)
            if self.reconnects == 0:
                await self._probe_sim()
            self._log.write_event("link_up", {"endpoint": self.device.endpoint(),
                                              "reconnect": self.reconnects,
                                              "sim": self.sim})
            log.info("Session %s connected to %s (sim=%s)", self.device.id,
                     self.device.endpoint(), self.sim)

            try:
                await self._read_loop()
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001 — never kill the loop
                self.last_error = str(e)
                log.exception("Session %s read error", self.device.id)

            await self._close_link()
            self.connected_since = None
            if self._running:
                self._log.write_event("link_down", {"reason": self.last_error or "eof"})

    async def _read_loop(self) -> None:
        assert self._reader is not None
        while self._running:
            data = await self._reader.read(4096)
            if not data:
                self.last_error = "connection closed by peer"
                return
            self._ingest(data)

    def _ingest(self, data: bytes) -> None:
        self.bytes_rx += len(data)
        self.last_rx = time.time()
        before = self.decoder.state.msg_count

        # Relay raw, exactly as received — v2 signatures must survive.
        for cb in list(self._subscribers.values()):
            try:
                cb(data)
            except Exception:  # noqa: BLE001 — a bad subscriber isn't fatal
                log.debug("Subscriber error on %s", self.device.id, exc_info=True)

        self._buffer.extend(data)
        now = self.last_rx
        vehicle_seen = False
        summary = self.decoder.state.summary()
        for frame, msg_id in extract_frames(self._buffer):
            if msg_id in VEHICLE_MSG_IDS:
                vehicle_seen = True
            for event in self.decoder.feed(frame, msg_id, now):
                kind = event.pop("event")
                self._log.write_event(kind, event, now)
                if self._on_telemetry:
                    self._on_telemetry(
                        self.device.id, kind, event,
                        self.decoder.state.summary(), now)
        if vehicle_seen:
            self.last_vehicle_rx = now
            summary = self.decoder.state.summary()
        if self._log.maybe_snapshot(summary, now):
            if self._on_telemetry:
                self._on_telemetry(
                    self.device.id, "snapshot", {},
                    summary, now)

    # ── outbound (browser → device) ──────────────────────────────

    async def send(self, data: bytes) -> bool:
        if not self._writer or self._writer.is_closing():
            return False
        try:
            self._writer.write(data)
            await self._writer.drain()
            self.bytes_tx += len(data)
            return True
        except (ConnectionResetError, BrokenPipeError, OSError):
            return False

    # ── subscribers ──────────────────────────────────────────────

    def subscribe(self, sub_id: str, callback: Callable[[bytes], None]) -> None:
        self._subscribers[sub_id] = callback

    def unsubscribe(self, sub_id: str) -> None:
        self._subscribers.pop(sub_id, None)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    # ── status ───────────────────────────────────────────────────

    def _set_state(self, state: LinkState) -> None:
        if state == self.state:
            return
        self.state = state
        if self._on_change:
            with contextlib.suppress(RuntimeError):
                asyncio.create_task(self._on_change(self.device.id))

    def vehicle_silent_for(self) -> float | None:
        if self.last_vehicle_rx is None:
            return None
        return time.time() - self.last_vehicle_rx

    def status(self) -> dict:
        now = time.time()
        silent = self.vehicle_silent_for()
        # A connected link whose aircraft has gone quiet is not healthy, and
        # saying so is the difference between "the radio dropped" and a
        # roster that lies.
        telemetry_ok = silent is not None and silent < VEHICLE_SILENT_AFTER_S
        return {
            "device_id": self.device.id,
            "sim": self.sim,
            "telemetry_ok": telemetry_ok,
            "vehicle_silent_s": round(silent, 1) if silent is not None else None,
            "name": self.device.name,
            "endpoint": self.device.endpoint(),
            "enabled": self.device.enabled,
            "state": self.state.value,
            "connected_since": self.connected_since,
            "uptime_s": (now - self.connected_since) if self.connected_since else 0,
            "last_error": self.last_error,
            "last_rx": self.last_rx,
            "stale_s": (now - self.last_rx) if self.last_rx else None,
            "reconnects": self.reconnects,
            "bytes_rx": self.bytes_rx,
            "bytes_tx": self.bytes_tx,
            "subscribers": self.subscriber_count,
            "vehicle": self.decoder.state.summary(),
        }


class AgentSession(DeviceSession):
    """A session whose link was dialled *to* the hub, not by it.

    A mavguard-router next to the vehicle — on the laptop holding the radio,
    or a Pi wired to the flight controller — connects outbound and hands the
    hub a live MAVLink stream. Everything downstream is identical: the same
    subscribers, telemetry decoding, and flight log. What changes is that the
    hub never dials, and when the agent goes away the session ends rather
    than retrying an address that was never reachable in the first place.
    """

    def __init__(self, device: Device, device_log: DeviceLog,
                 send: Callable[[bytes], Awaitable[bool]],
                 send_text: Callable[[dict], Awaitable[bool]] | None = None,
                 on_change: Callable[[str], Awaitable[None]] | None = None,
                 on_telemetry: Callable[[str, str, dict, dict, float], None] | None = None):
        super().__init__(device, device_log, on_change, on_telemetry)
        self._send_upstream = send
        self._send_text = send_text
        self.has_authority = False
        # Browsers attached to this device, so the agent's broker can address
        # them individually — a denial has to reach the client it denied.
        self.mav_clients: dict[str, object] = {}
        self.control_clients: dict[str, object] = {}

    async def send_text(self, msg: dict) -> bool:
        if self._send_text is None:
            return False
        return await self._send_text(msg)

    async def send_to_client(self, client_id: str, data: bytes) -> bool:
        """A command from one browser, tagged so the broker can judge it."""
        from mavguard.router.bridge import encode

        if not self._running:
            return False
        try:
            return await self._send_upstream(encode(data, client_id))
        except Exception:  # noqa: BLE001
            return False

    async def start(self) -> None:
        """Attach an already-connected agent."""
        if self._running:
            return
        self._running = True
        self.connected_since = time.time()
        self.last_error = ""
        self._set_state(LinkState.CONNECTED)
        self._log.write_event("link_up", {"endpoint": self.device.endpoint(),
                                          "attach": "agent"})
        log.info("Agent session %s attached (%s)", self.device.id,
                 self.device.endpoint())

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._log.write_event("link_down", {"reason": "agent disconnected"})
        self._set_state(LinkState.IDLE)
        self._log.close()
        log.info("Agent session %s detached", self.device.id)

    def feed(self, data: bytes) -> None:
        """MAVLink arriving from the agent. Same path as a dialled link."""
        self._ingest(data)

    def feed_framed(self, frame: bytes) -> tuple[str | None, bytes]:
        """Agent frames carry an optional target. Broadcast goes to every
        watcher; a targeted frame — a COMMAND_ACK denial, say — goes only to
        the client it concerns."""
        from mavguard.router.bridge import decode

        client_id, data = decode(frame)
        if not data:
            return None, b""
        if client_id is None:
            self._ingest(data)          # telemetry: decode, log, fan out
        else:
            # Still worth accounting, but it is not this vehicle's telemetry.
            self.bytes_rx += len(data)
        return client_id, data

    async def send(self, data: bytes) -> bool:
        """Commands going back out to the vehicle, via the agent."""
        from mavguard.router.bridge import encode

        if not self._running:
            return False
        try:
            ok = await self._send_upstream(encode(data))
        except Exception:  # noqa: BLE001 — a dead agent is not a hub failure
            return False
        if ok:
            self.bytes_tx += len(data)
        return ok

    def status(self) -> dict:
        return {**super().status(), "attach": "agent"}
