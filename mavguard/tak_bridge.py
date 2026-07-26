"""PyTAK bridge: MAVLink telemetry → CoT XML → TAK Server.

Situational awareness only — broadcasts drone position/attitude as
Cursor on Target events. C2 goes direct from ATAK to mavguard's
control channel.

Subscribes to the broker's FC telemetry stream and emits CoT at a
configurable rate (default 1 Hz). Each drone appears on ATAK as a
UAV icon with callsign, altitude, heading, and speed.

CoT type: a-f-A-M-H-Q (Atom / Friend / Air / Military / Rotary-wing / UAV)
"""

from __future__ import annotations

import asyncio
import logging
import math
import socket
import struct
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone

log = logging.getLogger(__name__)


@dataclass
class TakConfig:
    enabled: bool = False
    server_host: str = "192.0.2.103"
    server_port: int = 8089
    protocol: str = "tcp"  # tcp or udp
    callsign: str = "MAVGUARD-1"
    cot_type: str = "a-f-A-M-H-Q"
    stale_seconds: int = 30
    rate_hz: float = 1.0
    uid: str = ""  # auto-generated if empty


@dataclass
class DroneState:
    lat: float = 0.0
    lon: float = 0.0
    alt_msl: float = 0.0
    alt_agl: float = 0.0
    heading: float = 0.0
    speed: float = 0.0
    vx: float = 0.0
    vy: float = 0.0
    vz: float = 0.0
    roll: float = 0.0
    pitch: float = 0.0
    yaw: float = 0.0
    battery_pct: int = -1
    armed: bool = False
    flight_mode: str = ""
    satellites: int = 0
    fix_type: int = 0
    last_update: float = 0.0

    def is_valid(self) -> bool:
        return self.lat != 0.0 or self.lon != 0.0


# MAVLink message IDs we extract telemetry from
GPS_RAW_INT = 24
GLOBAL_POSITION_INT = 33
ATTITUDE = 30
VFR_HUD = 74
SYS_STATUS = 1
HEARTBEAT = 0


