"""Tests for the connection hub: registry, telemetry decode, logs, sessions."""

from __future__ import annotations

import asyncio
import json
import struct
import time

import pytest

from mavguard.hub.logstore import DeviceLog, LogConfig, LogStore, _day_stamp
from mavguard.hub.registry import Device, DeviceRegistry, slugify
from mavguard.hub.session import BACKOFF_SCHEDULE, DeviceSession, LinkState
from mavguard.hub.telemetry import TelemetryDecoder
from mavguard.sim.fake_fc import SimulatedFC, build_v2_frame


@pytest.fixture
def registry(tmp_path):
    return DeviceRegistry(tmp_path / "devices.json")


@pytest.fixture
def log_config(tmp_path):
    return LogConfig(directory=str(tmp_path / "logs"), snapshot_interval_s=0.0)


# ── Registry ─────────────────────────────────────────────────────────


class TestSlugify:
    @pytest.mark.parametrize("name,expected", [
        ("Bench A", "bench-a"),
        ("Bench A — Cube Orange", "bench-a-cube-orange"),
        ("  spaced  out  ", "spaced-out"),
        ("UPPER", "upper"),
        ("with.dots.and_underscores", "with-dots-and-underscores"),
        ("!!!", "device"),
        ("", "device"),
    ])
    def test_slugify(self, name, expected):
        assert slugify(name) == expected


class TestRegistryCrud:
    def test_starts_empty(self, registry):
        assert len(registry) == 0
        assert registry.all() == []

    def test_add_assigns_slug_id(self, registry):
        dev = registry.add(name="Bench A", host="10.0.0.5")
        assert dev.id == "bench-a"
        assert dev.port == 5760
        assert dev.control_port == 5790
        assert dev.enabled is True

    def test_add_dedupes_ids(self, registry):
        a = registry.add(name="Bench", host="10.0.0.5")
        b = registry.add(name="Bench", host="10.0.0.6")
        assert a.id == "bench"
        assert b.id == "bench-2"

    def test_add_rejects_missing_name(self, registry):
        with pytest.raises(ValueError):
            registry.add(name="  ", host="10.0.0.5")

    def test_add_rejects_missing_host(self, registry):
        with pytest.raises(ValueError):
            registry.add(name="Bench", host="")

    @pytest.mark.parametrize("port", [0, -1, 70000, "5760"])
    def test_add_rejects_bad_port(self, registry, port):
        with pytest.raises(ValueError):
            registry.add(name="Bench", host="10.0.0.5", port=port)

    def test_add_rejects_bad_transport(self, registry):
        with pytest.raises(ValueError):
            registry.add(name="Bench", host="10.0.0.5", transport="carrier-pigeon")

    def test_get_and_contains(self, registry):
        registry.add(name="Bench", host="10.0.0.5")
        assert registry.get("bench") is not None
        assert "bench" in registry
        assert registry.get("nope") is None
        assert "nope" not in registry

    def test_update_changes_fields(self, registry):
        registry.add(name="Bench", host="10.0.0.5")
        dev = registry.update("bench", host="10.0.0.9", port=5761)
        assert dev.host == "10.0.0.9"
        assert dev.port == 5761

    def test_update_cannot_change_id(self, registry):
        registry.add(name="Bench", host="10.0.0.5")
        registry.update("bench", id="hacked")
        assert "bench" in registry
        assert "hacked" not in registry

    def test_update_rejects_invalid(self, registry):
        registry.add(name="Bench", host="10.0.0.5")
        with pytest.raises(ValueError):
            registry.update("bench", host="")

    def test_update_unknown_raises(self, registry):
        with pytest.raises(KeyError):
            registry.update("nope", host="x")

    def test_remove(self, registry):
        registry.add(name="Bench", host="10.0.0.5")
        registry.remove("bench")
        assert len(registry) == 0

    def test_remove_unknown_raises(self, registry):
        with pytest.raises(KeyError):
            registry.remove("nope")

    def test_enabled_filters(self, registry):
        registry.add(name="On", host="10.0.0.1")
        registry.add(name="Off", host="10.0.0.2", enabled=False)
        assert [d.id for d in registry.enabled()] == ["on"]

    def test_all_sorted_by_name(self, registry):
        registry.add(name="Zulu", host="10.0.0.1")
        registry.add(name="alpha", host="10.0.0.2")
        assert [d.name for d in registry.all()] == ["alpha", "Zulu"]


