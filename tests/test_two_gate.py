"""Tests for the two-gate authorization model.

Gate 1: Role — does the client's role permit this command group?
Gate 2: Ownership — does the client own the vehicle?
Payload bypass: payload commands skip Gate 2 when configured.
"""

from mavguard.filtering import CommandGroup, Role, get_command_group, role_allows
from mavguard.ownership import OwnershipEngine


class TestGate1Role:
    def test_pilot_passes_flight(self):
        assert role_allows(Role.PILOT, CommandGroup.FLIGHT)

    def test_pilot_passes_payload(self):
        assert role_allows(Role.PILOT, CommandGroup.PAYLOAD)

    def test_pilot_passes_config(self):
        assert role_allows(Role.PILOT, CommandGroup.CONFIG)

    def test_payload_op_blocked_flight(self):
        assert not role_allows(Role.PAYLOAD_OP, CommandGroup.FLIGHT)

    def test_payload_op_passes_payload(self):
        assert role_allows(Role.PAYLOAD_OP, CommandGroup.PAYLOAD)

    def test_payload_op_blocked_config(self):
        assert not role_allows(Role.PAYLOAD_OP, CommandGroup.CONFIG)

    def test_observer_blocked_everything(self):
        assert not role_allows(Role.OBSERVER, CommandGroup.FLIGHT)
        assert not role_allows(Role.OBSERVER, CommandGroup.PAYLOAD)
        assert not role_allows(Role.OBSERVER, CommandGroup.CONFIG)


class TestGate2Ownership:
    def test_unowned_allows_anyone(self):
        engine = OwnershipEngine()
        assert engine.check_command("alice")
        assert engine.check_command("bob")

    def test_owned_blocks_non_owner(self):
        engine = OwnershipEngine()
        engine.claim("alice")
        assert engine.check_command("alice")
        assert not engine.check_command("bob")

    def test_released_allows_again(self):
        engine = OwnershipEngine()
        engine.claim("alice")
        engine.release("alice")
        assert engine.check_command("bob")


class TestTwoGateCombined:
    """Simulate the full two-gate check as broker._on_client_data does it."""

    def _check(self, role, group, owner_id, client_id, payload_bypass=True):
        # Gate 1
        if not role_allows(role, group):
            return "denied_role"
        # Payload bypass
        if group == CommandGroup.PAYLOAD and payload_bypass:
            return "allowed"
        # Gate 2
        engine = OwnershipEngine()
        if owner_id:
            engine.claim(owner_id)
        if engine.check_command(client_id):
            return "allowed"
        return "denied_ownership"

    def test_pilot_owner_flight_allowed(self):
        assert self._check(Role.PILOT, CommandGroup.FLIGHT, "alice", "alice") == "allowed"

    def test_pilot_non_owner_flight_denied(self):
        assert self._check(Role.PILOT, CommandGroup.FLIGHT, "alice", "bob") == "denied_ownership"

    def test_pilot_unowned_flight_allowed(self):
        assert self._check(Role.PILOT, CommandGroup.FLIGHT, None, "bob") == "allowed"

    def test_payload_op_payload_bypasses_ownership(self):
        assert self._check(Role.PAYLOAD_OP, CommandGroup.PAYLOAD, "alice", "bob") == "allowed"

    def test_payload_op_payload_no_bypass(self):
        assert self._check(Role.PAYLOAD_OP, CommandGroup.PAYLOAD, "alice", "bob", payload_bypass=False) == "denied_ownership"

    def test_payload_op_flight_denied_at_gate1(self):
        assert self._check(Role.PAYLOAD_OP, CommandGroup.FLIGHT, None, "bob") == "denied_role"

    def test_observer_everything_denied_at_gate1(self):
        assert self._check(Role.OBSERVER, CommandGroup.FLIGHT, None, "bob") == "denied_role"
        assert self._check(Role.OBSERVER, CommandGroup.PAYLOAD, None, "bob") == "denied_role"
        assert self._check(Role.OBSERVER, CommandGroup.CONFIG, None, "bob") == "denied_role"

    def test_pilot_config_requires_ownership(self):
        assert self._check(Role.PILOT, CommandGroup.CONFIG, "alice", "bob") == "denied_ownership"
        assert self._check(Role.PILOT, CommandGroup.CONFIG, "alice", "alice") == "allowed"


class TestCommandGroupToGateMapping:
    """Verify that MAVLink message IDs land in the expected command groups."""

    def test_set_mode_is_flight(self):
        assert get_command_group(11) == CommandGroup.FLIGHT

    def test_rc_override_is_flight(self):
        assert get_command_group(70) == CommandGroup.FLIGHT

    def test_manual_control_is_flight(self):
        assert get_command_group(69) == CommandGroup.FLIGHT

    def test_param_set_is_config(self):
        assert get_command_group(23) == CommandGroup.CONFIG

    def test_mission_item_is_config(self):
        assert get_command_group(39) == CommandGroup.CONFIG
        assert get_command_group(73) == CommandGroup.CONFIG

    def test_gimbal_is_payload(self):
        assert get_command_group(201) == CommandGroup.PAYLOAD  # GIMBAL_MANAGER_SET_ATTITUDE
        assert get_command_group(282) == CommandGroup.PAYLOAD  # GIMBAL_MANAGER_SET_PITCHYAW

    def test_command_long_gimbal_is_payload(self):
        assert get_command_group(76, mav_cmd=1000) == CommandGroup.PAYLOAD  # MAV_CMD_DO_GIMBAL_MANAGER_PITCHYAW

    def test_command_long_unknown_is_flight(self):
        assert get_command_group(76, mav_cmd=22) == CommandGroup.FLIGHT  # MAV_CMD_NAV_LOITER_UNLIM

    def test_heartbeat_is_passthrough(self):
        assert get_command_group(0) == CommandGroup.PASSTHROUGH


class TestApplyPolicy:
    """Broker.apply_policy() hot-applies hub overrides without a restart."""

    def _broker(self, **overrides):
        from mavguard.config import MavguardConfig
        from mavguard.broker import Broker
        cfg = MavguardConfig()
        cfg.security.tier = "minimal"
        cfg.protocol.default_role = overrides.get("default_role", "pilot")
        return Broker(cfg)

    def test_changes_default_role(self):
        b = self._broker(default_role="pilot")
        assert b._default_role == Role.PILOT
        b.apply_policy({"default_role": "observer"})
        assert b._default_role == Role.OBSERVER

    def test_sets_allowed_pilots(self):
        b = self._broker()
        assert b._pilot_ids == set()
        b.apply_policy({"allowed_pilots": ["alice", "bob"]})
        assert b._pilot_ids == {"alice", "bob"}

    def test_sets_allowed_payload_ops(self):
        b = self._broker()
        b.apply_policy({"allowed_payload_ops": ["cam-op"]})
        assert b._payload_op_ids == {"cam-op"}

    def test_ignores_unknown_role(self):
        b = self._broker(default_role="pilot")
        b.apply_policy({"default_role": "superadmin"})
        assert b._default_role == Role.PILOT

    def test_partial_policy_leaves_other_fields(self):
        b = self._broker()
        b.apply_policy({"allowed_pilots": ["alice"]})
        b.apply_policy({"default_role": "observer"})
        assert b._pilot_ids == {"alice"}
        assert b._default_role == Role.OBSERVER
