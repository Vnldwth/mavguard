"""MAVLink message classification: command vs passthrough.

Command messages are blocked when the sender is not the current owner.
Passthrough messages (telemetry, read-only queries) always flow.
"""

from __future__ import annotations

COMMAND_MSG_IDS: set[int] = {
    11,   # SET_MODE
    23,   # PARAM_SET
    39,   # MISSION_ITEM
    41,   # MISSION_SET_CURRENT
    44,   # MISSION_COUNT
    45,   # MISSION_CLEAR_ALL
    48,   # SET_GPS_GLOBAL_ORIGIN
    69,   # MANUAL_CONTROL
    70,   # RC_CHANNELS_OVERRIDE
    73,   # MISSION_ITEM_INT
    75,   # COMMAND_INT
    76,   # COMMAND_LONG
    82,   # SET_ATTITUDE_TARGET
    84,   # SET_POSITION_TARGET_LOCAL_NED
    86,   # SET_POSITION_TARGET_GLOBAL_INT
    233,  # GPS_INPUT
    400,  # COMPONENT_INFORMATION (can trigger actions)
}


def is_command(msg_id: int, extra_command_ids: set[int] | None = None) -> bool:
    """Return True if this message ID represents a command that should be
    subject to ownership checks."""
    if msg_id in COMMAND_MSG_IDS:
        return True
    if extra_command_ids and msg_id in extra_command_ids:
        return True
    return False
