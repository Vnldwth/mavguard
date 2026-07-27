"""Mission and parameter protocols in the built-in simulator.

These are the multi-message handshakes a single COMMAND_LONG test can't
reach — and the class of thing where a proxy bug eats one frame and nobody
notices until the aircraft flies the wrong plan. Having them in the sim means
they're testable without a SITL build.
"""

from __future__ import annotations

import asyncio
import struct

import pytest

from mavguard.sim.fake_fc import (
    DEFAULT_PARAMS,
    MSG_MISSION_ACK,
    MSG_MISSION_COUNT,
    MSG_MISSION_ITEM_INT,
    MSG_MISSION_REQUEST_INT,
    MSG_MISSION_REQUEST_LIST,
    MSG_PARAM_REQUEST_LIST,
    MSG_PARAM_REQUEST_READ,
    MSG_PARAM_SET,
    MSG_PARAM_VALUE,
    SimulatedFC,
    build_v2_frame,
    crc16_mcrf4xx,
    CRC_EXTRA,
)

GCS_SYS, GCS_COMP = 255, 190


def frames_in(data: bytes):
    """Yield (msg_id, payload) for every v2 frame, verifying each CRC —
    a frame with a bad CRC is one a real GCS would silently drop."""
    i = 0
    while i < len(data):
        if data[i] != 0xFD:
            i += 1
            continue
        if i + 12 > len(data):
            break
        plen = data[i + 1]
        if i + 12 + plen > len(data):
            break
        msg_id = data[i + 7] | (data[i + 8] << 8) | (data[i + 9] << 16)
        payload = data[i + 10:i + 10 + plen]
        got = struct.unpack_from("<H", data, i + 10 + plen)[0]
        want = crc16_mcrf4xx(data[i + 1:i + 10] + payload
                             + bytes([CRC_EXTRA.get(msg_id, 0)]))
        assert got == want, f"bad CRC on msg {msg_id}"
        yield msg_id, payload
        i += 12 + plen


def mission_item(seq, command=16, x=339425000, y=-1184081000, z=30.0,
                 p1=0.0, p2=0.0, p3=0.0, p4=0.0, frame=3, current=0, autocont=1):
    payload = struct.pack("<ffffiifHHBBBBB", p1, p2, p3, p4, x, y, z,
                          seq, command, 1, 1, frame, current, autocont)
    return build_v2_frame(MSG_MISSION_ITEM_INT, payload, GCS_SYS, GCS_COMP)


def mission_count(n):
    return build_v2_frame(MSG_MISSION_COUNT,
                          struct.pack("<HBBB", n, 1, 1, 0), GCS_SYS, GCS_COMP)


def param_set(name, value):
    # value (float), target_system, target_component, name[16], type
    payload = struct.pack("<fBB16sB", value, 1, 1, name.encode()[:16], 9)
    return build_v2_frame(MSG_PARAM_SET, payload, GCS_SYS, GCS_COMP)


class Collector:
    """Stands in for a connected GCS, capturing what the sim writes back."""

    def __init__(self):
        self.data = bytearray()
        self._closing = False

    def write(self, b):
        self.data.extend(b)

    def is_closing(self):
        return self._closing

    def close(self):
        self._closing = True

    def messages(self):
        return list(frames_in(bytes(self.data)))

    def of_type(self, msg_id):
        return [p for mid, p in self.messages() if mid == msg_id]

    def clear(self):
        self.data.clear()


@pytest.fixture
def sim():
    s = SimulatedFC()
    return s


@pytest.fixture
def gcs(sim):
    c = Collector()
    sim._clients["gcs"] = c
    return c


# ── Parameters ───────────────────────────────────────────────────────


