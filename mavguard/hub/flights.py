"""Flight session detection and metadata tracking.

A flight is the interval between an arm and a disarm event on one device.
Each gets a short unique ID, accumulated metadata (max altitude, distance
travelled, battery consumed), and a reference to the JSONL log day so the
full telemetry can be retrieved.

The flight index is a JSON file alongside the JSONL logs — one file per
device — that survives restarts and lets the API list flights without
re-scanning every log.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


def _short_id() -> str:
    return uuid.uuid4().hex[:12]


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000
    rlat1, rlat2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2)
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@dataclass
class FlightMeta:
    id: str
    device_id: str
    start_ts: float
    end_ts: float | None = None
    duration_s: float = 0
    log_day: str = ""
    # Accumulated stats
    max_alt_agl: float = 0
    max_alt_msl: float = 0
    max_speed: float = 0
    distance_m: float = 0
    battery_start: int | None = None
    battery_end: int | None = None
    start_mode: str = ""
    # Position at arm
    start_lat: float | None = None
    start_lon: float | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["duration_s"] = round(d["duration_s"], 1)
        d["max_alt_agl"] = round(d["max_alt_agl"], 1)
        d["max_alt_msl"] = round(d["max_alt_msl"], 1)
        d["max_speed"] = round(d["max_speed"], 1)
        d["distance_m"] = round(d["distance_m"], 1)
        return d


class FlightTracker:
    """Per-device flight session tracker. Call on_event() with decoded
    telemetry events and state snapshots; it detects arm/disarm transitions
    and accumulates flight metadata."""

    def __init__(self, device_id: str, index_dir: Path):
        self.device_id = device_id
        self._index_path = index_dir / device_id / "flights.json"
        self._current: FlightMeta | None = None
        self._last_lat: float | None = None
        self._last_lon: float | None = None
        self._flights: list[FlightMeta] = []
        self._load_index()

    @property
    def current_flight_id(self) -> str | None:
        return self._current.id if self._current else None

    def on_event(self, kind: str, data: dict, state_summary: dict,
                 now: float) -> FlightMeta | None:
        """Process a telemetry event. Returns a completed FlightMeta on
        disarm, None otherwise."""
        if kind == "armed":
            return self._start_flight(state_summary, now)
        if kind == "disarmed":
            return self._end_flight(now, state_summary)
        if self._current is not None:
            self._update_flight(state_summary, now)
        return None

    def on_snapshot(self, state_summary: dict, now: float) -> None:
        """Update flight stats from a periodic snapshot."""
        if self._current is not None:
            self._update_flight(state_summary, now)

    def list_flights(self, limit: int = 50) -> list[dict]:
        return [f.to_dict() for f in reversed(self._flights[-limit:])]

    def get_flight(self, flight_id: str) -> FlightMeta | None:
        for f in self._flights:
            if f.id == flight_id:
                return f
        if self._current and self._current.id == flight_id:
            return self._current
        return None

    def _start_flight(self, state: dict, now: float) -> None:
        from datetime import datetime, timezone
        day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")

        self._current = FlightMeta(
            id=_short_id(),
            device_id=self.device_id,
            start_ts=now,
            log_day=day,
            battery_start=state.get("battery_pct"),
            start_mode=state.get("mode", ""),
            start_lat=state.get("lat"),
            start_lon=state.get("lon"),
        )
        self._last_lat = state.get("lat")
        self._last_lon = state.get("lon")
        log.info("Flight %s started on %s", self._current.id, self.device_id)
        return None

    def _end_flight(self, now: float, state: dict) -> FlightMeta | None:
        if self._current is None:
            return None
        flight = self._current
        flight.end_ts = now
        flight.duration_s = now - flight.start_ts
        flight.battery_end = state.get("battery_pct")
        self._current = None
        self._last_lat = None
        self._last_lon = None

        self._flights.append(flight)
        self._save_index()
        log.info("Flight %s ended on %s (%.0fs, %.0fm)",
                 flight.id, self.device_id, flight.duration_s, flight.distance_m)
        return flight

    def _update_flight(self, state: dict, now: float) -> None:
        flight = self._current
        if flight is None:
            return
        flight.duration_s = now - flight.start_ts

        alt_agl = state.get("alt_agl")
        if alt_agl is not None and alt_agl > flight.max_alt_agl:
            flight.max_alt_agl = alt_agl

        alt_msl = state.get("alt_msl")
        if alt_msl is not None and alt_msl > flight.max_alt_msl:
            flight.max_alt_msl = alt_msl

        speed = state.get("groundspeed")
        if speed is not None and speed > flight.max_speed:
            flight.max_speed = speed

        lat = state.get("lat")
        lon = state.get("lon")
        if (lat is not None and lon is not None and
                self._last_lat is not None and self._last_lon is not None):
            d = _haversine_m(self._last_lat, self._last_lon, lat, lon)
            if d < 1000:
                flight.distance_m += d
            self._last_lat = lat
            self._last_lon = lon

    def _load_index(self) -> None:
        if not self._index_path.exists():
            return
        try:
            with open(self._index_path) as f:
                raw = json.load(f)
            self._flights = [FlightMeta(**entry) for entry in raw]
        except (json.JSONDecodeError, OSError, TypeError) as e:
            log.warning("Failed to load flight index for %s: %s",
                        self.device_id, e)

    def _save_index(self) -> None:
        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self._index_path, "w") as f:
                json.dump([f_.to_dict() for f_ in self._flights], f,
                          separators=(",", ":"))
        except OSError as e:
            log.warning("Failed to save flight index for %s: %s",
                        self.device_id, e)


class FlightStore:
    """Manages FlightTrackers for all devices."""

    def __init__(self, log_directory: str):
        self._dir = Path(log_directory)
        self._trackers: dict[str, FlightTracker] = {}

    def for_device(self, device_id: str) -> FlightTracker:
        if device_id not in self._trackers:
            self._trackers[device_id] = FlightTracker(device_id, self._dir)
        return self._trackers[device_id]

    def all_flights(self, limit: int = 100) -> list[dict]:
        """All flights across all devices, newest first."""
        all_f = []
        for tracker in self._trackers.values():
            all_f.extend(tracker.list_flights(limit=limit))
        all_f.sort(key=lambda f: f["start_ts"], reverse=True)
        return all_f[:limit]