class TestRegistryPersistence:
    def test_survives_reload(self, tmp_path):
        path = tmp_path / "devices.json"
        r1 = DeviceRegistry(path)
        r1.add(name="Bench A", host="10.0.0.5", port=5765, notes="cube orange")

        r2 = DeviceRegistry(path)
        assert len(r2) == 1
        dev = r2.get("bench-a")
        assert dev.host == "10.0.0.5"
        assert dev.port == 5765
        assert dev.notes == "cube orange"

    def test_removal_persists(self, tmp_path):
        path = tmp_path / "devices.json"
        r1 = DeviceRegistry(path)
        r1.add(name="Bench", host="10.0.0.5")
        r1.remove("bench")
        assert len(DeviceRegistry(path)) == 0

    def test_corrupt_file_does_not_crash(self, tmp_path):
        """A bad roster must not take the hub down — it's hand-recoverable."""
        path = tmp_path / "devices.json"
        path.write_text("{not json at all")
        assert len(DeviceRegistry(path)) == 0

    def test_malformed_entry_skipped_others_kept(self, tmp_path):
        path = tmp_path / "devices.json"
        path.write_text(json.dumps({"devices": [
            {"id": "good", "name": "Good", "host": "10.0.0.1"},
            {"id": "bad", "name": "", "host": ""},
            {"id": "also-good", "name": "Also", "host": "10.0.0.2"},
        ]}))
        r = DeviceRegistry(path)
        assert {d.id for d in r.all()} == {"good", "also-good"}

    def test_unknown_fields_ignored(self, tmp_path):
        path = tmp_path / "devices.json"
        path.write_text(json.dumps({"devices": [
            {"id": "d", "name": "D", "host": "10.0.0.1", "from_the_future": 1},
        ]}))
        assert len(DeviceRegistry(path)) == 1

    def test_save_is_atomic_no_temp_left(self, tmp_path):
        path = tmp_path / "devices.json"
        r = DeviceRegistry(path)
        r.add(name="Bench", host="10.0.0.5")
        leftovers = list(tmp_path.glob(".registry-*"))
        assert leftovers == []

    def test_creates_parent_directory(self, tmp_path):
        path = tmp_path / "deep" / "nested" / "devices.json"
        DeviceRegistry(path).add(name="Bench", host="10.0.0.5")
        assert path.is_file()


class TestDeviceEndpoint:
    def test_tcp_endpoint(self):
        assert Device(id="a", name="A", host="h", port=5760).endpoint() == "tcp://h:5760"

    def test_websocket_endpoint(self):
        d = Device(id="a", name="A", host="h", port=5780, transport="websocket")
        assert d.endpoint() == "ws://h:5780"


# ── Telemetry decoding ───────────────────────────────────────────────


def heartbeat(mode=5, armed=True):
    base = 0x01 | (0x80 if armed else 0)
    return build_v2_frame(0, struct.pack("<IBBBBB", mode, 2, 3, base, 4, 3))


def sys_status(battery_pct):
    return build_v2_frame(1, struct.pack(
        "<IIIHHhHHHHHHb", 0, 0, 0, 0, 16000, 0, 0, 0, 0, 0, 0, 0, battery_pct))


