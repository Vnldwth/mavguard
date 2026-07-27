"""Lightweight MAVLink flight controller simulator.

Speaks enough of the MAVLink stream that mavguard — and any GCS behind it —
sees a plausible vehicle: heartbeats, GPS, attitude, battery drain, and
COMMAND_ACK responses to arm/disarm/mode/takeoff/land.

It is deliberately *not* a flight dynamics model. It flies a scripted pattern
so the map, ADI, and telemetry cards have real-looking data to render. For
protocol-level fidelity (missions, params, failsafes, EKF gating) run
ArduPilot SITL instead — see docker-compose.sitl.yml.

Two ways to run it:

    # Standalone, as a fake FC on a TCP port
    python -m mavguard.sim.fake_fc --port 5762 --pattern circle

    # Embedded in the broker, controlled from the web UI Settings panel
    [sim]
    enabled = true
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import struct
import time

log = logging.getLogger(__name__)

MAV_TYPE_QUADROTOR = 2
MAV_AUTOPILOT_ARDUPILOT = 3
MAV_STATE_STANDBY = 3
MAV_STATE_ACTIVE = 4
MAV_MODE_FLAG_SAFETY_ARMED = 0x80
MAV_MODE_FLAG_CUSTOM_MODE_ENABLED = 0x01

MODE_STABILIZE, MODE_AUTO, MODE_GUIDED = 0, 3, 4
MODE_ALT_HOLD, MODE_LOITER, MODE_RTL, MODE_LAND, MODE_POSHOLD = 2, 5, 6, 9, 16

MODE_NAMES = {
    MODE_STABILIZE: "STABILIZE", MODE_ALT_HOLD: "ALT_HOLD", MODE_AUTO: "AUTO",
    MODE_GUIDED: "GUIDED", MODE_LOITER: "LOITER", MODE_RTL: "RTL",
    MODE_LAND: "LAND", MODE_POSHOLD: "POSHOLD",
}

# CRC_EXTRA per message — required for a GCS to accept the frame.
CRC_EXTRA = {
    0: 50,    # HEARTBEAT
    1: 124,   # SYS_STATUS
    24: 24,   # GPS_RAW_INT
    30: 39,   # ATTITUDE
    33: 104,  # GLOBAL_POSITION_INT
    74: 20,   # VFR_HUD
    77: 143,  # COMMAND_ACK
    253: 83,  # STATUSTEXT
    20: 214,  # PARAM_REQUEST_READ
    21: 159,  # PARAM_REQUEST_LIST
    22: 220,  # PARAM_VALUE
    23: 168,  # PARAM_SET
    43: 132,  # MISSION_REQUEST_LIST
    44: 221,  # MISSION_COUNT
    45: 232,  # MISSION_CLEAR_ALL
    47: 153,  # MISSION_ACK
    51: 196,  # MISSION_REQUEST_INT
    73: 38,   # MISSION_ITEM_INT
}

# A small but representative parameter set. Enough that a GCS's search, type
# handling, and set/read-back round-trip are all exercised.
DEFAULT_PARAMS: dict[str, float] = {
    "SYSID_THISMAV": 1.0,
    "FRAME_CLASS": 1.0,
    "FRAME_TYPE": 1.0,
    "ARMING_CHECK": 1.0,
    "BATT_LOW_VOLT": 14.0,
    "BATT_CAPACITY": 5200.0,
    "FS_THR_ENABLE": 1.0,
    "FS_BATT_ENABLE": 2.0,
    "RTL_ALT": 1500.0,
    "RTL_SPEED": 0.0,
    "WPNAV_SPEED": 500.0,
    "WPNAV_RADIUS": 200.0,
    "WPNAV_ACCEL": 250.0,
    "ANGLE_MAX": 3000.0,
    "PILOT_SPEED_UP": 250.0,
    "LAND_SPEED": 50.0,
    "GPS_TYPE": 1.0,
    "COMPASS_USE": 1.0,
    "EK3_ENABLE": 1.0,
    "LOG_BITMASK": 176126.0,
}

MSG_COMMAND_LONG = 76
MSG_SET_MODE = 11
MSG_PARAM_REQUEST_LIST = 21
MSG_PARAM_REQUEST_READ = 20
MSG_PARAM_SET = 23
MSG_PARAM_VALUE = 22
MSG_MISSION_REQUEST_LIST = 43
MSG_MISSION_COUNT = 44
MSG_MISSION_CLEAR_ALL = 45
MSG_MISSION_ACK = 47
MSG_MISSION_REQUEST_INT = 51
MSG_MISSION_ITEM_INT = 73

CMD_NAV_TAKEOFF = 22
CMD_NAV_LAND = 21
CMD_DO_SET_MODE = 176
CMD_COMPONENT_ARM_DISARM = 400


def crc16_mcrf4xx(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        tmp = b ^ (crc & 0xFF)
        tmp = (tmp ^ (tmp << 4)) & 0xFF
        crc = ((crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)) & 0xFFFF
    return crc


def build_v2_frame(msg_id: int, payload: bytes, sys_id: int = 1,
                   comp_id: int = 1, seq: int = 0) -> bytes:
    """Pack a MAVLink v2 frame. No signing — mavguard forwards raw bytes."""
    header = struct.pack(
        "<BBBBBBBBBB",
        0xFD, len(payload), 0, 0, seq & 0xFF, sys_id, comp_id,
        msg_id & 0xFF, (msg_id >> 8) & 0xFF, (msg_id >> 16) & 0xFF,
    )
    crc = crc16_mcrf4xx(header[1:] + payload + bytes([CRC_EXTRA.get(msg_id, 0)]))
    return header + payload + struct.pack("<H", crc)


# ── Vehicle state ────────────────────────────────────────────────────


class DroneState:
    def __init__(self, lat: float, lon: float, alt: float):
        self.home_lat, self.home_lon = lat, lon
        self.lat, self.lon = lat, lon
        self.alt_msl = self.alt_agl = 0.0
        self.target_alt = alt
        self.heading = 0.0
        self.speed = 0.0
        self.vx = self.vy = self.vz = 0.0
        self.roll = self.pitch = self.yaw = 0.0
        self.armed = False
        self.mode = MODE_STABILIZE
        self.battery_pct = 100.0
        self.battery_mv = 16800
        self.satellites = 12
        self.fix_type = 3
        self.throttle = 0
        self.airspeed = 0.0
        self.climb = 0.0


# ── Flight patterns ──────────────────────────────────────────────────


class FlightPattern:
    name = "none"

    def update(self, s: DroneState, dt: float, t: float) -> None:
        raise NotImplementedError


class HoverPattern(FlightPattern):
    """Station-keep with the small drift a real GPS hold shows."""

    name = "hover"

    def update(self, s: DroneState, dt: float, t: float) -> None:
        s.lat = s.home_lat + 0.000006 * math.sin(t * 0.31)
        s.lon = s.home_lon + 0.000006 * math.cos(t * 0.23)
        s.heading = (t * 4) % 360
        s.speed = 0.3
        s.vx, s.vy = 0.1 * math.sin(t * 0.31), 0.1 * math.cos(t * 0.23)
        s.roll = 1.5 * math.sin(t * 0.5)
        s.pitch = 1.5 * math.cos(t * 0.4)
        s.throttle = 48
        s.airspeed = 0.2


class CirclePattern(FlightPattern):
    """Orbit the home point, banking into the turn."""

    name = "circle"

    def __init__(self, radius_m: float = 100.0, speed: float = 5.0):
        self.radius = max(radius_m, 5.0)
        self.speed = speed

    def update(self, s: DroneState, dt: float, t: float) -> None:
        omega = self.speed / self.radius
        angle = t * omega
        s.lat = s.home_lat + self.radius * math.cos(angle) / 111320
        s.lon = s.home_lon + self.radius * math.sin(angle) / (
            111320 * math.cos(math.radians(s.home_lat)))
        s.heading = (math.degrees(angle) + 90) % 360
        s.speed = self.speed
        s.vx = self.speed * math.cos(math.radians(s.heading))
        s.vy = self.speed * math.sin(math.radians(s.heading))
        s.roll = -math.degrees(math.atan(self.speed * omega / 9.81))
        s.pitch = -2.0
        s.throttle = 55
        s.airspeed = self.speed * 0.95


class SurveyPattern(FlightPattern):
    """Boustrophedon lawnmower — the shape a real mapping mission flies."""

    name = "survey"

    def __init__(self, width_m: float = 200.0, spacing_m: float = 40.0,
                 speed: float = 8.0):
        self.width = width_m
        self.spacing = spacing_m
        self.speed = speed
        self._legs = max(int(width_m / spacing_m), 2)

    def update(self, s: DroneState, dt: float, t: float) -> None:
        leg_time = self.width / self.speed
        turn_time = self.spacing / self.speed
        cycle = leg_time + turn_time
        total = self._legs * cycle
        phase = t % total
        leg = int(phase // cycle)
        within = phase - leg * cycle

        across = leg * self.spacing - self.width / 2
        if within < leg_time:
            frac = within / leg_time
            along = (frac if leg % 2 == 0 else 1 - frac) * self.width - self.width / 2
            s.heading = 0.0 if leg % 2 == 0 else 180.0
            s.speed = self.speed
        else:
            along = (self.width / 2) if leg % 2 == 0 else (-self.width / 2)
            across += self.spacing * (within - leg_time) / turn_time
            s.heading = 90.0
            s.speed = self.speed * 0.6

        s.lat = s.home_lat + along / 111320
        s.lon = s.home_lon + across / (111320 * math.cos(math.radians(s.home_lat)))
        s.vx = s.speed * math.cos(math.radians(s.heading))
        s.vy = s.speed * math.sin(math.radians(s.heading))
        s.roll = 0.0
        s.pitch = -4.0
        s.throttle = 52
        s.airspeed = s.speed


class FigureEightPattern(FlightPattern):
    """Lemniscate — exercises heading wrap through all four quadrants."""

    name = "figure8"

    def __init__(self, size_m: float = 120.0, speed: float = 6.0):
        self.size = size_m
        self.speed = speed

    def update(self, s: DroneState, dt: float, t: float) -> None:
        omega = self.speed / self.size
        a = t * omega
        dn = self.size * math.sin(a)
        de = self.size * math.sin(a) * math.cos(a)
        s.lat = s.home_lat + dn / 111320
        s.lon = s.home_lon + de / (111320 * math.cos(math.radians(s.home_lat)))

        vn = self.size * omega * math.cos(a)
        ve = self.size * omega * math.cos(2 * a)
        s.heading = math.degrees(math.atan2(ve, vn)) % 360
        s.speed = math.hypot(vn, ve)
        s.vx, s.vy = vn, ve
        s.roll = 20 * math.cos(2 * a)
        s.pitch = -3.0
        s.throttle = 56
        s.airspeed = s.speed


PATTERNS: dict[str, type[FlightPattern]] = {
    "hover": HoverPattern,
    "circle": CirclePattern,
    "survey": SurveyPattern,
    "figure8": FigureEightPattern,
}


def make_pattern(name: str, speed: float = 5.0, radius: float = 100.0) -> FlightPattern:
    if name == "circle":
        return CirclePattern(radius, speed)
    if name == "survey":
        return SurveyPattern(radius * 2, radius / 2.5, speed)
    if name == "figure8":
        return FigureEightPattern(radius, speed)
    return HoverPattern()


# ── The simulator ────────────────────────────────────────────────────


class SimulatedFC:
    """A fake flight controller listening on TCP, speaking MAVLink v2.

    Start/stop is idempotent so the web UI can toggle it freely.
    """

    def __init__(self, port: int = 5762, bind: str = "127.0.0.1",
                 lat: float = 33.4445, lon: float = -117.5843,
                 alt: float = 50.0, pattern: str = "circle",
                 speed: float = 5.0, radius: float = 100.0,
                 sys_id: int = 1):
        self.port = port
        self.bind = bind
        self.sys_id = sys_id
        self.pattern_name = pattern
        self.speed = speed
        self.radius = radius

        self._state = DroneState(lat, lon, alt)
        self._pattern = make_pattern(pattern, speed, radius)
        self._server: asyncio.Server | None = None
        self._task: asyncio.Task | None = None
        self._clients: dict[str, asyncio.StreamWriter] = {}
        self._seq = 0
        self._t0 = 0.0
        self._running = False
        self._counter = 0

        self._params: dict[str, float] = dict(DEFAULT_PARAMS)
        self._mission: list[dict] = []
        # Mission upload is a handshake, not a dump: the vehicle asks for each
        # item in turn. Track the in-progress upload per client.
        self._upload: dict[str, dict] = {}

    # ── lifecycle ────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return self._running

    async def start(self) -> None:
        if self._running:
            return
        self._server = await asyncio.start_server(
            self._on_client, self.bind, self.port)
        self._t0 = time.monotonic()
        self._running = True
        self._task = asyncio.create_task(self._telemetry_loop())
        log.info("Sim FC listening on %s:%d (%s)", self.bind, self.port,
                 self.pattern_name)

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for w in list(self._clients.values()):
            w.close()
        self._clients.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        log.info("Sim FC stopped")

    # ── runtime controls (driven from the UI) ────────────────────

    def set_pattern(self, name: str) -> None:
        if name not in PATTERNS:
            raise ValueError(f"unknown pattern: {name}")
        self.pattern_name = name
        self._pattern = make_pattern(name, self.speed, self.radius)
        log.info("Sim pattern → %s", name)

    def set_speed(self, speed: float) -> None:
        self.speed = max(0.5, min(speed, 30.0))
        self._pattern = make_pattern(self.pattern_name, self.speed, self.radius)

    def set_radius(self, radius: float) -> None:
        self.radius = max(10.0, min(radius, 2000.0))
        self._pattern = make_pattern(self.pattern_name, self.speed, self.radius)

    def set_home(self, lat: float, lon: float) -> None:
        self._state.home_lat, self._state.home_lon = lat, lon
        self._state.lat, self._state.lon = lat, lon

    def set_armed(self, armed: bool) -> None:
        self._state.armed = armed
        self._state.mode = MODE_LOITER if armed else MODE_STABILIZE

    def set_battery(self, pct: float) -> None:
        self._state.battery_pct = max(0.0, min(pct, 100.0))

    def status(self) -> dict:
        s = self._state
        return {
            "running": self._running,
            "port": self.port,
            "bind": self.bind,
            "pattern": self.pattern_name,
            "speed": self.speed,
            "radius": self.radius,
            "clients": len(self._clients),
            "armed": s.armed,
            "mode": MODE_NAMES.get(s.mode, str(s.mode)),
            "lat": round(s.lat, 7),
            "lon": round(s.lon, 7),
            "alt": round(s.alt_agl, 1),
            "battery": round(s.battery_pct, 1),
            "patterns": list(PATTERNS),
            "mission_items": len(self._mission),
            "params": len(self._params),
        }

    # ── connections ──────────────────────────────────────────────

    async def _on_client(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        self._counter += 1
        peer = writer.get_extra_info("peername")
        cid = f"{peer[0]}:{peer[1]}" if peer else f"sim-{self._counter}"
        self._clients[cid] = writer
        log.info("Sim client connected: %s (%d total)", cid, len(self._clients))
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                self._handle_inbound(data, cid)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            self._clients.pop(cid, None)
            self._upload.pop(cid, None)
            writer.close()
            log.info("Sim client disconnected: %s", cid)

    def _handle_inbound(self, data: bytes, cid: str) -> None:
        i = 0
        n = len(data)
        while i < n:
            if data[i] == 0xFD and i + 12 <= n:
                plen = data[i + 1]
                if i + 12 + plen > n:
                    break
                msg_id = data[i + 7] | (data[i + 8] << 8) | (data[i + 9] << 16)
                self._dispatch(msg_id, data[i + 10:i + 10 + plen], cid)
                i += 12 + plen
            elif data[i] == 0xFE and i + 8 <= n:
                plen = data[i + 1]
                if i + 8 + plen > n:
                    break
                self._dispatch(data[i + 5], data[i + 6:i + 6 + plen], cid)
                i += 8 + plen
            else:
                i += 1

    def _dispatch(self, msg_id: int, payload: bytes, cid: str) -> None:
        s = self._state
        if msg_id == MSG_COMMAND_LONG and len(payload) >= 30:
            cmd = struct.unpack_from("<H", payload, 28)[0]
            p1 = struct.unpack_from("<f", payload, 0)[0]

            if cmd == CMD_COMPONENT_ARM_DISARM:
                arming = p1 > 0.5
                if arming and s.battery_pct < 5:
                    self._ack(cmd, 4, cid)  # DENIED — prearm
                    self._statustext("PreArm: Battery below minimum")
                    return
                s.armed = arming
                s.mode = MODE_LOITER if arming else MODE_STABILIZE
                log.info("Sim %s by %s", "ARMED" if arming else "DISARMED", cid)
                self._statustext("Armed" if arming else "Disarmed")
                self._ack(cmd, 0, cid)

            elif cmd == CMD_DO_SET_MODE:
                mode = int(struct.unpack_from("<f", payload, 4)[0])
                if mode in MODE_NAMES:
                    s.mode = mode
                    self._statustext(f"Mode {MODE_NAMES[mode]}")
                    self._ack(cmd, 0, cid)
                else:
                    self._ack(cmd, 4, cid)

            elif cmd == CMD_NAV_TAKEOFF:
                if not s.armed:
                    self._ack(cmd, 4, cid)
                    self._statustext("Takeoff denied: not armed")
                    return
                alt = struct.unpack_from("<f", payload, 24)[0]
                s.target_alt = alt if alt > 0 else 30.0
                s.mode = MODE_GUIDED
                self._statustext(f"Takeoff to {s.target_alt:.0f}m")
                self._ack(cmd, 0, cid)

            elif cmd == CMD_NAV_LAND:
                s.mode = MODE_LAND
                s.target_alt = 0.0
                self._statustext("Landing")
                self._ack(cmd, 0, cid)

            else:
                self._ack(cmd, 0, cid)

        elif msg_id == MSG_PARAM_REQUEST_LIST:
            self._send_param_list(cid)

        elif msg_id == MSG_PARAM_REQUEST_READ and len(payload) >= 20:
            # Wire layout is size-sorted: param_index (int16), target_system,
            # target_component, then the 16-byte name.
            name = payload[4:20].split(b"\x00")[0].decode("ascii", "replace")
            if name in self._params:
                idx = list(self._params).index(name)
                self._unicast(cid, self._param_value(name, self._params[name],
                                                     idx, len(self._params)))

        elif msg_id == MSG_PARAM_SET and len(payload) >= 23:
            value = struct.unpack_from("<f", payload, 0)[0]
            name = payload[6:22].split(b"\x00")[0].decode("ascii", "replace")
            if name in self._params:
                self._params[name] = value
                idx = list(self._params).index(name)
                log.info("Sim PARAM_SET %s = %s", name, value)
                # Echoing the stored value is what lets a GCS confirm the write
                # actually took, rather than assuming.
                self._broadcast(self._param_value(name, value, idx,
                                                  len(self._params)))
            else:
                log.info("Sim PARAM_SET rejected: unknown %r", name)

        elif msg_id == MSG_MISSION_REQUEST_LIST:
            self._unicast(cid, self._mission_count(len(self._mission)))

        elif msg_id == MSG_MISSION_COUNT and len(payload) >= 4:
            count = struct.unpack_from("<H", payload, 0)[0]
            if count == 0:
                self._mission = []
                self._unicast(cid, self._mission_ack(0))
                log.info("Sim mission cleared by %s", cid)
            else:
                self._upload[cid] = {"count": count, "items": [], "next": 0}
                self._unicast(cid, self._mission_request_int(0))

        elif msg_id == MSG_MISSION_REQUEST_INT and len(payload) >= 2:
            seq = struct.unpack_from("<H", payload, 0)[0]
            if 0 <= seq < len(self._mission):
                self._unicast(cid, self._mission_item_int(seq))

        elif msg_id == MSG_MISSION_ITEM_INT and len(payload) >= 37:
            self._on_mission_item(payload, cid)

        elif msg_id == MSG_MISSION_CLEAR_ALL:
            self._mission = []
            self._unicast(cid, self._mission_ack(0))
            log.info("Sim mission cleared by %s", cid)

        elif msg_id == MSG_SET_MODE and len(payload) >= 6:
            mode = struct.unpack_from("<I", payload, 0)[0]
            if mode in MODE_NAMES:
                s.mode = mode
                self._statustext(f"Mode {MODE_NAMES[mode]}")

    # ── outbound ─────────────────────────────────────────────────

    def _ack(self, command: int, result: int, cid: str) -> None:
        frame = build_v2_frame(
            77, struct.pack("<HBBBb", command, result, 255, 0, 0),
            self.sys_id, 1, self._next_seq())
        w = self._clients.get(cid)
        if w and not w.is_closing():
            try:
                w.write(frame)
            except (ConnectionResetError, BrokenPipeError):
                pass

    def _statustext(self, text: str, severity: int = 6) -> None:
        payload = struct.pack("<B50s", severity, text.encode()[:50])
        self._broadcast(build_v2_frame(253, payload, self.sys_id, 1,
                                       self._next_seq()))

    def _unicast(self, cid: str, frame: bytes) -> None:
        w = self._clients.get(cid)
        if w and not w.is_closing():
            try:
                w.write(frame)
            except (ConnectionResetError, BrokenPipeError):
                pass

    # ── parameter protocol ───────────────────────────────────────

    def _param_value(self, name: str, value: float, index: int,
                     count: int) -> bytes:
        payload = struct.pack("<fHH16sB", value, count, index,
                              name.encode("ascii")[:16], 9)  # 9 = REAL32
        return build_v2_frame(MSG_PARAM_VALUE, payload, self.sys_id, 1,
                              self._next_seq())

    def _send_param_list(self, cid: str) -> None:
        total = len(self._params)
        for i, (name, value) in enumerate(self._params.items()):
            self._unicast(cid, self._param_value(name, value, i, total))
        log.info("Sim sent %d params to %s", total, cid)

    # ── mission protocol ─────────────────────────────────────────

    def _mission_count(self, count: int) -> bytes:
        payload = struct.pack("<HBBB", count, 255, 190, 0)  # MAV_MISSION_TYPE_MISSION
        return build_v2_frame(MSG_MISSION_COUNT, payload, self.sys_id, 1,
                              self._next_seq())

    def _mission_request_int(self, seq: int) -> bytes:
        payload = struct.pack("<HBBB", seq, 255, 190, 0)
        return build_v2_frame(MSG_MISSION_REQUEST_INT, payload, self.sys_id, 1,
                              self._next_seq())

    def _mission_ack(self, result: int) -> bytes:
        payload = struct.pack("<BBBB", 255, 190, result, 0)
        return build_v2_frame(MSG_MISSION_ACK, payload, self.sys_id, 1,
                              self._next_seq())

    def _mission_item_int(self, seq: int) -> bytes:
        it = self._mission[seq]
        payload = struct.pack(
            "<ffffiifHHBBBBB",
            it["p1"], it["p2"], it["p3"], it["p4"],
            it["x"], it["y"], it["z"],
            seq, it["command"], 255, 190,
            it.get("frame", 3), it.get("current", 0), it.get("autocontinue", 1))
        return build_v2_frame(MSG_MISSION_ITEM_INT, payload, self.sys_id, 1,
                              self._next_seq())

    def _on_mission_item(self, payload: bytes, cid: str) -> None:
        """One item of an upload. The vehicle drives the handshake: it asks for
        seq N, stores what comes back, then asks for N+1 until it has them
        all. Out-of-order items are re-requested rather than accepted, which
        is what keeps a dropped frame from silently corrupting a mission."""
        up = self._upload.get(cid)
        if not up:
            self._unicast(cid, self._mission_ack(13))  # MAV_MISSION_ERROR
            return

        (p1, p2, p3, p4, x, y, z, seq, command,
         _ts, _tc, frame, current, autocont) = struct.unpack_from(
            "<ffffiifHHBBBBB", payload, 0)

        if seq != up["next"]:
            self._unicast(cid, self._mission_request_int(up["next"]))
            return

        up["items"].append({"p1": p1, "p2": p2, "p3": p3, "p4": p4,
                            "x": x, "y": y, "z": z, "command": command,
                            "frame": frame, "current": current,
                            "autocontinue": autocont})
        up["next"] += 1

        if up["next"] < up["count"]:
            self._unicast(cid, self._mission_request_int(up["next"]))
        else:
            self._mission = up["items"]
            self._upload.pop(cid, None)
            self._unicast(cid, self._mission_ack(0))  # MAV_MISSION_ACCEPTED
            log.info("Sim accepted a %d-item mission from %s",
                     len(self._mission), cid)
            self._statustext(f"Mission accepted: {len(self._mission)} items")

    def _broadcast(self, frame: bytes) -> None:
        dead = []
        for cid, w in self._clients.items():
            if w.is_closing():
                dead.append(cid)
                continue
            try:
                w.write(frame)
            except (ConnectionResetError, BrokenPipeError):
                dead.append(cid)
        for cid in dead:
            self._clients.pop(cid, None)

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) % 256
        return self._seq

    # ── integration + stream ─────────────────────────────────────

    async def _telemetry_loop(self) -> None:
        rate = 10
        dt = 1.0 / rate
        tick = 0
        try:
            while self._running:
                t = time.monotonic() - self._t0
                self._step(dt, t)

                self._broadcast(self._global_position_int())
                self._broadcast(self._attitude())
                self._broadcast(self._vfr_hud())
                if tick % rate == 0:
                    self._broadcast(self._heartbeat())
                    self._broadcast(self._sys_status())
                    self._broadcast(self._gps_raw_int())

                tick += 1
                await asyncio.sleep(dt)
        except asyncio.CancelledError:
            pass

    def _step(self, dt: float, t: float) -> None:
        s = self._state

        if not s.armed:
            s.speed = s.vx = s.vy = s.roll = s.pitch = 0.0
            s.throttle = 0
            s.airspeed = 0.0
            # Sink to the ground if we were flying when disarmed.
            s.alt_agl = max(0.0, s.alt_agl - 5.0 * dt)
            s.alt_msl = s.alt_agl
            s.vz = -5.0 if s.alt_agl > 0 else 0.0
            s.climb = s.vz
            s.yaw = math.radians(s.heading)
            return

        # Climb toward the commanded altitude at a bounded rate.
        target = 0.0 if s.mode == MODE_LAND else s.target_alt
        s.vz = max(-3.0, min(3.0, target - s.alt_agl))
        s.alt_agl = max(0.0, s.alt_agl + s.vz * dt)
        s.alt_msl = s.alt_agl
        s.climb = s.vz

        if s.mode == MODE_LAND and s.alt_agl <= 0.1:
            s.armed = False
            s.mode = MODE_STABILIZE
            self._statustext("Disarmed after land")

        # Only fly the pattern once we're actually off the ground.
        if s.alt_agl > 1.0 and s.mode != MODE_LAND:
            self._pattern.update(s, dt, t)
        else:
            s.speed = s.vx = s.vy = 0.0
            s.throttle = 60

        s.yaw = math.radians(s.heading)
        s.battery_pct = max(0.0, s.battery_pct - dt * 0.05)
        s.battery_mv = int(12600 + (s.battery_pct / 100) * 4200)

    # ── message builders ─────────────────────────────────────────

    def _heartbeat(self) -> bytes:
        s = self._state
        base = MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
        if s.armed:
            base |= MAV_MODE_FLAG_SAFETY_ARMED
        payload = struct.pack(
            "<IBBBBB", s.mode, MAV_TYPE_QUADROTOR, MAV_AUTOPILOT_ARDUPILOT,
            base, MAV_STATE_ACTIVE if s.armed else MAV_STATE_STANDBY, 3)
        return build_v2_frame(0, payload, self.sys_id, 1, self._next_seq())

    def _sys_status(self) -> bytes:
        s = self._state
        # Wire order is size-sorted: battery_remaining (int8) lands last, at
        # offset 30 — which is where every GCS parser looks for it.
        payload = struct.pack(
            "<IIIHHhHHHHHHb", 0x27FF, 0x27FF, 0x27FF, 300,
            s.battery_mv, int(s.throttle * 2) if s.armed else 0,
            0, 0, 0, 0, 0, 0, int(s.battery_pct))
        return build_v2_frame(1, payload, self.sys_id, 1, self._next_seq())

    def _gps_raw_int(self) -> bytes:
        s = self._state
        payload = struct.pack(
            "<QiiiHHHHBB", int(time.time() * 1e6),
            int(s.lat * 1e7), int(s.lon * 1e7), int(s.alt_msl * 1000),
            120, 80, int(s.speed * 100), int(s.heading * 100) % 36000,
            s.fix_type, s.satellites)
        return build_v2_frame(24, payload, self.sys_id, 1, self._next_seq())

    def _global_position_int(self) -> bytes:
        s = self._state
        payload = struct.pack(
            "<IiiiihhhH", int((time.monotonic() - self._t0) * 1000),
            int(s.lat * 1e7), int(s.lon * 1e7),
            int(s.alt_msl * 1000), int(s.alt_agl * 1000),
            int(s.vx * 100), int(s.vy * 100), int(s.vz * 100),
            int(s.heading * 100) % 36000)
        return build_v2_frame(33, payload, self.sys_id, 1, self._next_seq())

    def _attitude(self) -> bytes:
        s = self._state
        payload = struct.pack(
            "<Iffffff", int((time.monotonic() - self._t0) * 1000),
            math.radians(s.roll), math.radians(s.pitch), s.yaw, 0.0, 0.0, 0.0)
        return build_v2_frame(30, payload, self.sys_id, 1, self._next_seq())

    def _vfr_hud(self) -> bytes:
        s = self._state
        payload = struct.pack(
            "<ffffhH", s.airspeed, s.speed, s.alt_msl, s.climb,
            int(s.heading) % 360, s.throttle)
        return build_v2_frame(74, payload, self.sys_id, 1, self._next_seq())


# ── standalone entry point ───────────────────────────────────────────


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Fake MAVLink flight controller")
    p.add_argument("--port", type=int, default=5762)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--lat", type=float, default=33.4445,
               help="home latitude (default: Richard T. Steed Memorial Park, San Clemente CA)")
    p.add_argument("--lon", type=float, default=-117.5843)
    p.add_argument("--alt", type=float, default=50.0)
    p.add_argument("--pattern", choices=list(PATTERNS), default="circle")
    p.add_argument("--speed", type=float, default=5.0)
    p.add_argument("--radius", type=float, default=100.0)
    p.add_argument("--armed", action="store_true",
                   help="start armed and airborne")
    args = p.parse_args()

    sim = SimulatedFC(port=args.port, bind=args.bind, lat=args.lat,
                      lon=args.lon, alt=args.alt, pattern=args.pattern,
                      speed=args.speed, radius=args.radius)
    if args.armed:
        sim.set_armed(True)
        sim._state.alt_agl = sim._state.alt_msl = args.alt

    async def run() -> None:
        await sim.start()
        try:
            while True:
                await asyncio.sleep(3600)
        finally:
            await sim.stop()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("Shutting down")


if __name__ == "__main__":
    main()
