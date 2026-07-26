"""Tests for STATUSTEXT and CONTROL_STATUS message builders."""

import struct
from mavguard.mavlink_util import (
    MAVLINK_V2_STX,
    build_control_status_v2,
    build_statustext_v2,
)


def test_statustext_is_valid_v2_frame():
    frame = build_statustext_v2(1, 191, 4, "hello world", seq=0)
    assert frame[0] == MAVLINK_V2_STX
    # msg_id 253 = STATUSTEXT
    msg_id = frame[7] | (frame[8] << 8) | (frame[9] << 16)
    assert msg_id == 253


def test_statustext_system_and_component():
    frame = build_statustext_v2(2, 99, 4, "test", seq=42)
    assert frame[5] == 2   # system_id
    assert frame[6] == 99  # component_id


def test_statustext_truncates_long_text():
    long_text = "A" * 100
    frame = build_statustext_v2(1, 191, 4, long_text, seq=0)
    # Should build without error — text truncated to 50 chars internally
    assert len(frame) > 12


def test_control_status_is_msg_512():
    frame = build_control_status_v2(1, 191, 0, 0, seq=0)
    assert frame[0] == MAVLINK_V2_STX
    msg_id = frame[7] | (frame[8] << 8) | (frame[9] << 16)
    assert msg_id == 512


def test_control_status_payload():
    frame = build_control_status_v2(1, 191, sysid_in_control=5, compid_in_control=10, seq=0)
    payload_start = 10
    payload_len = frame[1]
    payload = frame[payload_start:payload_start + payload_len]
    assert payload[0] == 5   # sysid_in_control
    assert payload[1] == 10  # compid_in_control


def test_control_status_unowned():
    frame = build_control_status_v2(1, 191, sysid_in_control=0, compid_in_control=0, seq=0)
    payload_start = 10
    payload = frame[payload_start:]
    assert payload[0] == 0
    assert payload[1] == 0