class TestTelemetryDecoder:
    def test_heartbeat_sets_armed_and_mode(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(mode=5, armed=True), 0, time.time())
        assert d.state.armed is True
        assert d.state.mode == "LOITER"

    def test_arm_transition_emits_event(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(armed=False), 0, 1.0)
        events = d.feed(heartbeat(armed=True), 0, 2.0)
        assert {e["event"] for e in events} == {"armed"}

    def test_no_event_when_unchanged(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(armed=True), 0, 1.0)
        assert d.feed(heartbeat(armed=True), 0, 2.0) == []

    def test_mode_change_emits_event(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(mode=5), 0, 1.0)
        events = d.feed(heartbeat(mode=6), 0, 2.0)
        assert events == [{"event": "mode_change", "from": "LOITER", "to": "RTL"}]

    def test_first_mode_does_not_emit_change(self):
        """A fresh session shouldn't log 'changed from nothing'."""
        d = TelemetryDecoder()
        assert d.feed(heartbeat(mode=5, armed=False), 0, 1.0) == []

    def test_battery_logged_per_10_percent_step(self):
        d = TelemetryDecoder()
        d.feed(sys_status(95), 1, 1.0)
        assert d.feed(sys_status(91), 1, 2.0) == []   # still the 90s bucket
        assert d.feed(sys_status(89), 1, 3.0) == [{"event": "battery", "pct": 89}]
        assert d.feed(sys_status(85), 1, 4.0) == []   # still the 80s bucket

    def test_battery_crossing_from_full_logs_once(self):
        """100 and 95 are different tens-buckets, so the first sag off full
        is worth a line — it's the start of the discharge curve."""
        d = TelemetryDecoder()
        d.feed(sys_status(100), 1, 1.0)
        assert d.feed(sys_status(95), 1, 2.0) == [{"event": "battery", "pct": 95}]

    def test_battery_increase_not_logged(self):
        d = TelemetryDecoder()
        d.feed(sys_status(50), 1, 1.0)
        assert d.feed(sys_status(80), 1, 2.0) == []

    def test_negative_battery_ignored(self):
        d = TelemetryDecoder()
        d.feed(sys_status(-1), 1, 1.0)
        assert d.state.battery_pct is None

    def test_global_position_decoded(self):
        d = TelemetryDecoder()
        payload = struct.pack("<IiiiihhhH", 1000, int(33.9425e7),
                              int(-118.4081e7), 50000, 45000, 300, 400, -50, 9000)
        d.feed(build_v2_frame(33, payload), 33, 1.0)
        assert d.state.lat == pytest.approx(33.9425)
        assert d.state.lon == pytest.approx(-118.4081)
        assert d.state.alt_agl == pytest.approx(45.0)
        assert d.state.heading == pytest.approx(90.0)
        assert d.state.groundspeed == pytest.approx(5.0, abs=0.01)

    def test_heading_unknown_sentinel_ignored(self):
        d = TelemetryDecoder()
        payload = struct.pack("<IiiiihhhH", 0, 0, 0, 0, 0, 0, 0, 0, 65535)
        d.feed(build_v2_frame(33, payload), 33, 1.0)
        assert d.state.heading is None

    def test_gps_fix_change_emits_event(self):
        d = TelemetryDecoder()
        def gps(fix, sats):
            return build_v2_frame(24, struct.pack(
                "<QiiiHHHHBB", 0, 0, 0, 0, 0, 0, 0, 0, fix, sats))
        d.feed(gps(3, 12), 24, 1.0)
        events = d.feed(gps(1, 4), 24, 2.0)
        assert events == [{"event": "gps_fix", "from": "3D", "to": "NO_FIX"}]
        assert d.state.satellites == 4

    def test_statustext_decoded_once(self):
        d = TelemetryDecoder()
        frame = build_v2_frame(253, struct.pack("<B50s", 4, b"PreArm: bad juju"))
        events = d.feed(frame, 253, 1.0)
        assert events == [{"event": "statustext", "severity": 4,
                           "text": "PreArm: bad juju"}]
        assert d.feed(frame, 253, 2.0) == []   # not repeated

    def test_truncated_frame_does_not_raise(self):
        d = TelemetryDecoder()
        assert d.feed(b"\xfd\x02\x00\x00\x00\x01\x01\x00\x00\x00\x01", 0, 1.0) == []

    def test_v1_frame_payload_offset(self):
        d = TelemetryDecoder()
        payload = struct.pack("<IBBBBB", 6, 2, 3, 0x81, 4, 3)
        frame = b"\xfe" + bytes([len(payload), 0, 1, 1, 0]) + payload + b"\x00\x00"
        d.feed(frame, 0, 1.0)
        assert d.state.mode == "RTL"
        assert d.state.armed is True

    def test_msg_count_increments(self):
        d = TelemetryDecoder()
        for _ in range(5):
            d.feed(heartbeat(), 0, 1.0)
        assert d.state.msg_count == 5

    def test_summary_shape(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(), 0, 1.0)
        summary = d.state.summary()
        assert set(summary) == {"armed", "mode", "battery_pct", "battery_mv",
                                "satellites", "fix_type", "lat", "lon",
                                "alt_msl", "alt_agl", "heading",
                                "groundspeed", "climb", "roll", "pitch"}


# ── Log store ────────────────────────────────────────────────────────


