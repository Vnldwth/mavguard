"""Tests for the built-in flight simulator and its broker integration."""

from __future__ import annotations

import asyncio
import struct

import pytest

from mavguard.config import MavguardConfig, SimConfig
from mavguard.sim.fake_fc import (
    CMD_COMPONENT_ARM_DISARM,
    CMD_NAV_LAND,
    CMD_NAV_TAKEOFF,
    MAX_SPEED,
    MODE_AUTO,
    MODE_GUIDED,
    MODE_LAND,
    MODE_LOITER,
    MODE_RTL,
    PATTERNS,
    SimulatedFC,
    build_v2_frame,
    crc16_mcrf4xx,
    pattern_mission,
)


def fly_for(sim, seconds, dt=0.1):
    """Run the model forward."""
    for i in range(int(seconds / dt)):
        sim._step(dt, i * dt)


def dist_m(sim, lat, lon):
    import math
    s = sim._state
    dn = (lat - s.lat) * 111320.0
    de = (lon - s.lon) * 111320.0 * math.cos(math.radians(s.lat))
    return math.hypot(dn, de)


def command_long(command: int, p1: float = 0.0, p2: float = 0.0,
                 p7: float = 0.0) -> bytes:
    """COMMAND_LONG payload: 7 floats, then target/command/confirmation.
    DO_SET_MODE carries the mode in param2, so that one matters."""
    payload = struct.pack("<7f", p1, p2, 0, 0, 0, 0, p7)
    payload += struct.pack("<HBBB", command, 1, 1, 0)
    return build_v2_frame(76, payload)


class TestFrameEncoding:
    def test_crc_matches_known_vector(self):
        # MCRF4XX of "123456789" is the standard check value.
        assert crc16_mcrf4xx(b"123456789") == 0x6F91

    def test_frame_has_v2_magic_and_length(self):
        frame = build_v2_frame(0, b"\x00" * 9)
        assert frame[0] == 0xFD
        assert frame[1] == 9
        assert len(frame) == 10 + 9 + 2

    def test_msg_id_is_little_endian_24bit(self):
        frame = build_v2_frame(0x010203, b"")
        assert (frame[7], frame[8], frame[9]) == (0x03, 0x02, 0x01)

    def test_seq_wraps_at_256(self):
        sim = SimulatedFC()
        sim._seq = 255
        assert sim._next_seq() == 0


class TestMessagePayloads:
    """Field offsets must match what a GCS parser expects, or the UI reads
    garbage. These pin the size-sorted wire layout."""

    @pytest.fixture
    def sim(self):
        return SimulatedFC(lat=33.9425, lon=-118.4081)

    def test_heartbeat_armed_flag(self, sim):
        sim.set_armed(True)
        payload = sim._heartbeat()[10:-2]
        base_mode = payload[6]
        assert base_mode & 0x80

    def test_heartbeat_disarmed_flag(self, sim):
        sim.set_armed(False)
        payload = sim._heartbeat()[10:-2]
        assert not (payload[6] & 0x80)

    def test_sys_status_battery_is_last_byte(self, sim):
        sim.set_battery(73)
        payload = sim._sys_status()[10:-2]
        assert len(payload) == 31
        assert struct.unpack_from("<b", payload, 30)[0] == 73

    def test_global_position_encodes_lat_lon(self, sim):
        payload = sim._global_position_int()[10:-2]
        lat = struct.unpack_from("<i", payload, 4)[0] / 1e7
        lon = struct.unpack_from("<i", payload, 8)[0] / 1e7
        assert lat == pytest.approx(33.9425, abs=1e-4)
        assert lon == pytest.approx(-118.4081, abs=1e-4)

    def test_global_position_heading_stays_in_range(self, sim):
        sim._state.heading = 359.99
        payload = sim._global_position_int()[10:-2]
        hdg = struct.unpack_from("<H", payload, 26)[0]
        assert 0 <= hdg < 36000

    def test_attitude_is_radians(self, sim):
        sim._state.roll = 90.0
        payload = sim._attitude()[10:-2]
        roll = struct.unpack_from("<f", payload, 4)[0]
        assert roll == pytest.approx(1.5708, abs=1e-3)

    def test_vfr_hud_payload_length(self, sim):
        payload = sim._vfr_hud()[10:-2]
        assert len(payload) == 20

    def test_gps_raw_reports_fix_and_sats(self, sim):
        payload = sim._gps_raw_int()[10:-2]
        assert payload[28] == 3   # fix_type
        assert payload[29] == 12  # satellites


