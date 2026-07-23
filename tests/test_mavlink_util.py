"""Tests for MAVLink frame parsing."""

from mavguard.mavlink_util import (
    MAVLINK_V1_STX,
    MAVLINK_V2_STX,
    extract_frames,
    get_component_id,
    get_system_id,
)


def _make_v1_frame(msg_id: int, payload_len: int = 0, sys_id: int = 1, comp_id: int = 1) -> bytes:
    """Build a minimal valid-looking MAVLink v1 frame."""
    header = bytes([
        MAVLINK_V1_STX,
        payload_len,
        0,          # seq
        sys_id,
        comp_id,
        msg_id,
    ])
    payload = bytes(payload_len)
    checksum = bytes(2)
    return header + payload + checksum


def _make_v2_frame(msg_id: int, payload_len: int = 0, sys_id: int = 1, comp_id: int = 1) -> bytes:
    """Build a minimal valid-looking MAVLink v2 frame."""
    header = bytes([
        MAVLINK_V2_STX,
        payload_len,
        0,          # incompat_flags
        0,          # compat_flags
        0,          # seq
        sys_id,
        comp_id,
        msg_id & 0xFF,
        (msg_id >> 8) & 0xFF,
        (msg_id >> 16) & 0xFF,
    ])
    payload = bytes(payload_len)
    checksum = bytes(2)
    return header + payload + checksum


def test_extract_v1_frame():
    frame = _make_v1_frame(0, payload_len=9)
    buf = bytearray(frame)
    frames = extract_frames(buf)
    assert len(frames) == 1
    assert frames[0][1] == 0  # msg_id = HEARTBEAT
    assert len(buf) == 0


def test_extract_v2_frame():
    frame = _make_v2_frame(0, payload_len=9)
    buf = bytearray(frame)
    frames = extract_frames(buf)
    assert len(frames) == 1
    assert frames[0][1] == 0
    assert len(buf) == 0


def test_extract_multiple_frames():
    f1 = _make_v2_frame(0, payload_len=9)
    f2 = _make_v2_frame(76, payload_len=30)
    buf = bytearray(f1 + f2)
    frames = extract_frames(buf)
    assert len(frames) == 2
    assert frames[0][1] == 0
    assert frames[1][1] == 76


def test_extract_with_garbage_prefix():
    garbage = bytes([0x00, 0x42, 0xFF])
    frame = _make_v2_frame(30, payload_len=5)
    buf = bytearray(garbage + frame)
    frames = extract_frames(buf)
    assert len(frames) == 1
    assert frames[0][1] == 30


def test_extract_incomplete_frame():
    frame = _make_v2_frame(0, payload_len=9)
    buf = bytearray(frame[:5])  # truncated
    frames = extract_frames(buf)
    assert len(frames) == 0
    assert len(buf) > 0  # data preserved for next read


def test_extract_empty_buffer():
    buf = bytearray()
    frames = extract_frames(buf)
    assert len(frames) == 0


def test_get_system_id_v1():
    frame = _make_v1_frame(0, sys_id=42)
    assert get_system_id(frame) == 42


def test_get_system_id_v2():
    frame = _make_v2_frame(0, sys_id=42)
    assert get_system_id(frame) == 42


def test_get_component_id_v1():
    frame = _make_v1_frame(0, comp_id=191)
    assert get_component_id(frame) == 191


def test_get_component_id_v2():
    frame = _make_v2_frame(0, comp_id=191)
    assert get_component_id(frame) == 191


def test_v2_large_msg_id():
    frame = _make_v2_frame(300, payload_len=5)
    buf = bytearray(frame)
    frames = extract_frames(buf)
    assert len(frames) == 1
    assert frames[0][1] == 300