class TestDeviceLog:
    def test_writes_and_reads_events(self, log_config):
        dl = DeviceLog("bench", log_config)
        dl.write_event("link_up", {"endpoint": "tcp://h:5760"})
        dl.write_event("armed")
        records = dl.read()
        assert [r["kind"] for r in records] == ["link_up", "armed"]
        assert records[0]["endpoint"] == "tcp://h:5760"

    def test_disabled_writes_nothing(self, tmp_path):
        cfg = LogConfig(enabled=False, directory=str(tmp_path / "logs"))
        dl = DeviceLog("bench", cfg)
        dl.write_event("armed")
        assert dl.read() == []

    def test_snapshot_respects_interval(self, tmp_path):
        cfg = LogConfig(directory=str(tmp_path / "l"), snapshot_interval_s=10.0)
        dl = DeviceLog("bench", cfg)
        assert dl.maybe_snapshot({"armed": True}, now=1000.0) is True
        assert dl.maybe_snapshot({"armed": True}, now=1005.0) is False
        assert dl.maybe_snapshot({"armed": True}, now=1011.0) is True

    def test_filter_by_kind(self, log_config):
        dl = DeviceLog("bench", log_config)
        dl.write_event("armed")
        dl.write_event("link_down")
        dl.write_event("armed")
        assert len(dl.read(kinds={"armed"})) == 2

    def test_limit_returns_most_recent(self, log_config):
        dl = DeviceLog("bench", log_config)
        for i in range(10):
            dl.write_event("tick", {"i": i})
        records = dl.read(limit=3)
        assert [r["i"] for r in records] == [7, 8, 9]

    def test_truncated_final_line_skipped(self, log_config):
        """A hard kill mid-write leaves a partial line; reading must survive."""
        dl = DeviceLog("bench", log_config)
        dl.write_event("armed")
        dl.close()
        path = dl.raw_path()
        with open(path, "a") as f:
            f.write('{"t": 1, "kind": "trunc')
        records = dl.read()
        assert [r["kind"] for r in records] == ["armed"]

    def test_missing_day_returns_empty(self, log_config):
        assert DeviceLog("bench", log_config).read(day="1999-01-01") == []

    def test_days_lists_newest_first(self, log_config):
        dl = DeviceLog("bench", log_config)
        dl.write_event("a", now=time.time())
        dl.close()
        # Fabricate an older day file.
        (dl.raw_path().parent / "2020-01-01.jsonl").write_text('{"kind":"old"}\n')
        days = dl.days()
        assert days[-1] == "2020-01-01"

    def test_prune_removes_old_days(self, log_config):
        dl = DeviceLog("bench", log_config)
        dl.write_event("now")
        dl.close()
        (dl.raw_path().parent / "2020-01-01.jsonl").write_text("{}\n")
        assert dl.prune() == 1
        assert "2020-01-01" not in dl.days()

    def test_prune_disabled_when_retention_zero(self, tmp_path):
        cfg = LogConfig(directory=str(tmp_path / "l"), retention_days=0)
        dl = DeviceLog("bench", cfg)
        dl.write_event("now")
        dl.close()
        (dl.raw_path().parent / "2020-01-01.jsonl").write_text("{}\n")
        assert dl.prune() == 0

    def test_today_file_is_named_by_utc_day(self, log_config):
        dl = DeviceLog("bench", log_config)
        dl.write_event("a")
        assert dl.raw_path().stem == _day_stamp(time.time())


class TestLogStore:
    def test_one_log_per_device(self, log_config):
        store = LogStore(log_config)
        assert store.for_device("a") is store.for_device("a")
        assert store.for_device("a") is not store.for_device("b")

    def test_drop_closes_and_forgets(self, log_config):
        store = LogStore(log_config)
        first = store.for_device("a")
        store.drop("a")
        assert store.for_device("a") is not first


# ── Sessions ─────────────────────────────────────────────────────────


def make_device(port, **kw):
    return Device(id=kw.pop("id", "test"), name=kw.pop("name", "Test"),
                  host="127.0.0.1", port=port, **kw)


