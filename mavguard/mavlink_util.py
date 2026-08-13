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


def build_statustext_v2(
    system_id: int,
    component_id: int,
    severity: int,
    text: str,
    seq: int,
) -> bytes:
    """Build a MAVLink v2 STATUSTEXT message (msg_id=253).

    severity: MAV_SEVERITY enum (4=WARNING triggers QGC voice).
    text: up to 50 chars (MAVLink spec limit); truncated if longer.
    """
    from pymavlink.dialects.v20 import common as mavlink2

    mav = mavlink2.MAVLink(None)
    mav.srcSystem = system_id
    mav.srcComponent = component_id
    mav.seq = seq % 256
    msg = mav.statustext_encode(
        severity=severity,
        text=text[:50].encode("ascii", errors="replace"),
    )
    return msg.pack(mav)


def build_control_status_v2(
    system_id: int,
    component_id: int,
    sysid_in_control: int,
    compid_in_control: int,
    seq: int,
) -> bytes:
    """Build a CONTROL_STATUS message (msg_id=512, development dialect).

    Since this is a development message not in all pymavlink builds,
    we construct the raw v2 frame manually.

    Payload (9 bytes):
      uint8  sysid_in_control
      uint8  compid_in_control
      uint8  flags (0)
      uint8  takeover_allowed (1 = yes)
      uint32 timeout (0)
      uint8  num_operators (0)
    """
    msg_id = 512
    payload = struct.pack(
        "<BBBBI B",
        sysid_in_control,
        compid_in_control,
        0,  # flags
        1,  # takeover_allowed
        0,  # timeout
        0,  # num_operators
    )
    return _build_raw_v2_frame(system_id, component_id, msg_id, payload, seq)


def _build_raw_v2_frame(
    system_id: int,
    component_id: int,
    msg_id: int,
    payload: bytes,
    seq: int,
) -> bytes:
    """Assemble a raw MAVLink v2 frame with CRC."""
    header = struct.pack(
        "<BBBBBBBHB",
        MAVLINK_V2_STX,
        len(payload),
        0,  # incompat_flags
        0,  # compat_flags
        seq % 256,
        system_id,
        component_id,
        msg_id & 0xFFFF,
        (msg_id >> 16) & 0xFF,
    )
    data = header + payload
    # MAVLink CRC: X.25 over bytes[1:] (skip STX), then seed with CRC_EXTRA
    crc = _mavlink_crc(data[1:], msg_id)
    return data + struct.pack("<H", crc)


# CRC extras for messages we build raw frames for
_CRC_EXTRA: dict[int, int] = {
    66: 148,   # REQUEST_DATA_STREAM
    512: 100,  # CONTROL_STATUS — from development dialect
}

# MAV_DATA_STREAM ids. ALL (0) is the blunt instrument and the one every
# ArduPilot build honours; the rest let a bandwidth-constrained link ask for
# only what it renders.
STREAM_ALL = 0
STREAM_RAW_SENSORS = 1
STREAM_EXTENDED_STATUS = 2
STREAM_POSITION = 6
STREAM_EXTRA1 = 10          # ATTITUDE
STREAM_EXTRA2 = 11          # VFR_HUD
STREAM_EXTRA3 = 12


def build_request_data_stream_v2(
    system_id: int,
    component_id: int,
    target_system: int,
    target_component: int,
    stream_id: int,
    rate_hz: int,
    seq: int,
    start: bool = True,
) -> bytes:
    """Ask the autopilot to start streaming telemetry.

    ArduPilot does not volunteer telemetry on a link nobody has asked. Against
    a stock SITL, a client that only listens sees HEARTBEAT and nothing else —
    no ATTITUDE, no GLOBAL_POSITION_INT — which presents as a vehicle that is
    connected and completely blank. Real autopilots over serial usually have
    non-zero SRn_* defaults and so appear to work without this, which is
    exactly why the gap survived: the failure only shows up on TCP/UDP links.

    Field order is the size-sorted wire layout: rate (u16) before the u8s.
    """
    payload = struct.pack(
        "<HBBBB",
        rate_hz & 0xFFFF,
        target_system,
        target_component,
        stream_id,
        1 if start else 0,
    )
    return _build_raw_v2_frame(system_id, component_id, 66, payload, seq)


def _mavlink_crc(data: bytes, msg_id: int) -> int:
    """X.25 CRC with MAVLink CRC_EXTRA seed."""
    crc = 0xFFFF
    for b in data:
        tmp = b ^ (crc & 0xFF)
        tmp ^= (tmp << 4) & 0xFF
        crc = (crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)
        crc &= 0xFFFF
    # Seed with CRC_EXTRA
    extra = _CRC_EXTRA.get(msg_id, 0)
    tmp = extra ^ (crc & 0xFF)
    tmp ^= (tmp << 4) & 0xFF
    crc = (crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)
    crc &= 0xFFFF
    return crc


def build_change_operator_control_ack_v2(
    system_id: int,
    component_id: int,
    gcs_system_id: int,
    control_request: int,
    ack: int,
    seq: int,
) -> bytes:
    """Build CHANGE_OPERATOR_CONTROL_ACK (msg_id=6).

    ack values: 0=ACK, 1=NACK (wrong passkey), 2=NACK (already under control),
                3=NACK (not requesting).
    """
    from pymavlink.dialects.v20 import common as mavlink2

    mav = mavlink2.MAVLink(None)
    mav.srcSystem = system_id
    mav.srcComponent = component_id
    mav.seq = seq % 256
    msg = mav.change_operator_control_ack_encode(
        gcs_system_id=gcs_system_id,
        control_request=control_request,
        ack=ack,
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
