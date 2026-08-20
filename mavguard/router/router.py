"""The router loop: read a vehicle locally, hand it to a hub remotely."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from mavguard.broker import Broker
from mavguard.config import MavguardConfig, load_config
from mavguard.hub.logstore import DeviceLog, LogConfig
from mavguard.hub.telemetry import TelemetryDecoder
from mavguard.mavlink_util import extract_frames
from mavguard.router.video import VideoManager
from mavguard.video import CameraSpec
from mavguard.router.bridge import (
    HubClientTransport, HubControlServer, SourceFcTransport, decode,
)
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
    # A mavguard config for the broker this router runs. Without one the
    # router cannot judge a command and stays telemetry-only.
    broker_config: str = ""
    # Offline field use: treat anyone who reaches this router as a pilot.
    # Physical proximity is the authorisation. Deliberately explicit, because
    # it is the wrong answer anywhere a network can reach.
    trust_local: bool = False
    # Cameras this companion publishes, as CameraSpec dicts. The companion
    # knows what is physically plugged into it; the hub does not, so the
    # aircraft declares its own cameras at registration rather than someone
    # keeping a roster in sync by hand.
    cameras: list = field(default_factory=list)
    # Where to push video. Empty means "ask the hub at registration", which
    # is the normal case — the companion should not need the ground topology
    # baked into its config.
    video_publish_url: str = ""
    log_dir: str = "/var/lib/mavguard-router/logs"
    log_enabled: bool = True
    log_snapshot_interval_s: float = 5.0
    sim: bool = False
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

        self._broker: Broker | None = None
        self._clients: HubClientTransport | None = None
        self._control: HubControlServer | None = None
        self._ws = None

        # Validate cameras at construction, not at first frame: a bad encoder
        # profile should stop the router starting with a clear message, not
        # surface an hour later as a black rectangle on the ground.
        self._cameras: list[CameraSpec] = [
            CameraSpec.from_dict(c) if isinstance(c, dict) else c
            for c in (config.cameras or [])
        ]
        for cam in self._cameras:
            cam.validate()
        self._video: VideoManager | None = None

        self._decoder = TelemetryDecoder()
        self._telem_buf = bytearray()
        log_cfg = LogConfig(
            enabled=config.log_enabled,
            directory=config.log_dir,
            snapshot_interval_s=config.log_snapshot_interval_s,
        )
        device_id = config.agent_id or config.name or "local"
        self._flight_log = DeviceLog(device_id, log_cfg)

    async def _start_video(self, reply: dict) -> None:
        """Bring the encoders up once the hub has told us where to publish.

        Started after attachment rather than at boot so a companion that
        cannot reach the ground is not burning CPU encoding frames nobody can
        watch — and so the hub, not the aircraft, owns the ground topology.
        """
        if not self._cameras or self._video is not None:
            return
        base = (self._config.video_publish_url
                or reply.get("video_publish_url", ""))
        if not base:
            log.warning(
                "%d camera(s) configured but the hub offered no publish URL "
                "and none is set locally — video is off.", len(self._cameras))
            return
        path = reply.get("device_id") or self._config.agent_id or "device"
        self._video = VideoManager(self._cameras, base, path)
        await self._video.start()

    async def _stop_video(self) -> None:
        if self._video:
            await self._video.stop()
            self._video = None

    @property
    def stats(self) -> dict:
        return {"sent": self._sent, "received": self._received,
                "dropped": self._dropped}

    def _broker_config(self) -> MavguardConfig | None:
        """The security posture this router enforces, or None for none."""
        cfg = self._config
        if cfg.broker_config:
            return load_config(Path(cfg.broker_config))
        if cfg.trust_local:
            mc = MavguardConfig()
            mc.security.tier = "minimal"
            mc.protocol.default_role = "pilot"
            log.warning("trust-local: anyone who reaches this router is a "
                        "pilot. Correct beside the aircraft, wrong anywhere "
                        "a network can reach it.")
            return mc
        return None

    async def run(self) -> None:
        self._running = True
        self._source = build_source(self._config.source)

        broker_cfg = self._broker_config()
        if broker_cfg is not None:
            # The broker owns the source: it needs to gate what reaches the
            # flight controller, which it cannot do from beside the pipe.
            self._broker = Broker(broker_cfg)
            self._clients = HubClientTransport(self._send_binary)
            self._control = HubControlServer(self._send_text,
                                             self._broker._on_control_message)
            fc_transport = SourceFcTransport(self._source)
            fc_transport.add_tap(self._record_vehicle_data)
            self._broker.inject(fc=fc_transport,
                                clients=[self._clients],
                                control=self._control)
            await self._broker.start()
            log.info("Enforcing authority locally (%s tier, default role %s)",
                     broker_cfg.security.tier, broker_cfg.protocol.default_role)
        else:
            await self._source.start(self._on_local_data)
            log.warning("No broker config and --trust-local not set: this "
                        "router enforces nothing, so the hub will keep the "
                        "link telemetry-only.")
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
        await self._stop_video()
        if self._broker:
            await self._broker.stop()     # also stops the source it owns
            self._broker = None
            self._source = None
        elif self._source:
            await self._source.stop()
            self._source = None
        self._flight_log.close()

    # ── local telemetry recording ──────────────────────────────

    def _record_vehicle_data(self, data: bytes) -> None:
        """Decode and log telemetry from the vehicle, independent of the hub."""
        import time as _time
        self._telem_buf.extend(data)
        now = _time.time()
        for frame, msg_id in extract_frames(self._telem_buf):
            for event in self._decoder.feed(frame, msg_id, now):
                kind = event.pop("event")
                self._flight_log.write_event(kind, event, now)
        self._flight_log.maybe_snapshot(self._decoder.state.summary(), now)

    # ── local vehicle → queue ────────────────────────────────────

    def _on_local_data(self, data: bytes) -> None:
        self._received += len(data)
        self._record_vehicle_data(data)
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
                        "sim": self._config.sim,
                        "capabilities": (["authority"] if self._broker
                                         else []) + (["video"] if self._cameras
                                                     else []),
                        "cameras": [c.to_dict() for c in self._cameras],
                        **self._config.extra,
                    })

                    reply = await asyncio.wait_for(ws.receive_json(), timeout=15)
                    if reply.get("op") != "registered":
                        log.error("Hub refused registration: %s",
                                  reply.get("reason", reply))
                        return False
                    log.info("Attached to hub as device %r", reply.get("device_id"))
                    self._flight_log.write_event("hub_link_up", {
                        "hub": self._config.hub_url,
                        "device_id": reply.get("device_id", ""),
                    })
                    policy = reply.get("policy")
                    if policy and self._broker:
                        self._broker.apply_policy(policy)
                        log.info("Applied hub policy on registration")
                    await self._start_video(reply)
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

    # ── hub link plumbing ────────────────────────────────────────

    async def _send_binary(self, data: bytes) -> bool:
        ws = self._ws
        if ws is None or ws.closed:
            return False
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await ws.send_bytes(data)
            self._sent += len(data)
            return True
        return False

    async def _send_text(self, msg: dict) -> bool:
        ws = self._ws
        if ws is None or ws.closed:
            return False
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await ws.send_json(msg)
            return True
        return False

    async def _pump(self, ws) -> None:
        """Carry the hub link until it drops."""
        self._ws = ws

        # Without a broker the router is a plain pipe: everything the vehicle
        # says goes up, and the hub refuses to send anything down.
        upstream = None
        if self._broker is None:
            async def pipe():
                try:
                    while True:
                        data = await self._queue.get()
                        if ws.closed:
                            return
                        await ws.send_bytes(bytes([0x00]) + data)
                        self._sent += len(data)
                except (asyncio.CancelledError, ConnectionResetError):
                    return

            upstream = asyncio.create_task(pipe())

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await self._on_hub_binary(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await self._on_hub_text(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            if upstream:
                upstream.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await upstream
            # Browsers are gone with the link. Telling the broker means an
            # owner who dropped starts its disconnect timer rather than
            # holding the aircraft forever.
            if self._clients:
                self._clients.drop_all()
            self._ws = None
        self._flight_log.write_event("hub_link_down")
        log.warning("Hub link closed")

    async def _on_hub_binary(self, frame: bytes) -> None:
        if self._broker is None or self._clients is None:
            return                      # telemetry-only: nothing comes down
        client_id, data = decode(frame)
        if not data:
            return
        # Unattributed commands cannot be judged, so they are not accepted.
        if client_id is None:
            log.debug("Dropping unattributed inbound frame")
            return
        self._clients.client_data(client_id, data)

    async def _on_hub_text(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        op = msg.get("op")

        if op == "control" and self._control:
            await self._control.handle(msg.get("ctrl_id") or "",
                                       msg.get("msg") or {})
        elif op == "config_update" and self._broker:
            policy = msg.get("policy") or {}
            self._broker.apply_policy(policy)
            log.info("Applied live policy update from hub")
        elif op == "client_open" and self._clients:
            self._clients.client_opened(msg.get("client_id", ""))
        elif op == "client_close" and self._clients:
            self._clients.client_closed(msg.get("client_id", ""))