class TestPatternMissions:
    """Patterns are waypoints now, not a curve the aircraft is placed on."""

    @pytest.mark.parametrize("name", sorted(PATTERNS))
    def test_pattern_produces_waypoints(self, name):
        wps = pattern_mission(name, 33.4445, -117.5843, 100.0, 30.0)
        assert wps, f"{name} produced no waypoints"
        assert all(w["command"] == 16 for w in wps)

    @pytest.mark.parametrize("name", sorted(PATTERNS))
    def test_waypoints_are_near_home(self, name):
        wps = pattern_mission(name, 33.4445, -117.5843, 100.0, 30.0)
        for w in wps:
            assert abs(w["x"] / 1e7 - 33.4445) < 0.02
            assert abs(w["y"] / 1e7 + 117.5843) < 0.02

    def test_setting_a_pattern_loads_a_mission(self):
        sim = SimulatedFC(pattern="circle")
        sim.set_pattern("survey")
        assert sim.pattern_name == "survey"
        assert len(sim._mission) > 1

    def test_unknown_pattern_rejected(self):
        with pytest.raises(ValueError):
            SimulatedFC().set_pattern("loop-de-loop")


class TestFlightDynamics:
    """The model, not a script. Position comes from velocity; nothing jumps."""

    def test_arming_does_not_put_it_in_the_air(self):
        """The bug this replaced: arming after a landing teleported the
        aircraft onto wherever the pattern's clock had reached."""
        sim = SimulatedFC()
        sim.set_armed(True)
        fly_for(sim, 3)
        assert sim._state.alt_agl == pytest.approx(0.0, abs=0.01)
        assert sim._state.speed == pytest.approx(0.0, abs=0.01)

    def test_disarmed_vehicle_does_not_move(self):
        sim = SimulatedFC()
        start = (sim._state.lat, sim._state.lon)
        fly_for(sim, 5)
        assert (sim._state.lat, sim._state.lon) == start

    def test_takeoff_climbs_from_where_it_stands(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=30.0), "t")
        here = (sim._state.lat, sim._state.lon)
        fly_for(sim, 40)
        assert sim._state.alt_agl == pytest.approx(30.0, abs=1.5)
        # Straight up: it should not have wandered.
        assert dist_m(sim, *here) < 2.0

    def test_climb_rate_is_bounded(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=100.0), "t")
        for i in range(200):
            sim._step(0.1, i * 0.1)
            assert sim._state.climb < 4.0, "climbing faster than any multirotor"

    def test_speed_is_bounded(self):
        sim = SimulatedFC(radius=200.0)
        sim.fly(30.0)
        for i in range(3000):
            sim._step(0.1, i * 0.1)
            assert sim._state.speed <= MAX_SPEED + 0.5

    def test_it_accelerates_rather_than_jumping(self):
        sim = SimulatedFC(radius=150.0)
        sim.fly(30.0)
        fly_for(sim, 25)          # get airborne and moving
        prev = (sim._state.lat, sim._state.lon)
        sim._step(0.1, 0.0)
        # One tick at 5 m/s is half a metre. Anything larger is a teleport.
        assert dist_m(sim, *prev) < 1.0

    def test_landing_descends_and_disarms(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=20.0), "t")
        fly_for(sim, 40)
        assert sim._state.alt_agl > 15

        sim._handle_inbound(command_long(CMD_NAV_LAND), "t")
        fly_for(sim, 90)
        assert sim._state.alt_agl == pytest.approx(0.0, abs=0.1)
        assert sim._state.armed is False, "should disarm itself after landing"

    def test_it_lands_where_it_was_flying(self):
        """Landing is a descent, not a return to the origin."""
        sim = SimulatedFC(radius=120.0)
        sim.fly(30.0)
        fly_for(sim, 60)
        before = (sim._state.lat, sim._state.lon)
        sim._handle_inbound(command_long(CMD_NAV_LAND), "t")
        fly_for(sim, 120)
        assert sim._state.alt_agl == pytest.approx(0.0, abs=0.1)
        assert dist_m(sim, *before) < 15.0

    def test_land_then_rearm_continues_from_there(self):
        """Exactly the reported bug: it used to reappear somewhere else."""
        sim = SimulatedFC(radius=120.0)
        sim.fly(30.0)
        fly_for(sim, 60)
        sim._handle_inbound(command_long(CMD_NAV_LAND), "t")
        fly_for(sim, 120)
        landed = (sim._state.lat, sim._state.lon)
        assert sim._state.armed is False

        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0), "t")
        fly_for(sim, 5)
        assert sim._state.armed is True
        assert dist_m(sim, *landed) < 1.0, "re-arming moved the aircraft"
        assert sim._state.alt_agl == pytest.approx(0.0, abs=0.05)

    def test_altitude_never_negative(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_LAND), "t")
        fly_for(sim, 30)
        assert sim._state.alt_agl >= 0.0

    def test_rtl_returns_home_then_lands(self):
        sim = SimulatedFC(radius=150.0)
        sim.fly(30.0)
        fly_for(sim, 80)
        assert dist_m(sim, sim._state.home_lat, sim._state.home_lon) > 20

        sim._handle_inbound(command_long(176, p1=1, p2=MODE_RTL), "t")
        fly_for(sim, 300)
        assert dist_m(sim, sim._state.home_lat, sim._state.home_lon) < 10
        assert sim._state.alt_agl == pytest.approx(0.0, abs=0.5)

    def test_heading_follows_the_track(self):
        import math
        sim = SimulatedFC(radius=150.0)
        sim.fly(30.0)
        fly_for(sim, 60)
        s = sim._state
        if s.speed > 1.0:
            want = math.degrees(math.atan2(s.ve, s.vn)) % 360
            err = abs((want - s.heading + 540) % 360 - 180)
            assert err < 25, f"heading {s.heading} vs track {want}"

    def test_heading_does_not_jump(self):
        """The yaw rate is bounded, so heading cannot spin."""
        sim = SimulatedFC(radius=100.0)
        sim.fly(30.0)
        fly_for(sim, 25)
        prev = sim._state.heading
        for i in range(400):
            sim._step(0.1, i * 0.1)
            delta = abs((sim._state.heading - prev + 540) % 360 - 180)
            assert delta <= 12.0, f"heading jumped {delta} deg in one tick"
            prev = sim._state.heading

    def test_battery_is_infinite(self):
        """The one deliberate departure from realism, by request."""
        sim = SimulatedFC()
        sim.fly(30.0)
        fly_for(sim, 600)
        assert sim._state.battery_pct == pytest.approx(100.0)

    def test_auto_advances_through_the_plan(self):
        sim = SimulatedFC(radius=60.0)
        sim.fly(25.0)
        fly_for(sim, 200)
        assert sim._state.mission_index > 0, "never reached a waypoint"


