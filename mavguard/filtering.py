"""MAVLink message classification: command groups and role-based filtering.

Three command groups:
  - FLIGHT: vehicle motion commands — require pilot role + ownership
  - PAYLOAD: gimbal/camera commands — require payload-op role, bypass ownership
  - CONFIG: parameter/mission changes — require pilot role + ownership

Three roles:
  - pilot: all command groups, can claim ownership
  - payload-op: payload commands only, bypasses ownership gate
  - observer: telemetry only, no commands
"""

from __future__ import annotations

import enum


class CommandGroup(enum.Enum):
    FLIGHT = "flight"
    PAYLOAD = "payload"
    CONFIG = "config"
    PASSTHROUGH = "passthrough"


class Role(enum.Enum):
    PILOT = "pilot"
    PAYLOAD_OP = "payload-op"
    OBSERVER = "observer"


FLIGHT_CMD_IDS: set[int] = {
    11,   # SET_MODE
    69,   # MANUAL_CONTROL
    70,   # RC_CHANNELS_OVERRIDE
    82,   # SET_ATTITUDE_TARGET
    84,   # SET_POSITION_TARGET_LOCAL_NED
    86,   # SET_POSITION_TARGET_GLOBAL_INT
    233,  # GPS_INPUT
}

PAYLOAD_CMD_IDS: set[int] = {
    201,  # GIMBAL_MANAGER_SET_ATTITUDE
    282,  # GIMBAL_MANAGER_SET_PITCHYAW
    283,  # GIMBAL_DEVICE_SET_ATTITUDE
    262,  # CAMERA_TRIGGER
    2000, # GOPRO_SET_REQUEST
    2002, # GOPRO_SET_RESPONSE
}

CONFIG_CMD_IDS: set[int] = {
    23,   # PARAM_SET
    39,   # MISSION_ITEM
    41,   # MISSION_SET_CURRENT
    44,   # MISSION_COUNT
    45,   # MISSION_CLEAR_ALL
    48,   # SET_GPS_GLOBAL_ORIGIN
    73,   # MISSION_ITEM_INT
    400,  # COMPONENT_INFORMATION
}

# COMMAND_LONG (76) and COMMAND_INT (75) are meta-commands that wrap a
# MAV_CMD enum.  They belong to whichever group the inner MAV_CMD falls
# into, but at the frame level we classify them as flight (most
# restrictive) and let the broker refine via the inner command if needed.
META_CMD_IDS: set[int] = {75, 76}

# Union of all controlled message IDs (backward compat + quick membership test)
COMMAND_MSG_IDS: set[int] = FLIGHT_CMD_IDS | PAYLOAD_CMD_IDS | CONFIG_CMD_IDS | META_CMD_IDS

# MAV_CMD ranges for inner-command classification of COMMAND_LONG/INT
PAYLOAD_MAV_CMDS: set[int] = {
    2000,   # MAV_CMD_DO_DIGICAM_CONFIGURE
    2001,   # MAV_CMD_DO_DIGICAM_CONTROL
    203,    # MAV_CMD_DO_MOUNT_CONTROL (deprecated but common)
    205,    # MAV_CMD_DO_MOUNT_CONFIGURE
    1000,   # MAV_CMD_DO_GIMBAL_MANAGER_PITCHYAW
    1001,   # MAV_CMD_DO_GIMBAL_MANAGER_CONFIGURE
    2500,   # MAV_CMD_IMAGE_START_CAPTURE
    2501,   # MAV_CMD_IMAGE_STOP_CAPTURE
    2502,   # MAV_CMD_DO_TRIGGER_CONTROL
    2504,   # MAV_CMD_VIDEO_START_CAPTURE
    2505,   # MAV_CMD_VIDEO_STOP_CAPTURE
}

CONFIG_MAV_CMDS: set[int] = {
    520,    # MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES
    512,    # MAV_CMD_REQUEST_MESSAGE
}

# Role → allowed command groups
ROLE_PERMISSIONS: dict[Role, set[CommandGroup]] = {
    Role.PILOT: {CommandGroup.FLIGHT, CommandGroup.PAYLOAD, CommandGroup.CONFIG},
    Role.PAYLOAD_OP: {CommandGroup.PAYLOAD},
    Role.OBSERVER: set(),
}


def get_command_group(
    msg_id: int,
    mav_cmd: int | None = None,
    extra_command_ids: set[int] | None = None,
) -> CommandGroup:
    """Classify a MAVLink message into a command group.

    For COMMAND_LONG/COMMAND_INT, pass the inner mav_cmd to refine
    classification.  Without it, meta-commands default to FLIGHT.
    """
    if extra_command_ids and msg_id in extra_command_ids:
        return CommandGroup.FLIGHT

    if msg_id in META_CMD_IDS:
        if mav_cmd is not None:
            if mav_cmd in PAYLOAD_MAV_CMDS:
                return CommandGroup.PAYLOAD
            if mav_cmd in CONFIG_MAV_CMDS:
                return CommandGroup.CONFIG
        return CommandGroup.FLIGHT

    if msg_id in FLIGHT_CMD_IDS:
        return CommandGroup.FLIGHT
    if msg_id in PAYLOAD_CMD_IDS:
        return CommandGroup.PAYLOAD
    if msg_id in CONFIG_CMD_IDS:
        return CommandGroup.CONFIG

    return CommandGroup.PASSTHROUGH


def role_allows(role: Role, group: CommandGroup) -> bool:
    """Check if a role is permitted to send commands in the given group."""
    if group == CommandGroup.PASSTHROUGH:
        return True
    return group in ROLE_PERMISSIONS.get(role, set())


def is_command(msg_id: int, extra_command_ids: set[int] | None = None) -> bool:
    """Backward-compatible: return True if this message is any kind of command."""
    if msg_id in COMMAND_MSG_IDS:
        return True
    if extra_command_ids and msg_id in extra_command_ids:
        return True
    return False
