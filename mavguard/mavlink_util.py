"""MAVLink frame parsing and message ID extraction from raw byte streams."""

from __future__ import annotations

import struct

MAVLINK_V1_STX = 0xFE
MAVLINK_V2_STX = 0xFD

# Minimum frame sizes (header + checksum, no payload)
V1_HEADER_LEN = 6
V1_CHECKSUM_LEN = 2
V2_HEADER_LEN = 10
V2_CHECKSUM_LEN = 2
V2_SIGNATURE_LEN = 13


def extract_frames(buf: bytearray) -> list[tuple[bytes, int]]:
    """Extract complete MAVLink frames from a byte buffer.

    Returns a list of (frame_bytes, message_id) tuples.
    Consumes extracted frames from buf in-place.
    """
    frames = []
    while True:
        # Find next start byte
        v1_pos = _find_byte(buf, MAVLINK_V1_STX)
        v2_pos = _find_byte(buf, MAVLINK_V2_STX)

        if v1_pos < 0 and v2_pos < 0:
            buf.clear()
            break

        if v1_pos < 0:
            start = v2_pos
        elif v2_pos < 0:
            start = v1_pos
        else:
            start = min(v1_pos, v2_pos)

        # Discard garbage before the start byte
        if start > 0:
            del buf[:start]

        if not buf:
            break

        stx = buf[0]

        if stx == MAVLINK_V1_STX:
            frame = _try_extract_v1(buf)
        else:
            frame = _try_extract_v2(buf)

        if frame is None:
            break

        frame_bytes, msg_id = frame
        frames.append((frame_bytes, msg_id))

    return frames


def _try_extract_v1(buf: bytearray) -> tuple[bytes, int] | None:
    if len(buf) < V1_HEADER_LEN:
        return None

    payload_len = buf[1]
    frame_len = V1_HEADER_LEN + payload_len + V1_CHECKSUM_LEN

    if len(buf) < frame_len:
        return None

    msg_id = buf[5]
    frame_bytes = bytes(buf[:frame_len])
    del buf[:frame_len]
    return frame_bytes, msg_id


def _try_extract_v2(buf: bytearray) -> tuple[bytes, int] | None:
    if len(buf) < V2_HEADER_LEN:
        return None

    payload_len = buf[1]
    incompat_flags = buf[2]
    has_signature = bool(incompat_flags & 0x01)

    frame_len = V2_HEADER_LEN + payload_len + V2_CHECKSUM_LEN
    if has_signature:
        frame_len += V2_SIGNATURE_LEN

    if len(buf) < frame_len:
        return None

    msg_id = buf[7] | (buf[8] << 8) | (buf[9] << 16)
    frame_bytes = bytes(buf[:frame_len])
    del buf[:frame_len]
    return frame_bytes, msg_id


def _find_byte(buf: bytearray, byte: int) -> int:
    try:
        return buf.index(byte)
    except ValueError:
        return -1


def get_system_id(frame: bytes) -> int:
    """Extract source system ID from a MAVLink frame."""
    if frame[0] == MAVLINK_V1_STX:
        return frame[3]
    elif frame[0] == MAVLINK_V2_STX:
        return frame[5]
    return 0


def get_component_id(frame: bytes) -> int:
    """Extract source component ID from a MAVLink frame."""
    if frame[0] == MAVLINK_V1_STX:
        return frame[4]
    elif frame[0] == MAVLINK_V2_STX:
        return frame[6]
    return 0


def build_heartbeat_v2(system_id: int, component_id: int, seq: int) -> bytes:
    """Build a MAVLink v2 HEARTBEAT message (msg_id=0).

    Type=MAV_TYPE_ONBOARD_CONTROLLER(18), autopilot=MAV_AUTOPILOT_INVALID(8),
    base_mode=0, custom_mode=0, system_status=MAV_STATE_ACTIVE(4).
    """
    from pymavlink.dialects.v20 import common as mavlink2

    mav = mavlink2.MAVLink(None)
    mav.srcSystem = system_id
    mav.srcComponent = component_id
    mav.seq = seq % 256
    msg = mav.heartbeat_encode(
        type=18,  # MAV_TYPE_ONBOARD_CONTROLLER
        autopilot=8,  # MAV_AUTOPILOT_INVALID
        base_mode=0,
        custom_mode=0,
        system_status=4,  # MAV_STATE_ACTIVE
    )
    return msg.pack(mav)


def build_command_ack_v2(
    system_id: int,
    component_id: int,
    command: int,
    result: int,
    target_system: int,
    target_component: int,
    seq: int,
) -> bytes:
    """Build a MAVLink v2 COMMAND_ACK (msg_id=77)."""
    from pymavlink.dialects.v20 import common as mavlink2

    mav = mavlink2.MAVLink(None)
    mav.srcSystem = system_id
    mav.srcComponent = component_id
    mav.seq = seq % 256
    msg = mav.command_ack_encode(
        command=command,
        result=result,
        progress=0,
        result_param2=0,
        target_system=target_system,
        target_component=target_component,
    )
    return msg.pack(mav)