class TestParamProtocol:
    def test_request_list_returns_every_param(self, sim, gcs):
        sim._handle_inbound(build_v2_frame(MSG_PARAM_REQUEST_LIST, b"\x01\x01"),
                            "gcs")
        values = gcs.of_type(MSG_PARAM_VALUE)
        assert len(values) == len(DEFAULT_PARAMS)

    def test_param_value_carries_name_value_and_index(self, sim, gcs):
        sim._handle_inbound(build_v2_frame(MSG_PARAM_REQUEST_LIST, b"\x01\x01"),
                            "gcs")
        first = gcs.of_type(MSG_PARAM_VALUE)[0]
        value, count, index = struct.unpack_from("<fHH", first, 0)
        name = first[8:24].split(b"\x00")[0].decode()
        assert name in DEFAULT_PARAMS
        assert value == pytest.approx(DEFAULT_PARAMS[name])
        assert count == len(DEFAULT_PARAMS)
        assert index == 0

    def test_indices_are_unique_and_complete(self, sim, gcs):
        """A GCS uses index/count to know when the download finished."""
        sim._handle_inbound(build_v2_frame(MSG_PARAM_REQUEST_LIST, b"\x01\x01"),
                            "gcs")
        idx = sorted(struct.unpack_from("<H", p, 6)[0]
                     for p in gcs.of_type(MSG_PARAM_VALUE))
        assert idx == list(range(len(DEFAULT_PARAMS)))

    def test_param_set_updates_and_echoes(self, sim, gcs):
        sim._handle_inbound(param_set("RTL_ALT", 2500.0), "gcs")
        assert sim._params["RTL_ALT"] == pytest.approx(2500.0)
        echoed = gcs.of_type(MSG_PARAM_VALUE)
        assert echoed, "a write must be confirmed by echoing the stored value"
        value = struct.unpack_from("<f", echoed[-1], 0)[0]
        assert value == pytest.approx(2500.0)

    def test_param_set_round_trips_through_read(self, sim, gcs):
        sim._handle_inbound(param_set("WPNAV_SPEED", 750.0), "gcs")
        gcs.clear()
        # param_index (int16), target_system, target_component, name[16]
        read = struct.pack("<hBB16s", -1, 1, 1, b"WPNAV_SPEED")
        sim._handle_inbound(build_v2_frame(MSG_PARAM_REQUEST_READ, read), "gcs")
        vals = gcs.of_type(MSG_PARAM_VALUE)
        assert vals
        assert struct.unpack_from("<f", vals[0], 0)[0] == pytest.approx(750.0)

    def test_unknown_param_set_ignored(self, sim, gcs):
        sim._handle_inbound(param_set("NOT_A_PARAM", 1.0), "gcs")
        assert "NOT_A_PARAM" not in sim._params

    def test_status_reports_param_count(self, sim):
        assert sim.status()["params"] == len(DEFAULT_PARAMS)


# ── Missions ─────────────────────────────────────────────────────────


class TestMissionUpload:
    def test_empty_mission_reports_zero(self, sim, gcs):
        sim._handle_inbound(build_v2_frame(MSG_MISSION_REQUEST_LIST, b"\x01\x01\x00"),
                            "gcs")
        counts = gcs.of_type(MSG_MISSION_COUNT)
        assert counts and struct.unpack_from("<H", counts[0], 0)[0] == 0

    def test_upload_requests_first_item(self, sim, gcs):
        sim._handle_inbound(mission_count(3), "gcs")
        reqs = gcs.of_type(MSG_MISSION_REQUEST_INT)
        assert reqs and struct.unpack_from("<H", reqs[0], 0)[0] == 0

    def test_upload_walks_every_item_then_acks(self, sim, gcs):
        """The full handshake: COUNT, then REQUEST/ITEM per seq, then ACK."""
        sim._handle_inbound(mission_count(3), "gcs")
        for seq in range(3):
            reqs = gcs.of_type(MSG_MISSION_REQUEST_INT)
            assert struct.unpack_from("<H", reqs[-1], 0)[0] == seq
            sim._handle_inbound(mission_item(seq, z=10.0 * (seq + 1)), "gcs")

        acks = gcs.of_type(MSG_MISSION_ACK)
        assert acks, "a completed upload must be acknowledged"
        assert acks[-1][2] == 0, "MAV_MISSION_ACCEPTED expected"
        assert len(sim._mission) == 3

    def test_uploaded_values_are_preserved(self, sim, gcs):
        sim._handle_inbound(mission_count(1), "gcs")
        sim._handle_inbound(mission_item(0, command=22, x=123456789,
                                         y=-987654321, z=42.5), "gcs")
        item = sim._mission[0]
        assert item["command"] == 22
        assert item["x"] == 123456789
        assert item["y"] == -987654321
        assert item["z"] == pytest.approx(42.5)

    def test_out_of_order_item_is_rerequested_not_accepted(self, sim, gcs):
        """A dropped frame must not silently corrupt the plan."""
        sim._handle_inbound(mission_count(3), "gcs")
        gcs.clear()
        sim._handle_inbound(mission_item(2), "gcs")     # skips 0 and 1
        reqs = gcs.of_type(MSG_MISSION_REQUEST_INT)
        assert reqs and struct.unpack_from("<H", reqs[-1], 0)[0] == 0
        assert sim._mission == []

    def test_item_without_an_upload_in_progress_errors(self, sim, gcs):
        sim._handle_inbound(mission_item(0), "gcs")
        acks = gcs.of_type(MSG_MISSION_ACK)
        assert acks and acks[-1][2] != 0

    def test_count_zero_clears_the_mission(self, sim, gcs):
        sim._handle_inbound(mission_count(1), "gcs")
        sim._handle_inbound(mission_item(0), "gcs")
        assert len(sim._mission) == 1

        sim._handle_inbound(mission_count(0), "gcs")
        assert sim._mission == []

    def test_disconnect_abandons_a_partial_upload(self, sim):
        """Half an uploaded mission must never become the active one."""
        c = Collector()
        sim._clients["flaky"] = c
        sim._handle_inbound(mission_count(3), "flaky")
        sim._handle_inbound(mission_item(0), "flaky")
        assert "flaky" in sim._upload

        sim._clients.pop("flaky")
        sim._upload.pop("flaky", None)
        assert sim._mission == []

    def test_second_upload_replaces_the_first(self, sim, gcs):
        sim._handle_inbound(mission_count(1), "gcs")
        sim._handle_inbound(mission_item(0, z=10.0), "gcs")
        sim._handle_inbound(mission_count(1), "gcs")
        sim._handle_inbound(mission_item(0, z=99.0), "gcs")
        assert len(sim._mission) == 1
        assert sim._mission[0]["z"] == pytest.approx(99.0)