class TakBridge:
    def __init__(self, config: TakConfig):
        self._config = config
        self._state = DroneState()
        self._uid = config.uid or f"mavguard-{config.callsign.lower().replace(' ', '-')}"
        self._socket: socket.socket | None = None
        self._connected = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if not self._config.enabled:
            log.info("TAK bridge disabled")
            return

        self._connect()
        self._task = asyncio.create_task(self._broadcast_loop())
        log.info(
            "TAK bridge started: %s:%d (%s) callsign=%s rate=%.1f Hz",
            self._config.server_host,
            self._config.server_port,
            self._config.protocol,
            self._config.callsign,
            self._config.rate_hz,
        )

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._socket:
            self._socket.close()
        log.info("TAK bridge stopped")

    def _connect(self) -> None:
        try:
            if self._config.protocol == "udp":
                self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            else:
                self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self._socket.settimeout(5.0)
                self._socket.connect((self._config.server_host, self._config.server_port))
                self._socket.settimeout(None)
            self._connected = True
        except OSError:
            log.warning("TAK bridge: failed to connect to %s:%d", self._config.server_host, self._config.server_port)
            self._connected = False

    def update_from_mavlink(self, msg_id: int, payload: bytes, payload_start: int) -> None:
        """Extract telemetry from a parsed MAVLink frame's payload."""
        try:
            if msg_id == GLOBAL_POSITION_INT:
                self._parse_global_position_int(payload, payload_start)
            elif msg_id == GPS_RAW_INT:
                self._parse_gps_raw_int(payload, payload_start)
            elif msg_id == ATTITUDE:
                self._parse_attitude(payload, payload_start)
            elif msg_id == VFR_HUD:
                self._parse_vfr_hud(payload, payload_start)
            elif msg_id == SYS_STATUS:
                self._parse_sys_status(payload, payload_start)
            elif msg_id == HEARTBEAT:
                self._parse_heartbeat(payload, payload_start)
        except (struct.error, IndexError):
            pass

    def _parse_global_position_int(self, payload: bytes, start: int) -> None:
        # time_boot_ms(u32), lat(i32), lon(i32), alt(i32), relative_alt(i32),
        # vx(i16), vy(i16), vz(i16), hdg(u16)
        if start + 28 > len(payload):
            return
        _, lat, lon, alt, rel_alt, vx, vy, vz, hdg = struct.unpack_from(
            "<IiiiihhhH", payload, start
        )
        self._state.lat = lat / 1e7
        self._state.lon = lon / 1e7
        self._state.alt_msl = alt / 1000.0
        self._state.alt_agl = rel_alt / 1000.0
        self._state.vx = vx / 100.0
        self._state.vy = vy / 100.0
        self._state.vz = vz / 100.0
        if hdg != 65535:
            self._state.heading = hdg / 100.0
        self._state.speed = math.sqrt(self._state.vx**2 + self._state.vy**2)
        self._state.last_update = time.monotonic()

    def _parse_gps_raw_int(self, payload: bytes, start: int) -> None:
        # time_usec(u64), fix_type(u8), lat(i32), lon(i32), alt(i32),
        # eph(u16), epv(u16), vel(u16), cog(u16), satellites_visible(u8)
        if start + 30 > len(payload):
            return
        _, fix_type, lat, lon, alt, _, _, _, _, sats = struct.unpack_from(
            "<QBiiIHHHHB", payload, start
        )
        self._state.fix_type = fix_type
        self._state.satellites = sats
        if fix_type >= 2 and self._state.lat == 0.0:
            self._state.lat = lat / 1e7
            self._state.lon = lon / 1e7
            self._state.alt_msl = alt / 1000.0

    def _parse_attitude(self, payload: bytes, start: int) -> None:
        # time_boot_ms(u32), roll(f), pitch(f), yaw(f), ...
        if start + 16 > len(payload):
            return
        _, roll, pitch, yaw = struct.unpack_from("<Ifff", payload, start)
        self._state.roll = math.degrees(roll)
        self._state.pitch = math.degrees(pitch)
        self._state.yaw = math.degrees(yaw)

    def _parse_vfr_hud(self, payload: bytes, start: int) -> None:
        # airspeed(f), groundspeed(f), heading(i16), throttle(u16), alt(f), climb(f)
        if start + 20 > len(payload):
            return
        _, groundspeed, heading, _, _, _ = struct.unpack_from("<ffhHff", payload, start)
        self._state.speed = groundspeed
        self._state.heading = heading % 360

    def _parse_sys_status(self, payload: bytes, start: int) -> None:
        # ..., voltage_battery(u16), current_battery(i16), battery_remaining(i8) at offset 28
        if start + 31 > len(payload):
            return
        battery_remaining = struct.unpack_from("<b", payload, start + 30)[0]
        if battery_remaining >= 0:
            self._state.battery_pct = battery_remaining

    def _parse_heartbeat(self, payload: bytes, start: int) -> None:
        # custom_mode(u32), type(u8), autopilot(u8), base_mode(u8), system_status(u8), mavlink_version(u8)
        if start + 9 > len(payload):
            return
        custom_mode, _, _, base_mode, _, _ = struct.unpack_from("<IBBBBB", payload, start)
        self._state.armed = bool(base_mode & 0x80)
        self._state.flight_mode = str(custom_mode)

    def _build_cot(self) -> str:
        now = datetime.now(timezone.utc)
        stale = datetime.fromtimestamp(
            now.timestamp() + self._config.stale_seconds, tz=timezone.utc
        )

        time_fmt = "%Y-%m-%dT%H:%M:%S.%fZ"

        event = ET.Element("event")
        event.set("version", "2.0")
        event.set("uid", self._uid)
        event.set("type", self._config.cot_type)
        event.set("how", "m-g")  # machine-generated
        event.set("time", now.strftime(time_fmt))
        event.set("start", now.strftime(time_fmt))
        event.set("stale", stale.strftime(time_fmt))

        point = ET.SubElement(event, "point")
        point.set("lat", f"{self._state.lat:.7f}")
        point.set("lon", f"{self._state.lon:.7f}")
        point.set("hae", f"{self._state.alt_msl:.1f}")
        point.set("ce", "10.0")
        point.set("le", "10.0")

        detail = ET.SubElement(event, "detail")

        contact = ET.SubElement(detail, "contact")
        contact.set("callsign", self._config.callsign)

        track = ET.SubElement(detail, "track")
        track.set("course", f"{self._state.heading:.1f}")
        track.set("speed", f"{self._state.speed:.1f}")

        remarks_parts = []
        if self._state.armed:
            remarks_parts.append("ARMED")
        remarks_parts.append(f"Mode:{self._state.flight_mode}")
        remarks_parts.append(f"Alt(AGL):{self._state.alt_agl:.0f}m")
        if self._state.battery_pct >= 0:
            remarks_parts.append(f"Batt:{self._state.battery_pct}%")
        remarks_parts.append(f"Sats:{self._state.satellites}")

        remarks = ET.SubElement(detail, "remarks")
        remarks.text = " | ".join(remarks_parts)

        # Sensor point of interest (optional, for gimbal tracking)
        # Could add <sensor> element if gimbal attitude is known

        return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(event, encoding="unicode")

    async def _broadcast_loop(self) -> None:
        interval = 1.0 / max(self._config.rate_hz, 0.1)
        try:
            while True:
                await asyncio.sleep(interval)

                if not self._state.is_valid():
                    continue

                if not self._connected:
                    self._connect()
                    if not self._connected:
                        continue

                cot_xml = self._build_cot()
                try:
                    data = cot_xml.encode("utf-8")
                    if self._config.protocol == "udp":
                        assert self._socket is not None
                        self._socket.sendto(
                            data,
                            (self._config.server_host, self._config.server_port),
                        )
                    else:
                        assert self._socket is not None
                        self._socket.sendall(data)
                except OSError:
                    log.warning("TAK bridge: send failed, reconnecting")
                    self._connected = False
                    if self._socket:
                        self._socket.close()
                        self._socket = None
        except asyncio.CancelledError:
            pass
