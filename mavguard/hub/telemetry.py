"""Decode just enough MAVLink to describe a vehicle's state.

The hub is a byte-level relay like the broker — it forwards raw frames
untouched. But it also needs to *know* what's going on to show a roster
("Bench A, ARMED, LOITER, 61%") and to log something reviewable at 3am, so it
sniffs the stream in parallel with relaying it.

Field offsets follow MAVLink's size-sorted wire layout. They're pinned by
tests because a wrong offset produces plausible-looking garbage, not an error.
"""

from __future__ import annotations

import math
import struct
from dataclasses import asdict, dataclass, field

HEARTBEAT = 0
SYS_STATUS = 1
GPS_RAW_INT = 24
ATTITUDE = 30
GLOBAL_POSITION_INT = 33
VFR_HUD = 74
STATUSTEXT = 253

MAV_MODE_FLAG_SAFETY_ARMED = 0x80

# A HEARTBEAT does not imply a vehicle. mavguard itself emits one (so a GCS
# sees the broker is alive), as do gimbals, companion computers, and other
# ground stations — all with autopilot = MAV_AUTOPILOT_INVALID. Treating
# those as the aircraft makes armed state and flight mode flip between the
# truth and "disarmed, mode 0" at whatever rate they are sent.
MAV_AUTOPILOT_INVALID = 8

# ArduCopter custom_mode → name.
COPTER_MODES = {
    0: "STABILIZE", 1: "ACRO", 2: "ALT_HOLD", 3: "AUTO", 4: "GUIDED",
    5: "LOITER", 6: "RTL", 7: "CIRCLE", 9: "LAND", 11: "DRIFT", 13: "SPORT",
    14: "FLIP", 15: "AUTOTUNE", 16: "POSHOLD", 17: "BRAKE", 18: "THROW",
    19: "AVOID_ADSB", 20: "GUIDED_NOGPS", 21: "SMART_RTL", 22: "FLOWHOLD",
    23: "FOLLOW", 24: "ZIGZAG", 25: "SYSTEMID", 26: "AUTOROTATE",
    27: "AUTO_RTL",
}

FIX_TYPES = {
    0: "NO_GPS", 1: "NO_FIX", 2: "2D", 3: "3D", 4: "DGPS",
    5: "RTK_FLOAT", 6: "RTK_FIXED",
}


@dataclass
class VehicleState:
    """Latest known state of one vehicle. All fields optional — a link that
    just came up may have a heartbeat and nothing else."""

    armed: bool = False
    mode: str = ""
    lat: float | None = None
    lon: float | None = None
    alt_msl: float | None = None
    alt_agl: float | None = None
    heading: float | None = None
    groundspeed: float | None = None
    climb: float | None = None
    roll: float | None = None
    pitch: float | None = None
    battery_pct: int | None = None
    battery_mv: int | None = None
    satellites: int | None = None
    fix_type: str = ""
    last_statustext: str = ""
    msg_count: int = 0
    last_heartbeat: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> dict:
        """The compact shape the roster renders and the flight log snapshots."""
        return {
            "armed": self.armed,
            "mode": self.mode,
            "battery_pct": self.battery_pct,
            "battery_mv": self.battery_mv,
            "satellites": self.satellites,
            "fix_type": self.fix_type,
            "lat": self.lat,
            "lon": self.lon,
            "alt_msl": self.alt_msl,
            "alt_agl": self.alt_agl,
            "heading": self.heading,
            "groundspeed": self.groundspeed,
            "climb": self.climb,
            "roll": self.roll,
            "pitch": self.pitch,
        }