class TestArmingRules:
    def test_disarm_refused_in_flight(self):
        """ArduCopter refuses; dropping out of the sky is not a UI action."""
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=25.0), "t")
        fly_for(sim, 40)
        assert sim._state.alt_agl > 10

        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=0.0), "t")
        assert sim._state.armed is True, "disarmed itself in mid-air"

    def test_disarm_allowed_on_the_ground(self):
        sim = SimulatedFC()
        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0), "t")
        assert sim._state.armed is True
        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=0.0), "t")
        assert sim._state.armed is False

    def test_arm_refused_without_a_gps_fix(self):
        sim = SimulatedFC()
        sim._state.fix_type = 1
        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0), "t")
        assert sim._state.armed is False

    def test_takeoff_refused_when_already_flying(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=25.0), "t")
        fly_for(sim, 40)
        alt = sim._state.alt_agl
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=80.0), "t")
        fly_for(sim, 5)
        assert sim._state.target_alt == pytest.approx(25.0), \
            "a second takeoff re-targeted an airborne aircraft"


class TestCommandHandling:
    def test_arm_command_arms(self):
        sim = SimulatedFC()
        frame = command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0)
        sim._handle_inbound(frame, "test")
        assert sim._state.armed
        assert sim._state.mode == MODE_LOITER

    def test_disarm_command_disarms(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=0.0), "test")
        assert not sim._state.armed

    def test_arm_denied_without_a_fix(self):
        """Battery is infinite by request, so the prearm that still bites is
        the GPS one."""
        sim = SimulatedFC()
        sim._state.fix_type = 1
        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0), "test")
        assert not sim._state.armed

    def test_takeoff_requires_armed(self):
        sim = SimulatedFC()
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=40.0), "test")
        assert sim._state.target_alt != 40.0

    def test_takeoff_sets_target_altitude(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_TAKEOFF, p7=40.0), "test")
        assert sim._state.target_alt == pytest.approx(40.0)

    def test_land_sets_land_mode(self):
        sim = SimulatedFC()
        sim.set_armed(True)
        sim._handle_inbound(command_long(CMD_NAV_LAND), "test")
        assert sim._state.mode == MODE_LAND

    def test_set_mode_message(self):
        sim = SimulatedFC()
        frame = build_v2_frame(11, struct.pack("<IBB", MODE_LAND, 1, 1))
        sim._handle_inbound(frame, "test")
        assert sim._state.mode == MODE_LAND

    def test_partial_frame_does_not_crash(self):
        sim = SimulatedFC()
        sim._handle_inbound(command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0)[:8], "test")
        assert not sim._state.armed

    def test_garbage_bytes_do_not_crash(self):
        sim = SimulatedFC()
        sim._handle_inbound(b"\x00\xff\xab\xcd" * 20, "test")

    def test_two_frames_in_one_read(self):
        sim = SimulatedFC()
        both = (command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0)
                + command_long(CMD_NAV_TAKEOFF, p7=25.0))
        sim._handle_inbound(both, "test")
        assert sim._state.armed
        assert sim._state.target_alt == pytest.approx(25.0)


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_start_stop(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port)
        assert not sim.running
        await sim.start()
        assert sim.running
        await sim.stop()
        assert not sim.running

    @pytest.mark.asyncio
    async def test_start_is_idempotent(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port)
        await sim.start()
        await sim.start()
        assert sim.running
        await sim.stop()

    @pytest.mark.asyncio
    async def test_stop_before_start_is_safe(self):
        await SimulatedFC().stop()

    @pytest.mark.asyncio
    async def test_restart_reuses_port(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port)
        await sim.start()
        await sim.stop()
        await sim.start()
        assert sim.running
        await sim.stop()

    @pytest.mark.asyncio
    async def test_client_receives_telemetry(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
            data = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            assert data.startswith(b"\xfd")
            writer.close()
        finally:
            await sim.stop()

    @pytest.mark.asyncio
    async def test_arm_command_round_trip(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
            writer.write(command_long(CMD_COMPONENT_ARM_DISARM, p1=1.0))
            await writer.drain()
            for _ in range(20):
                await asyncio.sleep(0.05)
                if sim._state.armed:
                    break
            assert sim._state.armed
            writer.close()
        finally:
            await sim.stop()

    @pytest.mark.asyncio
    async def test_status_reports_connected_clients(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        try:
            assert sim.status()["clients"] == 0
            _, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
            await asyncio.sleep(0.1)
            assert sim.status()["clients"] == 1
            writer.close()
        finally:
            await sim.stop()


class TestStatus:
    def test_status_reports_configuration(self):
        sim = SimulatedFC(port=7777, pattern="survey", speed=9.0, radius=250.0)
        st = sim.status()
        assert st["port"] == 7777
        assert st["pattern"] == "survey"
        assert st["speed"] == 9.0
        assert st["radius"] == 250.0
        assert st["running"] is False

    def test_status_advertises_available_patterns(self):
        assert set(SimulatedFC().status()["patterns"]) == set(PATTERNS)


class TestConfig:
    def test_sim_disabled_by_default(self):
        assert MavguardConfig().sim.enabled is False

    def test_sim_defaults_to_loopback(self):
        """The sim is this broker's private FC — it must not listen on 0.0.0.0
        by default, or it becomes an unauthenticated vehicle on the LAN."""
        assert SimConfig().bind == "127.0.0.1"

    def test_config_parses_sim_block(self, tmp_path):
        from mavguard.config import load_config

        path = tmp_path / "c.toml"
        path.write_text(
            "[sim]\n"
            "enabled = true\n"
            "auto_start = true\n"
            "pattern = 'survey'\n"
            "speed = 12.5\n"
        )
        cfg = load_config(path)
        assert cfg.sim.enabled is True
        assert cfg.sim.auto_start is True
        assert cfg.sim.pattern == "survey"
        assert cfg.sim.speed == 12.5


class TestBrokerIntegration:
    def _cfg(self, **sim_kwargs) -> MavguardConfig:
        cfg = MavguardConfig()
        cfg.sim = SimConfig(enabled=True, **sim_kwargs)
        return cfg

    def test_broker_builds_sim_when_enabled(self):
        from mavguard.broker import Broker

        assert Broker(self._cfg())._sim is not None

    def test_broker_has_no_sim_when_disabled(self):
        from mavguard.broker import Broker

        assert Broker(MavguardConfig())._sim is None

    @pytest.mark.asyncio
    async def test_sim_status_reports_unavailable(self):
        from mavguard.broker import Broker

        reply = await Broker(MavguardConfig())._on_control_message(
            {"op": "sim_status"}, "ctrl-1")
        assert reply["available"] is False

    @pytest.mark.asyncio
    async def test_sim_status_reports_available(self):
        from mavguard.broker import Broker

        reply = await Broker(self._cfg())._on_control_message(
            {"op": "sim_status"}, "ctrl-1")
        assert reply["available"] is True
        assert reply["running"] is False

    @pytest.mark.asyncio
    async def test_sim_start_denied_when_control_disabled(self):
        from mavguard.broker import Broker

        broker = Broker(self._cfg(allow_remote_control=False))
        reply = await broker._on_control_message({"op": "sim_start"}, "ctrl-1")
        assert reply["result"] == "denied"
        assert not broker._sim.running

    @pytest.mark.asyncio
    async def test_sim_start_denied_for_observer(self):
        from mavguard.broker import Broker
        from mavguard.client import Client
        from mavguard.filtering import Role

        broker = Broker(self._cfg())
        broker._clients["c1"] = Client(client_id="c1", transport_type="tcp",
                                       role=Role.OBSERVER)
        broker._ctrl_to_client["ctrl-1"] = "c1"

        reply = await broker._on_control_message({"op": "sim_start"}, "ctrl-1")
        assert reply["result"] == "denied"
        assert not broker._sim.running

    @pytest.mark.asyncio
    async def test_sim_start_allowed_for_pilot(self, unused_tcp_port):
        from mavguard.broker import Broker
        from mavguard.client import Client
        from mavguard.filtering import Role

        broker = Broker(self._cfg(port=unused_tcp_port))
        broker._clients["c1"] = Client(client_id="c1", transport_type="tcp",
                                       role=Role.PILOT)
        broker._ctrl_to_client["ctrl-1"] = "c1"

        reply = await broker._on_control_message({"op": "sim_start"}, "ctrl-1")
        assert reply["result"] == "ok"
        assert broker._sim.running
        await broker._sim.stop()

    @pytest.mark.asyncio
    async def test_sim_config_changes_pattern(self):
        from mavguard.broker import Broker

        broker = Broker(self._cfg())
        reply = await broker._on_control_message(
            {"op": "sim_config", "pattern": "figure8"}, "ctrl-1")
        assert reply["result"] == "ok"
        assert broker._sim.pattern_name == "figure8"

    @pytest.mark.asyncio
    async def test_sim_config_rejects_unknown_pattern(self):
        from mavguard.broker import Broker

        broker = Broker(self._cfg())
        reply = await broker._on_control_message(
            {"op": "sim_config", "pattern": "loop-de-loop"}, "ctrl-1")
        assert reply["result"] == "error"

    @pytest.mark.asyncio
    async def test_sim_config_arms(self):
        from mavguard.broker import Broker

        broker = Broker(self._cfg())
        await broker._on_control_message(
            {"op": "sim_config", "armed": True}, "ctrl-1")
        assert broker._sim._state.armed

    @pytest.mark.asyncio
    async def test_sim_op_errors_cleanly_without_sim(self):
        from mavguard.broker import Broker

        reply = await Broker(MavguardConfig())._on_control_message(
            {"op": "sim_start"}, "ctrl-1")
        assert reply["result"] == "error"
