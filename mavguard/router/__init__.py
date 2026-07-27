"""mavguard-router — attach a vehicle the hub can't reach.

Runs beside the aircraft: on the laptop holding the telemetry radio, or a Pi
wired to the flight controller. Reads MAVLink from a serial port, a UDP
socket, or a TCP endpoint, and connects *outbound* to a mavguard hub, which
then shows it in the roster like any other device.

Outbound is the point. The hub dials devices that have a reachable address;
a field kit on someone else's network, a hotspot, or behind NAT has none.
"""

from mavguard.router.router import Router, RouterConfig
from mavguard.router.sources import (
    SerialSource, Source, TcpSource, UdpSource, build_source,
)

__all__ = ["Router", "RouterConfig", "Source", "SerialSource", "UdpSource",
           "TcpSource", "build_source"]
