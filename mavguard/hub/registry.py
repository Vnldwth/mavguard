"""The roster of devices the hub knows about.

Persisted as a single JSON file so it survives a hub restart and is trivially
inspectable and hand-editable when something goes wrong in the field.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

VALID_TRANSPORTS = ("tcp", "websocket")

# How the hub gets a link to this device.
#   dial  — the hub opens a connection to host:port. Needs the device to be
#           reachable, which rules out anything behind NAT or on a field
#           network the hub can't route to.
#   agent — a mavguard-router runs beside the vehicle (on the laptop holding
#           the radio, say) and connects *outbound* to the hub, which is the
#           only direction that works from an arbitrary network.
VALID_ATTACH = ("dial", "agent")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "device"


@dataclass
class Device:
    """One remote mavguard the hub can hold a session with."""

    id: str
    name: str
    host: str
    port: int = 5760
    control_port: int = 5790
    # Per-browser command authority is relayed over the device's WebSocket
    # endpoint, because raw TCP gives a client no way to name itself — every
    # browser would arrive as the hub's single shared socket.
    ws_port: int = 5780
    transport: str = "tcp"
    attach: str = "dial"
    # Set for agent-attached devices: what the router is reading from, shown
    # in the roster so "Field quad" says whether it's on a radio or a cable.
    source: str = ""
    agent_id: str = ""
    # Whether the hub maintains a persistent session. A disabled device stays
    # in the roster but the hub won't dial it — useful for a bench rig that's
    # powered down without losing its entry.
    enabled: bool = True
    notes: str = ""
    # Cameras this vehicle publishes. Populated by the router at registration
    # for agent devices (the companion knows what it has plugged in), or set
    # by hand for a dial device. Video is metadata to the hub — the frames
    # themselves never traverse this process, only the description of where
    # to find them. See mavguard/video.py for the encoding contract.
    cameras: list[dict] = field(default_factory=list)

    # ── per-device policy (manageable from the web panel) ────────
    # Pushed to the aircraft's broker on registration; empty/zero means
    # "use whatever the broker's own config says".
    default_role: str = ""
    claim_priority: int = 0
    allowed_pilots: list[str] = field(default_factory=list)
    allowed_payload_ops: list[str] = field(default_factory=list)

    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("name is required")
        if self.attach != "agent" and not self.host.strip():
            raise ValueError("host is required")
        if self.transport not in VALID_TRANSPORTS:
            raise ValueError(
                f"transport must be one of {', '.join(VALID_TRANSPORTS)}")
        if self.attach not in VALID_ATTACH:
            raise ValueError(
                f"attach must be one of {', '.join(VALID_ATTACH)}")
        self.validate_cameras()
        # An agent brings its own connection, so it needs no reachable host.
        if self.attach == "agent":
            return
        for label, p in (("port", self.port), ("control_port", self.control_port),
                         ("ws_port", self.ws_port)):
            if not isinstance(p, int) or not (1 <= p <= 65535):
                raise ValueError(f"{label} must be 1-65535")

    def validate_cameras(self) -> None:
        """Reject a camera set that would be unplayable or link-hostile.

        Done here rather than at stream time because the failure mode we're
        avoiding — a camera that publishes fine and renders as a black
        rectangle — gives no signal at the moment it matters.
        """
        if not self.cameras:
            return
        from mavguard.video import VideoConfigError, video_plan_for
        try:
            video_plan_for(self).validate()
        except VideoConfigError as exc:
            raise ValueError(str(exc)) from exc

    def endpoint(self) -> str:
        if self.attach == "agent":
            return self.source or "agent"
        if self.transport == "websocket":
            return f"ws://{self.host}:{self.port}"
        return f"tcp://{self.host}:{self.port}"

    def policy(self) -> dict:
        """The subset of device config that gets pushed to the aircraft."""
        p: dict = {}
        if self.default_role:
            p["default_role"] = self.default_role
        if self.claim_priority:
            p["claim_priority"] = self.claim_priority
        if self.allowed_pilots:
            p["allowed_pilots"] = list(self.allowed_pilots)
        if self.allowed_payload_ops:
            p["allowed_payload_ops"] = list(self.allowed_payload_ops)
        return p

    def to_dict(self) -> dict:
        return asdict(self)


class DeviceRegistry:
    """CRUD over the device roster, backed by an atomically-rewritten file."""

    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._devices: dict[str, Device] = {}
        self.load()

    # ── persistence ──────────────────────────────────────────────

    def load(self) -> None:
        if not self._path.exists():
            log.info("No device registry at %s — starting empty", self._path)
            return
        try:
            raw = json.loads(self._path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            # A corrupt roster must not take the hub down; it's recoverable by
            # hand and the hub is still useful with the devices it can read.
            log.error("Device registry at %s is unreadable (%s) — starting empty",
                      self._path, e)
            return

        for entry in raw.get("devices", []):
            try:
                known = {f for f in Device.__dataclass_fields__}
                dev = Device(**{k: v for k, v in entry.items() if k in known})
                dev.validate()
                self._devices[dev.id] = dev
            except (TypeError, ValueError) as e:
                log.error("Skipping malformed device entry %r: %s", entry, e)
        log.info("Loaded %d device(s) from %s", len(self._devices), self._path)

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1,
                   "devices": [d.to_dict() for d in self._devices.values()]}
        # Write-then-rename so a crash mid-write can't truncate the roster.
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent),
                                   prefix=".registry-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ── queries ──────────────────────────────────────────────────

    def all(self) -> list[Device]:
        return sorted(self._devices.values(), key=lambda d: d.name.lower())

    def get(self, device_id: str) -> Device | None:
        return self._devices.get(device_id)

    def enabled(self) -> list[Device]:
        return [d for d in self.all() if d.enabled]

    def __len__(self) -> int:
        return len(self._devices)

    def __contains__(self, device_id: object) -> bool:
        return device_id in self._devices

    # ── mutations ────────────────────────────────────────────────

    def add(self, **kwargs) -> Device:
        name = kwargs.get("name", "")
        device_id = kwargs.pop("id", None) or self._unique_id(slugify(name))
        if device_id in self._devices:
            raise ValueError(f"device id already exists: {device_id}")

        known = {f for f in Device.__dataclass_fields__}
        dev = Device(id=device_id, **{k: v for k, v in kwargs.items()
                                      if k in known and k != "id"})
        dev.validate()
        self._devices[dev.id] = dev
        self.save()
        log.info("Added device %s (%s)", dev.id, dev.endpoint())
        return dev

    def update(self, device_id: str, **kwargs) -> Device:
        dev = self._devices.get(device_id)
        if dev is None:
            raise KeyError(device_id)

        mutable = {f for f in Device.__dataclass_fields__} - {
            "id", "created_at", "updated_at"}
        for k, v in kwargs.items():
            if k in mutable:
                setattr(dev, k, v)
        dev.validate()
        dev.updated_at = time.time()
        self.save()
        log.info("Updated device %s", device_id)
        return dev

    def remove(self, device_id: str) -> Device:
        dev = self._devices.pop(device_id, None)
        if dev is None:
            raise KeyError(device_id)
        self.save()
        log.info("Removed device %s", device_id)
        return dev

    def _unique_id(self, base: str) -> str:
        if base not in self._devices:
            return base
        for n in range(2, 1000):
            candidate = f"{base}-{n}"
            if candidate not in self._devices:
                return candidate
        raise ValueError(f"cannot allocate an id for {base!r}")
