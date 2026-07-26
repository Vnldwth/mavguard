"""Tests for TAK bridge — CoT generation and MAVLink telemetry parsing."""

import struct
import xml.etree.ElementTree as ET

from mavguard.tak_bridge import DroneState, TakBridge, TakConfig


def _make_bridge(**overrides) -> TakBridge:
    defaults = {"enabled": True, "callsign": "TEST-1"}
    defaults.update(overrides)
    cfg = TakConfig(**defaults)
    return TakBridge(cfg)


class TestCoTGeneration:
    def test_basic_cot_structure(self):
        bridge = _make_bridge()
        bridge._state.lat = 33.9425
        bridge._state.lon = -118.4081
        bridge._state.alt_msl = 100.0

        xml_str = bridge._build_cot()
        root = ET.fromstring(xml_str)

        assert root.tag == "event"
        assert root.get("type") == "a-f-A-M-H-Q"
        assert root.get("how") == "m-g"

        point = root.find("point")
        assert point is not None
        assert float(point.get("lat")) == pytest.approx(33.9425, abs=0.001)
        assert float(point.get("lon")) == pytest.approx(-118.4081, abs=0.001)
        assert float(point.get("hae")) == pytest.approx(100.0, abs=0.1)

    def test_callsign_in_contact(self):
        bridge = _make_bridge(callsign="DRONE-ALPHA")
        bridge._state.lat = 1.0
        bridge._state.lon = 1.0

        xml_str = bridge._build_cot()
        root = ET.fromstring(xml_str)
        contact = root.find(".//contact")
        assert contact is not None
        assert contact.get("callsign") == "DRONE-ALPHA"

    def test_track_heading_and_speed(self):
        bridge = _make_bridge()
        bridge._state.lat = 1.0
        bridge._state.lon = 1.0
        bridge._state.heading = 270.5
        bridge._state.speed = 15.3

        xml_str = bridge._build_cot()
        root = ET.fromstring(xml_str)
        track = root.find(".//track")
        assert track is not None
        assert float(track.get("course")) == pytest.approx(270.5, abs=0.1)
        assert float(track.get("speed")) == pytest.approx(15.3, abs=0.1)

    def test_remarks_include_armed_and_battery(self):
        bridge = _make_bridge()
        bridge._state.lat = 1.0
        bridge._state.lon = 1.0
        bridge._state.armed = True
        bridge._state.battery_pct = 73
        bridge._state.satellites = 12

        xml_str = bridge._build_cot()
        root = ET.fromstring(xml_str)
        remarks = root.find(".//remarks")
        assert remarks is not None
        assert "ARMED" in remarks.text
        assert "Batt:73%" in remarks.text
        assert "Sats:12" in remarks.text

    def test_uid_generated_from_callsign(self):
        bridge = _make_bridge(callsign="My Drone")
        assert bridge._uid == "mavguard-my-drone"

    def test_custom_uid_preserved(self):
        bridge = _make_bridge(uid="custom-uid-123")
        assert bridge._uid == "custom-uid-123"


class TestTelemetryParsing:
    def test_global_position_int(self):
        bridge = _make_bridge()
        # Build a GLOBAL_POSITION_INT payload
        # Fields: time_boot_ms(u32), lat(i32), lon(i32), alt(i32), relative_alt(i32),
        #         vx(i16), vy(i16), vz(i16), hdg(u16)
        payload = struct.pack(
            "<IiiiihhhH",
            0,                # time_boot_ms
            339425000,        # lat (33.9425 * 1e7)
            -1184081000,      # lon (-118.4081 * 1e7)
            100000,           # alt (100.0m * 1000)
            50000,            # relative_alt (50.0m * 1000)
            500,              # vx (5.0 m/s * 100)
            300,              # vy (3.0 m/s * 100)
            -100,             # vz (-1.0 m/s * 100)
            27050,            # hdg (270.5 * 100)
        )
        # Simulate v2 frame: payload starts at offset 10
        frame = b'\xfd' + bytes(9) + payload + bytes(10)
        bridge.update_from_mavlink(33, frame, 10)

        assert bridge._state.lat == pytest.approx(33.9425, abs=0.0001)
        assert bridge._state.lon == pytest.approx(-118.4081, abs=0.0001)
        assert bridge._state.alt_msl == pytest.approx(100.0, abs=0.1)
        assert bridge._state.alt_agl == pytest.approx(50.0, abs=0.1)
        assert bridge._state.heading == pytest.approx(270.5, abs=0.1)

    def test_attitude(self):
        import math
        bridge = _make_bridge()
        payload = struct.pack(
            "<Ifff",
            0,                        # time_boot_ms
            math.radians(10.0),       # roll
            math.radians(-5.0),       # pitch
            math.radians(180.0),      # yaw
        )
        frame = b'\xfd' + bytes(9) + payload + bytes(10)
        bridge.update_from_mavlink(30, frame, 10)

        assert bridge._state.roll == pytest.approx(10.0, abs=0.1)
        assert bridge._state.pitch == pytest.approx(-5.0, abs=0.1)
        assert bridge._state.yaw == pytest.approx(180.0, abs=0.1)

    def test_sys_status_battery(self):
        bridge = _make_bridge()
        # SYS_STATUS has battery_remaining at offset 30
        payload = bytes(30) + struct.pack("<b", 85)
        frame = b'\xfd' + bytes(9) + payload + bytes(10)
        bridge.update_from_mavlink(1, frame, 10)

        assert bridge._state.battery_pct == 85

    def test_heartbeat_armed(self):
        bridge = _make_bridge()
        # custom_mode(u32), type(u8), autopilot(u8), base_mode(u8), system_status(u8), mavlink_version(u8)
        payload = struct.pack("<IBBBBB", 4, 2, 3, 0x80 | 0x01, 4, 3)
        frame = b'\xfd' + bytes(9) + payload + bytes(10)
        bridge.update_from_mavlink(0, frame, 10)

        assert bridge._state.armed is True
        assert bridge._state.flight_mode == "4"

    def test_heartbeat_disarmed(self):
        bridge = _make_bridge()
        payload = struct.pack("<IBBBBB", 0, 2, 3, 0x01, 4, 3)
        frame = b'\xfd' + bytes(9) + payload + bytes(10)
        bridge.update_from_mavlink(0, frame, 10)

        assert bridge._state.armed is False


class TestDroneState:
    def test_invalid_when_no_position(self):
        state = DroneState()
        assert not state.is_valid()

    def test_valid_with_position(self):
        state = DroneState(lat=33.0, lon=-118.0)
        assert state.is_valid()


# Need pytest for approx
import pytest
