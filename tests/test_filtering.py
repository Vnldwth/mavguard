"""Tests for MAVLink message classification."""

from mavguard.filtering import COMMAND_MSG_IDS, is_command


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
    assert is_command(20) is False  # PARAM_REQUEST_READ
    assert is_command(21) is False  # PARAM_REQUEST_LIST


def test_statustext_is_passthrough():
    assert is_command(253) is False


def test_extra_command_ids():
    assert is_command(999) is False
    assert is_command(999, extra_command_ids={999}) is True


def test_all_command_ids_are_classified():
    for msg_id in COMMAND_MSG_IDS:
        assert is_command(msg_id) is True