@dataclass
class TelemetryDecoder:
    """Feeds on raw MAVLink frames, maintains a VehicleState, and reports
    state *changes* worth logging."""

    state: VehicleState = field(default_factory=VehicleState)

    def feed(self, frame: bytes, msg_id: int, now: float) -> list[dict]:
        """Decode one frame. Returns notable events, possibly empty."""
        payload_start = 10 if frame and frame[0] == 0xFD else 6
        body = frame[payload_start:]
        self.state.msg_count += 1

        try:
            if msg_id == HEARTBEAT:
                return self._heartbeat(body, now)
            if msg_id == GLOBAL_POSITION_INT:
                self._global_position(body)
            elif msg_id == SYS_STATUS:
                return self._sys_status(body)
            elif msg_id == GPS_RAW_INT:
                return self._gps_raw(body)
            elif msg_id == ATTITUDE:
                self._attitude(body)
            elif msg_id == VFR_HUD:
                self._vfr_hud(body)
            elif msg_id == STATUSTEXT:
                return self._statustext(body)
        except struct.error:
            # A truncated or malformed frame is not worth failing a session
            # over — the next one will be fine.
            pass
        return []

    # ── per-message decoders ─────────────────────────────────────

    def _heartbeat(self, b: bytes, now: float) -> list[dict]:
        if len(b) < 9:
            return []
        if b[5] == MAV_AUTOPILOT_INVALID:
            return []               # not an aircraft; ignore it entirely
        custom_mode = struct.unpack_from("<I", b, 0)[0]
        base_mode = b[6]
        armed = bool(base_mode & MAV_MODE_FLAG_SAFETY_ARMED)
        mode = COPTER_MODES.get(custom_mode, str(custom_mode))

        events = []
        if armed != self.state.armed:
            events.append({"event": "armed" if armed else "disarmed"})
        if mode != self.state.mode and self.state.mode:
            events.append({"event": "mode_change", "from": self.state.mode,
                           "to": mode})
        self.state.armed = armed
        self.state.mode = mode
        self.state.last_heartbeat = now
        return events

    def _global_position(self, b: bytes) -> None:
        if len(b) < 28:
            return
        self.state.lat = struct.unpack_from("<i", b, 4)[0] / 1e7
        self.state.lon = struct.unpack_from("<i", b, 8)[0] / 1e7
        self.state.alt_msl = struct.unpack_from("<i", b, 12)[0] / 1000
        self.state.alt_agl = struct.unpack_from("<i", b, 16)[0] / 1000
        vx = struct.unpack_from("<h", b, 20)[0] / 100
        vy = struct.unpack_from("<h", b, 22)[0] / 100
        self.state.groundspeed = math.hypot(vx, vy)
        hdg = struct.unpack_from("<H", b, 26)[0]
        if hdg != 65535:
            self.state.heading = hdg / 100

    def _sys_status(self, b: bytes) -> list[dict]:
        if len(b) < 31:
            return []
        self.state.battery_mv = struct.unpack_from("<H", b, 16)[0]
        pct = struct.unpack_from("<b", b, 30)[0]
        prev = self.state.battery_pct
        if pct >= 0:
            self.state.battery_pct = pct
            # Log each 10% step down, once — enough to reconstruct a discharge
            # curve overnight without a line every 100ms.
            if prev is not None and prev // 10 != pct // 10 and pct < prev:
                return [{"event": "battery", "pct": pct}]
        return []

    def _gps_raw(self, b: bytes) -> list[dict]:
        if len(b) < 30:
            return []
        fix = FIX_TYPES.get(b[28], str(b[28]))
        self.state.satellites = b[29]
        events = []
        if fix != self.state.fix_type and self.state.fix_type:
            events.append({"event": "gps_fix", "from": self.state.fix_type,
                           "to": fix})
        self.state.fix_type = fix
        return events

    def _attitude(self, b: bytes) -> None:
        if len(b) < 16:
            return
        self.state.roll = math.degrees(struct.unpack_from("<f", b, 4)[0])
        self.state.pitch = math.degrees(struct.unpack_from("<f", b, 8)[0])

    def _vfr_hud(self, b: bytes) -> None:
        if len(b) < 20:
            return
        self.state.groundspeed = struct.unpack_from("<f", b, 4)[0]
        self.state.climb = struct.unpack_from("<f", b, 12)[0]

    def _statustext(self, b: bytes) -> list[dict]:
        if len(b) < 2:
            return []
        severity = b[0]
        text = b[1:51].split(b"\x00")[0].decode("utf-8", "replace").strip()
        if not text or text == self.state.last_statustext:
            return []
        self.state.last_statustext = text
        return [{"event": "statustext", "severity": severity, "text": text}]
