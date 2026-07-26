"""Tests for MAVLink message classification and role-based filtering."""

from mavguard.filtering import (
    COMMAND_MSG_IDS,
    CONFIG_CMD_IDS,
    CommandGroup,
    FLIGHT_CMD_IDS,
    META_CMD_IDS,
    PAYLOAD_CMD_IDS,
    PAYLOAD_MAV_CMDS,
    Role,
    get_command_group,
    is_command,
    role_allows,
)


# ── Backward-compat is_command() ─────────────────────────────────────

def test_command_long_is_command():
    assert is_command(76) is True


def test_command_int_is_command():
    assert is_command(75) is True


def test_set_mode_is_command():
    assert is_command(11) is True


def test_param_set_is_command():
    assert is_command(23) is True


def test_rc_override_is_command():
    assert is_command(70) is True


def test_mission_item_is_command():
    assert is_command(39) is True
    assert is_command(73) is True


def test_heartbeat_is_passthrough():
    assert is_command(0) is False


def test_gps_raw_is_passthrough():
    assert is_command(24) is False


def test_attitude_is_passthrough():
    assert is_command(30) is False


def test_param_request_is_passthrough():
    assert is_command(20) is False
    assert is_command(21) is False


def test_statustext_is_passthrough():
    assert is_command(253) is False


def test_extra_command_ids():
    assert is_command(999) is False
    assert is_command(999, extra_command_ids={999}) is True


def test_all_command_ids_are_classified():
    for msg_id in COMMAND_MSG_IDS:
        assert is_command(msg_id) is True


# ── Command group classification ─────────────────────────────────────

def test_flight_commands_classified():
    for msg_id in FLIGHT_CMD_IDS:
        assert get_command_group(msg_id) == CommandGroup.FLIGHT


def test_payload_commands_classified():
    for msg_id in PAYLOAD_CMD_IDS:
        assert get_command_group(msg_id) == CommandGroup.PAYLOAD


def test_config_commands_classified():
    for msg_id in CONFIG_CMD_IDS:
        assert get_command_group(msg_id) == CommandGroup.CONFIG


def test_meta_commands_default_to_flight():
    for msg_id in META_CMD_IDS:
        assert get_command_group(msg_id) == CommandGroup.FLIGHT


def test_meta_command_with_payload_mav_cmd():
    for mav_cmd in PAYLOAD_MAV_CMDS:
        assert get_command_group(76, mav_cmd=mav_cmd) == CommandGroup.PAYLOAD
        assert get_command_group(75, mav_cmd=mav_cmd) == CommandGroup.PAYLOAD


def test_meta_command_with_unknown_mav_cmd_defaults_flight():
    assert get_command_group(76, mav_cmd=999) == CommandGroup.FLIGHT


def test_passthrough_messages():
    assert get_command_group(0) == CommandGroup.PASSTHROUGH    # HEARTBEAT
    assert get_command_group(24) == CommandGroup.PASSTHROUGH   # GPS_RAW_INT
    assert get_command_group(30) == CommandGroup.PASSTHROUGH   # ATTITUDE
    assert get_command_group(253) == CommandGroup.PASSTHROUGH  # STATUSTEXT


def test_extra_ids_classified_as_flight():
    assert get_command_group(999, extra_command_ids={999}) == CommandGroup.FLIGHT


def test_no_group_overlap():
    assert not (FLIGHT_CMD_IDS & PAYLOAD_CMD_IDS)
    assert not (FLIGHT_CMD_IDS & CONFIG_CMD_IDS)
    assert not (PAYLOAD_CMD_IDS & CONFIG_CMD_IDS)
    assert not (META_CMD_IDS & FLIGHT_CMD_IDS)
    assert not (META_CMD_IDS & PAYLOAD_CMD_IDS)
    assert not (META_CMD_IDS & CONFIG_CMD_IDS)


# ── Role permissions ─────────────────────────────────────────────────

def test_pilot_allows_all_groups():
    assert role_allows(Role.PILOT, CommandGroup.FLIGHT)
    assert role_allows(Role.PILOT, CommandGroup.PAYLOAD)
    assert role_allows(Role.PILOT, CommandGroup.CONFIG)
    assert role_allows(Role.PILOT, CommandGroup.PASSTHROUGH)


def test_payload_op_allows_payload_only():
    assert role_allows(Role.PAYLOAD_OP, CommandGroup.PAYLOAD)
    assert not role_allows(Role.PAYLOAD_OP, CommandGroup.FLIGHT)
    assert not role_allows(Role.PAYLOAD_OP, CommandGroup.CONFIG)
    assert role_allows(Role.PAYLOAD_OP, CommandGroup.PASSTHROUGH)


def test_observer_allows_passthrough_only():
    assert not role_allows(Role.OBSERVER, CommandGroup.FLIGHT)
    assert not role_allows(Role.OBSERVER, CommandGroup.PAYLOAD)
    assert not role_allows(Role.OBSERVER, CommandGroup.CONFIG)
    assert role_allows(Role.OBSERVER, CommandGroup.PASSTHROUGH)


def test_all_roles_allow_passthrough():
    for role in Role:
        assert role_allows(role, CommandGroup.PASSTHROUGH)
