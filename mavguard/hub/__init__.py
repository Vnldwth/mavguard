"""Mavguard hub — one address, many drones.

Holds long-lived connections to several remote mavguard brokers so a browser
can switch between them over a single connection, and so unattended tests keep
running (and logging) when nobody is watching.

The registry, session, log, and telemetry pieces are pure stdlib. Only the
HTTP server needs aiohttp, so importing it is guarded the same way the
WebSocket transport is — a minimal install can still read a device roster or
replay a log without pulling in the web stack.
"""

from mavguard.hub.logstore import DeviceLog, LogConfig, LogStore
from mavguard.hub.registry import Device, DeviceRegistry
from mavguard.hub.session import DeviceSession, LinkState
from mavguard.hub.telemetry import TelemetryDecoder, VehicleState

__all__ = [
    "Device", "DeviceRegistry", "DeviceSession", "LinkState",
    "DeviceLog", "LogConfig", "LogStore", "TelemetryDecoder", "VehicleState",
]

try:
    from mavguard.hub.server import Hub, HubConfig

    __all__ += ["Hub", "HubConfig"]
    HAS_SERVER = True
except ImportError:  # aiohttp not installed
    HAS_SERVER = False
