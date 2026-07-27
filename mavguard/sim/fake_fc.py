"""MAVLink flight controller simulator with a real flight model.

Position is integrated from velocity, so the aircraft behaves like an
aircraft: it accelerates to a bounded speed, turns at a bounded rate,
decelerates into a waypoint, climbs at a sane rate, lands where it happens
to be, and continues from there when you arm it again.

That last part is the point. This used to place the vehicle on a parametric
curve indexed by wall-clock time, which meant landing and re-arming made it
reappear wherever the curve had drifted to in the meantime.

Deliberate departures from realism, and only these:

  - The battery never drains. A demo or an overnight soak should not end on
    a flat pack.
  - No wind, no sensor noise, no EKF. Attitude follows from the acceleration
    needed to hold a velocity rather than from a rate controller.

For deeper protocol fidelity — failsafes, EKF gating, real ArduPilot
behaviour — run SITL instead; see docker-compose.sitl.yml.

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

# ── Vehicle limits ───────────────────────────────────────────────────
# Roughly ArduCopter defaults for a small multirotor. The point is that the
# aircraft obeys them: it accelerates, it has a turn rate, it arrives at a
# waypoint by decelerating into it. Nothing teleports.

MAX_SPEED = 5.0          # m/s   WPNAV_SPEED
MAX_ACCEL = 2.5          # m/s²  WPNAV_ACCEL
MAX_CLIMB = 2.5          # m/s   PILOT_SPEED_UP
MAX_DESCENT = 1.5        # m/s   descent is slower than climb
LAND_SPEED = 0.5         # m/s   final metres, LAND_SPEED
LAND_SLOW_ALT = 10.0     # m     where the descent eases off
MAX_YAW_RATE = 90.0      # deg/s
WP_RADIUS = 2.0          # m     WPNAV_RADIUS
RTL_ALT = 15.0           # m     climb to this before returning
GRAVITY = 9.80665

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
    """Where the aircraft is and what it is doing.

    Position is integrated from velocity, never assigned from a curve — that
    is what makes landing somewhere and taking off again continue from where
    you left it rather than jumping.
    """

    def __init__(self, lat: float, lon: float, alt: float):
        self.home_lat, self.home_lon = lat, lon
        self.lat, self.lon = lat, lon
        self.alt_agl = 0.0
        self.alt_msl = 0.0

        # Velocity in the local NED frame, m/s. vd is positive *down*, which
        # is what MAVLink expects on the wire.
        self.vn = self.ve = self.vd = 0.0

        self.heading = 0.0
        self.roll = self.pitch = self.yaw = 0.0

        self.armed = False
        self.mode = MODE_STABILIZE

        # Where guidance is trying to get to. None means hold position.
        self.target_lat: float | None = None
        self.target_lon: float | None = None
        self.target_alt = alt
        self.mission_index = 0

        self.battery_pct = 100.0
        self.battery_mv = 16800
        self.satellites = 12
        self.fix_type = 3
        self.throttle = 0

    # Derived, for the message builders.
    @property
    def speed(self) -> float:
        return math.hypot(self.vn, self.ve)

    @property
    def climb(self) -> float:
        return -self.vd

    @property
    def airspeed(self) -> float:
        return self.speed


# ── Flight patterns ──────────────────────────────────────────────────
#
# A pattern is a set of waypoints, not a curve the aircraft is placed on.
# The vehicle flies them with the same guidance it uses for an uploaded
# mission, so it accelerates, banks, arrives, and — crucially — carries on
# from wherever it actually is rather than from wherever a clock says.

def _wp(lat: float, lon: float, alt: float, command: int = 16) -> dict:
    return {"p1": 0.0, "p2": 0.0, "p3": 0.0, "p4": 0.0,
            "x": int(lat * 1e7), "y": int(lon * 1e7), "z": alt,
            "command": command, "frame": 3, "current": 0, "autocontinue": 1}


def _offset(lat: float, lon: float, dn: float, de: float) -> tuple[float, float]:
    return (lat + dn / 111320.0,
            lon + de / (111320.0 * math.cos(math.radians(lat))))


def pattern_mission(name: str, lat: float, lon: float, radius: float,
                    alt: float) -> list[dict]:
    """Waypoints for a named pattern, centred on home."""
    pts: list[tuple[float, float]] = []

    if name == "hover":
        pts = [(0.0, 0.0)]
    elif name == "circle":
        n = 12
        pts = [(radius * math.cos(2 * math.pi * i / n),
                radius * math.sin(2 * math.pi * i / n)) for i in range(n)]
    elif name == "figure8":
        n = 16
        for i in range(n):
            a = 2 * math.pi * i / n
            pts.append((radius * math.sin(a), radius * math.sin(a) * math.cos(a)))
    elif name == "survey":
        width, spacing = radius * 2, max(radius / 2.5, 10.0)
        legs = max(int(width / spacing), 2)
        for leg in range(legs):
            across = leg * spacing - width / 2
            along = width / 2 if leg % 2 else -width / 2
            pts.append((along, across))
            pts.append((-along, across))
    else:
        pts = [(0.0, 0.0)]

    mission = []
    for dn, de in pts:
        wlat, wlon = _offset(lat, lon, dn, de)
        mission.append(_wp(wlat, wlon, alt))
    return mission


PATTERNS: dict[str, str] = {
    "hover": "Hold station over home",
    "circle": "Orbit home",
    "survey": "Boustrophedon lawnmower",
    "figure8": "Lemniscate",
}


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
        """Load a pattern as a mission and fly it.

        Patterns used to be parametric curves the aircraft was placed on,
        indexed by wall-clock time — which is why landing and re-arming made
        it reappear somewhere else. They are waypoints now, flown by the same
        guidance as any other plan.
        """
        if name not in PATTERNS:
            raise ValueError(f"unknown pattern: {name}")
        self.pattern_name = name
        self._mission = pattern_mission(name, self._state.home_lat,
                                        self._state.home_lon, self.radius,
                                        self._state.target_alt or 30.0)
        self._state.mission_index = 0
        log.info("Sim pattern → %s (%d waypoints)", name, len(self._mission))

    def set_speed(self, speed: float) -> None:
        self.speed = max(0.5, min(speed, 30.0))

    def set_radius(self, radius: float) -> None:
        self.radius = max(10.0, min(radius, 2000.0))
        # Resize the flown pattern to match.
        if self._mission:
            self.set_pattern(self.pattern_name)

    def set_home(self, lat: float, lon: float) -> None:
        self._state.home_lat, self._state.home_lon = lat, lon
        self._state.lat, self._state.lon = lat, lon

    def set_armed(self, armed: bool) -> None:
        """Arm or disarm out of band (the web UI's Simulator panel).

        Arming puts the motors on, not the aircraft in the air. Use fly() to
        get it airborne and moving.
        """
        self._state.armed = armed
        if armed:
            self._state.mode = MODE_LOITER
            self._state.mission_index = 0
        else:
            self._state.mode = MODE_STABILIZE
            self._state.vn = self._state.ve = self._state.vd = 0.0

    def fly(self, alt: float | None = None) -> None:
        """Arm, take off, and start the loaded pattern — for a demo instance
        that should show something moving without anyone commanding it."""
        s = self._state
        s.armed = True
        s.target_alt = alt or s.target_alt or 30.0
        if not self._mission:
            self._mission = pattern_mission(self.pattern_name, s.home_lat,
                                            s.home_lon, self.radius,
                                            s.target_alt)
        s.mission_index = 0
        s.mode = MODE_AUTO
        log.info("Sim flying %s at %.0fm", self.pattern_name, s.target_alt)

    def set_battery(self, pct: float) -> None:
        """Battery is infinite by design — the one deliberate departure from
        realism, so a demo or a long soak test never ends on a flat pack.
        Everything else obeys the flight model."""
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
                force = len(payload) >= 8 and \
                    struct.unpack_from("<f", payload, 4)[0] == 21196.0

                if arming:
                    if s.armed:
                        self._ack(cmd, 0, cid)
                        return
                    if s.fix_type < 3 or s.satellites < 6:
                        self._ack(cmd, 4, cid)
                        self._statustext("PreArm: Need 3D Fix")
                        return
                    s.armed = True
                    # Arming does not put you in the air. You are on the
                    # ground, motors spinning, until something commands a
                    # climb — which is why re-arming after a landing used to
                    # look like teleporting.
                    s.mode = MODE_LOITER
                    s.target_lat = s.target_lon = None
                    s.mission_index = 0
                    log.info("Sim ARMED by %s at %.6f,%.6f", cid, s.lat, s.lon)
                    self._statustext("Armed")
                    self._ack(cmd, 0, cid)
                    return

                # Disarming in flight drops the aircraft, so ArduCopter
                # refuses it without the magic force value.
                if s.alt_agl > 0.5 and not force:
                    self._ack(cmd, 4, cid)
                    self._statustext("Disarm: vehicle is airborne")
                    return
                s.armed = False
                s.mode = MODE_STABILIZE
                log.info("Sim DISARMED by %s", cid)
                self._statustext("Disarmed")
                self._ack(cmd, 0, cid)

            elif cmd == CMD_DO_SET_MODE:
                mode = int(struct.unpack_from("<f", payload, 4)[0])
                if mode in MODE_NAMES:
                    self._enter_mode(s, mode)
                    self._ack(cmd, 0, cid)
                else:
                    self._ack(cmd, 4, cid)

            elif cmd == CMD_NAV_TAKEOFF:
                if not s.armed:
                    self._ack(cmd, 4, cid)
                    self._statustext("Takeoff denied: not armed")
                    return
                if s.alt_agl > 1.0:
                    self._ack(cmd, 4, cid)
                    self._statustext("Takeoff denied: already flying")
                    return
                alt = struct.unpack_from("<f", payload, 24)[0]
                # Climb from where we are — not from where a curve says.
                s.target_lat, s.target_lon = s.lat, s.lon
                s.target_alt = alt if alt > 0 else 30.0
                s.mode = MODE_GUIDED
                self._statustext(f"Takeoff to {s.target_alt:.0f}m")
                self._ack(cmd, 0, cid)

            elif cmd == CMD_NAV_LAND:
                s.mode = MODE_LAND
                s.target_lat, s.target_lon = s.lat, s.lon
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
                self._enter_mode(s, mode)

    def _enter_mode(self, s: DroneState, mode: int) -> None:
        if mode == MODE_AUTO:
            s.mission_index = 0        # AUTO starts the plan from the top
        if mode in (MODE_LOITER, MODE_POSHOLD, MODE_ALT_HOLD, MODE_STABILIZE):
            s.target_lat = s.target_lon = None   # hold here, don't go anywhere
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

    # ── geodesy ──────────────────────────────────────────────────

    @staticmethod
    def _ne_to(s: DroneState, lat: float, lon: float) -> tuple[float, float]:
        """Metres north and east from the aircraft to a point."""
        dn = (lat - s.lat) * 111320.0
        de = (lon - s.lon) * 111320.0 * math.cos(math.radians(s.lat))
        return dn, de

    @staticmethod
    def _advance(s: DroneState, dn: float, de: float) -> None:
        s.lat += dn / 111320.0
        s.lon += de / (111320.0 * math.cos(math.radians(s.lat)))

    # ── guidance ─────────────────────────────────────────────────

    def _guidance(self, s: DroneState) -> tuple[float | None, float | None, float]:
        """Where the current mode wants to be: (lat, lon, alt).

        A None position means hold where we are — which is what a position
        controller does when you stop telling it to go anywhere.
        """
        if s.mode == MODE_LAND:
            return None, None, 0.0

        if s.mode == MODE_RTL:
            dn, de = self._ne_to(s, s.home_lat, s.home_lon)
            if math.hypot(dn, de) > WP_RADIUS:
                # Climb to a safe height first, then transit.
                return s.home_lat, s.home_lon, max(s.alt_agl, RTL_ALT)
            if s.alt_agl > 0.3:
                return s.home_lat, s.home_lon, 0.0     # descend over home
            return None, None, 0.0

        if s.mode == MODE_AUTO and self._mission:
            item = self._current_mission_item(s)
            if item is None:
                s.mode = MODE_LOITER          # plan complete
                return None, None, s.alt_agl
            return item

        if s.mode == MODE_GUIDED:
            return s.target_lat, s.target_lon, s.target_alt

        # STABILIZE / ALT_HOLD / LOITER / POSHOLD: hold station.
        return None, None, s.alt_agl

    def _current_mission_item(self, s: DroneState):
        """Walk the uploaded plan, advancing on arrival."""
        while s.mission_index < len(self._mission):
            it = self._mission[s.mission_index]
            cmd = it["command"]
            lat, lon = it["x"] / 1e7, it["y"] / 1e7
            alt = it["z"]

            if cmd == 22:                     # NAV_TAKEOFF
                if s.alt_agl >= alt - 1.0:
                    s.mission_index += 1
                    continue
                return s.lat, s.lon, alt
            if cmd == 21:                     # NAV_LAND
                s.mode = MODE_LAND
                return None, None, 0.0
            if cmd == 20:                     # RETURN_TO_LAUNCH
                s.mode = MODE_RTL
                return s.home_lat, s.home_lon, max(s.alt_agl, RTL_ALT)

            dn, de = self._ne_to(s, lat, lon)
            if math.hypot(dn, de) < WP_RADIUS and abs(s.alt_agl - alt) < 2.0:
                s.mission_index += 1
                self._statustext(f"Reached waypoint {s.mission_index}")
                continue
            return lat, lon, alt
        return None

    # ── integration ──────────────────────────────────────────────

    def _step(self, dt: float, t: float) -> None:
        s = self._state

        if not s.armed:
            self._step_disarmed(s, dt)
            return

        tgt_lat, tgt_lon, tgt_alt = self._guidance(s)

        self._step_horizontal(s, dt, tgt_lat, tgt_lon)
        self._step_vertical(s, dt, tgt_alt)
        self._step_attitude(s, dt)

        # Position comes from velocity. Always.
        self._advance(s, s.vn * dt, s.ve * dt)
        s.alt_agl = max(0.0, s.alt_agl - s.vd * dt)
        s.alt_msl = s.alt_agl

        # Touchdown: a landing aircraft disarms itself, as ArduCopter does.
        if s.mode == MODE_LAND and s.alt_agl <= 0.05 and s.vd >= 0:
            s.alt_agl = 0.0
            s.vn = s.ve = s.vd = 0.0
            s.armed = False
            s.mode = MODE_STABILIZE
            s.throttle = 0
            self._statustext("Disarming after land")
            log.info("Sim landed and disarmed")

    def _step_disarmed(self, s: DroneState, dt: float) -> None:
        """On the ground, staying put. Disarming in flight is refused
        elsewhere, so there is no free-fall case to model."""
        s.vn = s.ve = s.vd = 0.0
        s.roll = s.pitch = 0.0
        s.throttle = 0
        s.alt_agl = 0.0
        s.alt_msl = 0.0

    def _step_horizontal(self, s: DroneState, dt: float,
                         tgt_lat: float | None, tgt_lon: float | None) -> None:
        if tgt_lat is None or tgt_lon is None:
            desired_n = desired_e = 0.0          # hold position
        else:
            dn, de = self._ne_to(s, tgt_lat, tgt_lon)
            dist = math.hypot(dn, de)
            if dist < 0.05:
                desired_n = desired_e = 0.0
            else:
                # Decelerate into the target instead of overshooting it:
                # the speed we can still stop from in the distance left.
                cruise = min(MAX_SPEED, math.sqrt(2 * MAX_ACCEL * dist))
                desired_n = cruise * dn / dist
                desired_e = cruise * de / dist

        # Accelerate toward the desired velocity, bounded.
        dvn, dve = desired_n - s.vn, desired_e - s.ve
        mag = math.hypot(dvn, dve)
        limit = MAX_ACCEL * dt
        if mag > limit and mag > 0:
            dvn, dve = dvn * limit / mag, dve * limit / mag
        s.vn += dvn
        s.ve += dve

    def _step_vertical(self, s: DroneState, dt: float, tgt_alt: float) -> None:
        err = tgt_alt - s.alt_agl
        if err > 0:
            desired_vd = -min(MAX_CLIMB, math.sqrt(2 * MAX_ACCEL * err)
                              if err > 0.5 else err * 2)
        else:
            # Ease off close to the ground, the way a real landing does.
            rate = LAND_SPEED if s.alt_agl < LAND_SLOW_ALT else MAX_DESCENT
            desired_vd = min(rate, -err * 2 if err > -0.5 else rate)
        s.vd += max(-MAX_ACCEL * dt, min(MAX_ACCEL * dt, desired_vd - s.vd))

        hover = 45
        s.throttle = int(max(0, min(100, hover - s.vd * 12)))

    def _step_attitude(self, s: DroneState, dt: float) -> None:
        """Point where we're going, and lean into the acceleration."""
        speed = s.speed
        if speed > 0.4:
            want = math.degrees(math.atan2(s.ve, s.vn)) % 360
            delta = (want - s.heading + 540) % 360 - 180
            step = max(-MAX_YAW_RATE * dt, min(MAX_YAW_RATE * dt, delta))
            s.heading = (s.heading + step) % 360
        s.yaw = math.radians(s.heading)

        # Attitude follows from the horizontal acceleration needed to hold
        # this velocity — a hovering multirotor is level, a moving one isn't.
        hdg = math.radians(s.heading)
        fwd = s.vn * math.cos(hdg) + s.ve * math.sin(hdg)
        rgt = -s.vn * math.sin(hdg) + s.ve * math.cos(hdg)
        s.pitch = -math.degrees(math.atan2(fwd * 0.35, GRAVITY))
        s.roll = math.degrees(math.atan2(rgt * 0.35, GRAVITY))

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
            int(s.vn * 100), int(s.ve * 100), int(s.vd * 100),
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