class TestSessionLifecycle:
    @pytest.mark.asyncio
    async def test_starts_idle(self, log_config, unused_tcp_port):
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        assert session.state == LinkState.IDLE
        assert not session.running

    @pytest.mark.asyncio
    async def test_connects_to_a_live_device(self, log_config, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        try:
            await session.start()
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.state == LinkState.CONNECTED:
                    break
            assert session.state == LinkState.CONNECTED
            assert session.connected_since is not None
        finally:
            await session.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_unreachable_device_errors_and_retries(self, log_config,
                                                         unused_tcp_port):
        """Nothing is listening — the session must report the error and keep
        trying rather than dying."""
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        try:
            await session.start()
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.state == LinkState.ERROR:
                    break
            assert session.state == LinkState.ERROR
            assert session.last_error
            assert session.running          # still trying
        finally:
            await session.stop()

    @pytest.mark.asyncio
    async def test_stop_is_idempotent(self, log_config, unused_tcp_port):
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        await session.start()
        await session.stop()
        await session.stop()
        assert session.state == LinkState.IDLE

    @pytest.mark.asyncio
    async def test_start_is_idempotent(self, log_config, unused_tcp_port):
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        await session.start()
        first = session._task
        await session.start()
        assert session._task is first
        await session.stop()

    @pytest.mark.asyncio
    async def test_reconnects_after_device_restart(self, log_config,
                                                   unused_tcp_port):
        """The whole point of a persistent session: a bench rig that blips
        must come back without anyone touching a browser."""
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        try:
            await session.start()
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.state == LinkState.CONNECTED:
                    break
            assert session.state == LinkState.CONNECTED

            await sim.stop()
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.state != LinkState.CONNECTED:
                    break
            assert session.state != LinkState.CONNECTED

            await sim.start()
            for _ in range(80):
                await asyncio.sleep(0.05)
                if session.state == LinkState.CONNECTED:
                    break
            assert session.state == LinkState.CONNECTED
            assert session.reconnects >= 1
        finally:
            await session.stop()
            await sim.stop()


class TestSessionRelay:
    @pytest.mark.asyncio
    async def test_subscriber_receives_raw_bytes(self, log_config,
                                                 unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        received = []
        try:
            await session.start()
            session.subscribe("sub-1", received.append)
            for _ in range(60):
                await asyncio.sleep(0.05)
                if received:
                    break
            assert received
            assert received[0].startswith(b"\xfd")
        finally:
            await session.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_unsubscribe_stops_delivery(self, log_config, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        received = []
        try:
            await session.start()
            session.subscribe("sub-1", received.append)
            await asyncio.sleep(0.4)
            session.unsubscribe("sub-1")
            count = len(received)
            await asyncio.sleep(0.4)
            assert len(received) == count
        finally:
            await session.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_session_runs_with_no_subscribers(self, log_config,
                                                    unused_tcp_port):
        """Nobody watching must not stop the link or the logging."""
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        try:
            await session.start()
            await asyncio.sleep(0.6)
            assert session.subscriber_count == 0
            assert session.bytes_rx > 0
            assert session.decoder.state.msg_count > 0
        finally:
            await session.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_bad_subscriber_does_not_break_others(self, log_config,
                                                        unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        good = []
        try:
            await session.start()
            session.subscribe("bad", lambda d: (_ for _ in ()).throw(RuntimeError("boom")))
            session.subscribe("good", good.append)
            for _ in range(60):
                await asyncio.sleep(0.05)
                if good:
                    break
            assert good
        finally:
            await session.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_send_fails_cleanly_when_disconnected(self, log_config,
                                                        unused_tcp_port):
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        assert await session.send(b"\xfd\x00") is False

    @pytest.mark.asyncio
    async def test_command_reaches_the_device(self, log_config, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        session = DeviceSession(make_device(unused_tcp_port),
                                LogStore(log_config).for_device("test"))
        try:
            await session.start()
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.state == LinkState.CONNECTED:
                    break
            arm = build_v2_frame(76, struct.pack("<7f", 1, 0, 0, 0, 0, 0, 0)
                                 + struct.pack("<HBBB", 400, 1, 1, 0))
            assert await session.send(arm) is True
            for _ in range(40):
                await asyncio.sleep(0.05)
                if sim._state.armed:
                    break
            assert sim._state.armed
        finally:
            await session.stop()
            await sim.stop()


class TestSessionStatus:
    @pytest.mark.asyncio
    async def test_status_shape(self, log_config, unused_tcp_port):
        session = DeviceSession(make_device(unused_tcp_port, name="Bench A"),
                                LogStore(log_config).for_device("test"))
        st = session.status()
        for key in ("device_id", "name", "endpoint", "state", "uptime_s",
                    "reconnects", "subscribers", "vehicle"):
            assert key in st
        assert st["name"] == "Bench A"
        assert st["state"] == "idle"

    @pytest.mark.asyncio
    async def test_logs_link_events(self, log_config, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        store = LogStore(log_config)
        device_log = store.for_device("test")
        session = DeviceSession(make_device(unused_tcp_port), device_log)
        try:
            await session.start()
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.state == LinkState.CONNECTED:
                    break
            await asyncio.sleep(0.3)
        finally:
            await session.stop()
            await sim.stop()
        kinds = {r["kind"] for r in device_log.read()}
        assert "link_up" in kinds

    def test_backoff_schedule_is_monotonic_and_capped(self):
        assert list(BACKOFF_SCHEDULE) == sorted(BACKOFF_SCHEDULE)
        assert BACKOFF_SCHEDULE[0] <= 2
        assert BACKOFF_SCHEDULE[-1] <= 120


# ── Hub server ───────────────────────────────────────────────────────

aiohttp = pytest.importorskip("aiohttp")


@pytest.fixture
def hub_config(tmp_path, unused_tcp_port_factory):
    from mavguard.hub.server import HubConfig
    return HubConfig(
        bind="127.0.0.1",
        port=unused_tcp_port_factory(),
        registry_file=str(tmp_path / "devices.json"),
        status_interval_s=0.2,
        log=LogConfig(directory=str(tmp_path / "logs")),
    )


class TestHubServer:
    @pytest.mark.asyncio
    async def test_starts_and_serves_mode(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                url = f"http://127.0.0.1:{hub_config.port}/api/mode"
                async with http.get(url) as resp:
                    body = await resp.json()
            assert body["mode"] == "hub"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_roster_sent_on_hub_connect(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/hub") as ws:
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert msg["op"] == "roster"
            assert msg["devices"] == []
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_add_device_via_hub(self, hub_config, unused_tcp_port):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/hub") as ws:
                    await ws.receive_json()      # initial roster
                    await ws.send_json({"op": "add_device", "name": "Bench A",
                                        "host": "127.0.0.1",
                                        "port": unused_tcp_port})
                    acked = False
                    for _ in range(6):
                        msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
                        if msg.get("op") == "ack":
                            assert msg["result"] == "ok"
                            assert msg["device_id"] == "bench-a"
                            acked = True
                            break
                    assert acked
            assert "bench-a" in hub._registry
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_add_device_rejects_bad_input(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/hub") as ws:
                    await ws.receive_json()
                    await ws.send_json({"op": "add_device", "name": "",
                                        "host": ""})
                    for _ in range(6):
                        msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
                        if msg.get("op") == "ack":
                            assert msg["result"] == "error"
                            break
            assert len(hub._registry) == 0
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_device_edit_can_be_disabled(self, hub_config):
        from mavguard.hub.server import Hub

        hub_config.allow_device_edit = False
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/hub") as ws:
                    await ws.receive_json()
                    await ws.send_json({"op": "add_device", "name": "X",
                                        "host": "127.0.0.1"})
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert msg["result"] == "denied"
            assert len(hub._registry) == 0
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_unknown_op_errors(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/hub") as ws:
                    await ws.receive_json()
                    await ws.send_json({"op": "do_a_barrel_roll"})
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert msg["result"] == "error"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_malformed_json_does_not_kill_socket(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(
                        f"http://127.0.0.1:{hub_config.port}/hub") as ws:
                    await ws.receive_json()
                    await ws.send_str("{{{not json")
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert msg["op"] == "error"
                    await ws.send_json({"op": "roster"})
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    assert msg["op"] == "roster"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_relay_carries_device_telemetry(self, hub_config,
                                                  unused_tcp_port):
        """End to end: sim -> hub session -> browser websocket."""
        from mavguard.hub.server import Hub

        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()

        hub = Hub(hub_config)
        hub._registry.add(name="Bench A", host="127.0.0.1", port=unused_tcp_port)
        await hub.start()
        try:
            base = f"http://127.0.0.1:{hub_config.port}"
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(f"{base}/device/bench-a/mavlink") as ws:
                    msg = await asyncio.wait_for(ws.receive(), timeout=10)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    assert msg.data.startswith(b"\xfd")
        finally:
            await hub.stop()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_relay_rejects_unknown_device(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            base = f"http://127.0.0.1:{hub_config.port}"
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(f"{base}/device/nope/mavlink") as ws:
                    msg = await asyncio.wait_for(ws.receive(), timeout=5)
                    assert msg.type == aiohttp.WSMsgType.CLOSE
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_log_endpoint_404s_for_unknown_device(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                url = f"http://127.0.0.1:{hub_config.port}/api/devices/nope/log"
                async with http.get(url) as resp:
                    assert resp.status == 404
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_disabled_device_gets_no_session(self, hub_config,
                                                   unused_tcp_port):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        hub._registry.add(name="Paused", host="127.0.0.1",
                          port=unused_tcp_port, enabled=False)
        await hub.start()
        try:
            assert hub._sessions == {}
        finally:
            await hub.stop()


class TestDevicePolicy:
    """Policy fields on Device: storage, serialisation, push to agents."""

    def test_policy_defaults_empty(self):
        d = Device(id="a", name="A", host="h")
        assert d.policy() == {}

    def test_policy_returns_nonempty_fields(self):
        d = Device(id="a", name="A", host="h", attach="agent",
                   default_role="observer", claim_priority=5,
                   allowed_pilots=["mavguard-pilots"])
        p = d.policy()
        assert p == {"default_role": "observer", "claim_priority": 5,
                     "allowed_pilots": ["mavguard-pilots"]}
        assert "allowed_payload_ops" not in p

    def test_policy_fields_persist(self, tmp_path):
        path = tmp_path / "devices.json"
        r1 = DeviceRegistry(path)
        r1.add(name="Field", host="", attach="agent",
               default_role="observer",
               allowed_pilots=["alice", "bob"],
               claim_priority=3)
        r2 = DeviceRegistry(path)
        dev = r2.get("field")
        assert dev.default_role == "observer"
        assert dev.allowed_pilots == ["alice", "bob"]
        assert dev.claim_priority == 3

    def test_update_policy_fields(self, registry):
        registry.add(name="Bench", host="10.0.0.5")
        registry.update("bench", default_role="pilot",
                        allowed_pilots=["group-a"])
        dev = registry.get("bench")
        assert dev.default_role == "pilot"
        assert dev.allowed_pilots == ["group-a"]

    @pytest.mark.asyncio
    async def test_update_device_pushes_policy_to_agent(self, hub_config,
                                                         unused_tcp_port):
        """When policy fields change on a connected agent, the hub pushes
        a config_update op down the agent WebSocket."""
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            base = f"http://127.0.0.1:{hub_config.port}"
            async with aiohttp.ClientSession() as http:
                # Connect an agent
                async with http.ws_connect(f"{base}/agent") as agent_ws:
                    await agent_ws.send_json({
                        "op": "register", "name": "PolicyTest",
                        "capabilities": ["authority"]})
                    reg = await asyncio.wait_for(
                        agent_ws.receive_json(), timeout=5)
                    assert reg["op"] == "registered"
                    device_id = reg["device_id"]

                    # Update policy from the hub panel
                    async with http.ws_connect(f"{base}/hub") as panel_ws:
                        await panel_ws.receive_json()  # roster
                        await panel_ws.send_json({
                            "op": "update_device",
                            "device_id": device_id,
                            "default_role": "observer",
                            "allowed_pilots": ["alice"],
                        })
                        # Panel gets an ack
                        for _ in range(6):
                            msg = await asyncio.wait_for(
                                panel_ws.receive_json(), timeout=5)
                            if msg.get("op") == "ack":
                                assert msg["result"] == "ok"
                                break

                    # Agent should receive the config_update
                    got_update = False
                    for _ in range(10):
                        msg = await asyncio.wait_for(
                            agent_ws.receive_json(), timeout=5)
                        if msg.get("op") == "config_update":
                            assert msg["policy"]["default_role"] == "observer"
                            assert msg["policy"]["allowed_pilots"] == ["alice"]
                            got_update = True
                            break
                    assert got_update
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_agent_registration_includes_policy(self, hub_config):
        """If a device already has policy set, the registration reply
        includes it so the router can apply it immediately."""
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        # Pre-create a device with policy, marked as agent
        hub._registry.add(name="Preset", host="", attach="agent",
                          default_role="pilot",
                          allowed_pilots=["ops-team"])
        await hub.start()
        try:
            base = f"http://127.0.0.1:{hub_config.port}"
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(f"{base}/agent") as ws:
                    await ws.send_json({
                        "op": "register", "name": "Preset",
                        "agent_id": "preset",
                        "capabilities": ["authority"]})
                    reg = await asyncio.wait_for(
                        ws.receive_json(), timeout=5)
                    assert reg["op"] == "registered"
                    assert reg["policy"]["default_role"] == "pilot"
                    assert reg["policy"]["allowed_pilots"] == ["ops-team"]
        finally:
            await hub.stop()


class TestNonVehicleHeartbeats:
    """A HEARTBEAT does not imply an aircraft.

    mavguard emits its own so a GCS can see the broker is alive; gimbals,
    companion computers and other ground stations do too. Treating them as
    the vehicle makes armed state and flight mode flip between the truth and
    "disarmed, STABILIZE" once a second — which is what a pilot sees as an
    arm indicator that won't settle and a takeoff button that flickers.
    """

    @staticmethod
    def broker_heartbeat():
        from mavguard.mavlink_util import build_heartbeat_v2
        return build_heartbeat_v2(1, 191, 0)

    def test_mavguards_own_heartbeat_is_marked_invalid(self):
        payload = self.broker_heartbeat()[10:-2]
        assert payload[5] == 8, "expected MAV_AUTOPILOT_INVALID"

    def test_broker_heartbeat_does_not_change_armed_state(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(mode=5, armed=True), 0, 1.0)
        assert d.state.armed is True

        d.feed(self.broker_heartbeat(), 0, 2.0)
        assert d.state.armed is True, "mavguard's heartbeat disarmed the vehicle"
        assert d.state.mode == "LOITER"

    def test_broker_heartbeat_emits_no_events(self):
        """Otherwise the flight log fills with armed/disarmed pairs at 1 Hz."""
        d = TelemetryDecoder()
        d.feed(heartbeat(mode=5, armed=True), 0, 1.0)
        assert d.feed(self.broker_heartbeat(), 0, 2.0) == []

    def test_interleaved_heartbeats_keep_the_vehicle_state(self):
        d = TelemetryDecoder()
        for i in range(10):
            d.feed(heartbeat(mode=5, armed=True), 0, float(i))
            d.feed(self.broker_heartbeat(), 0, i + 0.5)
            assert d.state.armed is True
            assert d.state.mode == "LOITER"

    def test_a_real_autopilot_is_still_accepted(self):
        d = TelemetryDecoder()
        d.feed(heartbeat(mode=6, armed=False), 0, 1.0)
        assert d.state.mode == "RTL"


class TestVehicleLiveness:
    """A link being up is not evidence the aircraft is there.

    mavguard emits its own heartbeat, so a router whose radio has died keeps
    the byte stream flowing and the session looking healthy. Found exactly
    that way: the roster reported a device connected with sub-second
    freshness while its simulator had been dead for minutes.
    """

    @pytest.fixture
    def session(self, log_config):
        from mavguard.hub.registry import Device
        from mavguard.hub.session import DeviceSession

        return DeviceSession(
            Device(id="d", name="D", host="127.0.0.1"),
            LogStore(log_config).for_device("d"))

    def test_no_telemetry_yet_is_not_ok(self, session):
        st = session.status()
        assert st["telemetry_ok"] is False
        assert st["vehicle_silent_s"] is None

    def test_vehicle_telemetry_marks_it_live(self, session):
        session._ingest(build_v2_frame(33, struct.pack(
            "<IiiiihhhH", 0, 334445000, -1175843000, 0, 0, 0, 0, 0, 0)))
        st = session.status()
        assert st["telemetry_ok"] is True
        assert st["vehicle_silent_s"] < 1

    def test_mavguards_own_heartbeat_does_not_count_as_the_vehicle(self, session):
        """The exact failure: bytes keep arriving, the aircraft is gone."""
        from mavguard.mavlink_util import build_heartbeat_v2

        session._ingest(build_heartbeat_v2(1, 191, 0))
        assert session.bytes_rx > 0, "bytes did arrive"
        assert session.status()["telemetry_ok"] is False, \
            "a broker heartbeat made a dead vehicle look alive"

    def test_going_quiet_is_reported(self, session):
        from mavguard.hub.session import VEHICLE_SILENT_AFTER_S

        session._ingest(build_v2_frame(74, struct.pack(
            "<ffffhH", 0, 0, 0, 0, 0, 0)))
        assert session.status()["telemetry_ok"] is True
        session.last_vehicle_rx -= VEHICLE_SILENT_AFTER_S + 1
        st = session.status()
        assert st["telemetry_ok"] is False
        assert st["vehicle_silent_s"] > VEHICLE_SILENT_AFTER_S

    @pytest.mark.parametrize("msg_id,payload", [
        (1, struct.pack("<IIIHHhHHHHHHb", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 50)),
        (24, struct.pack("<QiiiHHHHBB", 0, 0, 0, 0, 0, 0, 0, 0, 3, 10)),
        (30, struct.pack("<Iffffff", 0, 0, 0, 0, 0, 0, 0)),
    ])
    def test_any_vehicle_message_counts(self, session, msg_id, payload):
        session._ingest(build_v2_frame(msg_id, payload))
        assert session.status()["telemetry_ok"] is True