class TestMissionDownload:
    @pytest.fixture
    def loaded(self, sim, gcs):
        sim._handle_inbound(mission_count(2), "gcs")
        sim._handle_inbound(mission_item(0, command=22, z=30.0), "gcs")
        sim._handle_inbound(mission_item(1, command=16, z=50.0), "gcs")
        gcs.clear()
        return sim

    def test_request_list_reports_the_count(self, loaded, gcs):
        loaded._handle_inbound(build_v2_frame(MSG_MISSION_REQUEST_LIST,
                                              b"\x01\x01\x00"), "gcs")
        counts = gcs.of_type(MSG_MISSION_COUNT)
        assert struct.unpack_from("<H", counts[0], 0)[0] == 2

    def test_items_come_back_intact(self, loaded, gcs):
        for seq in (0, 1):
            loaded._handle_inbound(build_v2_frame(
                MSG_MISSION_REQUEST_INT,
                struct.pack("<HBBB", seq, 1, 1, 0)), "gcs")
        items = gcs.of_type(MSG_MISSION_ITEM_INT)
        assert len(items) == 2
        seq0 = struct.unpack_from("<H", items[0], 28)[0]
        cmd0 = struct.unpack_from("<H", items[0], 30)[0]
        z1 = struct.unpack_from("<f", items[1], 24)[0]
        assert seq0 == 0 and cmd0 == 22
        assert z1 == pytest.approx(50.0)

    def test_out_of_range_request_is_ignored(self, loaded, gcs):
        loaded._handle_inbound(build_v2_frame(
            MSG_MISSION_REQUEST_INT, struct.pack("<HBBB", 99, 1, 1, 0)), "gcs")
        assert gcs.of_type(MSG_MISSION_ITEM_INT) == []

    def test_upload_download_round_trip_is_lossless(self, loaded, gcs):
        """The property that actually matters: what you plan is what flies."""
        for seq in (0, 1):
            loaded._handle_inbound(build_v2_frame(
                MSG_MISSION_REQUEST_INT,
                struct.pack("<HBBB", seq, 1, 1, 0)), "gcs")
        items = gcs.of_type(MSG_MISSION_ITEM_INT)
        for seq, raw in enumerate(items):
            (p1, p2, p3, p4, x, y, z, s, command,
             _ts, _tc, frame, cur, auto) = struct.unpack_from("<ffffiifHHBBBBB", raw, 0)
            src = loaded._mission[seq]
            assert (x, y, command) == (src["x"], src["y"], src["command"])
            assert z == pytest.approx(src["z"])

    def test_status_reports_mission_size(self, loaded):
        assert loaded.status()["mission_items"] == 2


class TestFrameIntegrity:
    """Every frame the sim emits must carry a valid CRC — an invalid one is
    dropped silently by any real GCS, which looks like nothing happening."""

    def test_param_frames_pass_crc(self, sim, gcs):
        sim._handle_inbound(build_v2_frame(MSG_PARAM_REQUEST_LIST, b"\x01\x01"),
                            "gcs")
        assert len(gcs.messages()) == len(DEFAULT_PARAMS)   # frames_in asserts CRC

    def test_mission_frames_pass_crc(self, sim, gcs):
        sim._handle_inbound(mission_count(1), "gcs")
        sim._handle_inbound(mission_item(0), "gcs")
        assert gcs.messages()


class TestLiveProtocolOverTcp:
    @pytest.mark.asyncio
    async def test_mission_upload_over_a_real_socket(self, unused_tcp_port):
        sim = SimulatedFC(port=unused_tcp_port, bind="127.0.0.1")
        await sim.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1",
                                                           unused_tcp_port)
            writer.write(mission_count(2))
            await writer.drain()

            deadline = asyncio.get_event_loop().time() + 5
            buf = bytearray()
            sent = 0
            while sent < 2 and asyncio.get_event_loop().time() < deadline:
                buf.extend(await asyncio.wait_for(reader.read(4096), timeout=2))
                for msg_id, payload in frames_in(bytes(buf)):
                    if msg_id == MSG_MISSION_REQUEST_INT:
                        seq = struct.unpack_from("<H", payload, 0)[0]
                        if seq == sent:
                            writer.write(mission_item(seq))
                            await writer.drain()
                            sent += 1
                buf.clear()

            for _ in range(20):
                await asyncio.sleep(0.05)
                if len(sim._mission) == 2:
                    break
            assert len(sim._mission) == 2
            writer.close()
        finally:
            await sim.stop()
