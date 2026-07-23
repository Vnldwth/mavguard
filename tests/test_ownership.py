"""Tests for the ownership state machine."""

from mavguard.ownership import ActionType, OwnershipEngine, Status


def test_initial_state_is_unowned():
    engine = OwnershipEngine()
    assert engine.status == Status.UNOWNED
    assert engine.owner_id is None


def test_unowned_allows_all_commands():
    engine = OwnershipEngine()
    assert engine.check_command("gcs-alpha") is True
    assert engine.check_command("gcs-bravo") is True


def test_claim_from_unowned():
    engine = OwnershipEngine()
    result = engine.claim("gcs-alpha")
    assert result.allowed is True
    assert engine.status == Status.OWNED
    assert engine.owner_id == "gcs-alpha"


def test_claim_notifies_all():
    engine = OwnershipEngine()
    result = engine.claim("gcs-alpha")
    notify_actions = [a for a in result.actions if a.type == ActionType.NOTIFY_ALL]
    assert len(notify_actions) == 1
    assert notify_actions[0].data["event"] == "claimed"


def test_owned_allows_owner_commands():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    assert engine.check_command("gcs-alpha") is True


def test_owned_denies_non_owner_commands():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    assert engine.check_command("gcs-bravo") is False


def test_claim_when_already_owned_denied():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.claim("gcs-bravo")
    assert result.allowed is False
    assert engine.owner_id == "gcs-alpha"


def test_claim_by_current_owner_is_noop():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.claim("gcs-alpha")
    assert result.allowed is True
    assert engine.owner_id == "gcs-alpha"


def test_release():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.release("gcs-alpha")
    assert result.allowed is True
    assert engine.status == Status.UNOWNED
    assert engine.owner_id is None


def test_release_by_non_owner_denied():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.release("gcs-bravo")
    assert result.allowed is False
    assert engine.owner_id == "gcs-alpha"


def test_release_notifies_all():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.release("gcs-alpha")
    notify_actions = [a for a in result.actions if a.type == ActionType.NOTIFY_ALL]
    assert len(notify_actions) == 1
    assert notify_actions[0].data["event"] == "released"


def test_request_transfer():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.request_transfer("gcs-bravo")
    assert result.allowed is True
    assert engine.status == Status.PENDING
    assert engine.requester_id == "gcs-bravo"


def test_request_when_unowned_denied():
    engine = OwnershipEngine()
    result = engine.request_transfer("gcs-bravo")
    assert result.allowed is False


def test_request_when_already_pending_denied():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.request_transfer("gcs-bravo")
    result = engine.request_transfer("gcs-charlie")
    assert result.allowed is False


def test_approve_transfer():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.request_transfer("gcs-bravo")
    result = engine.approve_transfer("gcs-alpha")
    assert result.allowed is True
    assert engine.status == Status.OWNED
    assert engine.owner_id == "gcs-bravo"


def test_approve_by_non_owner_denied():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.request_transfer("gcs-bravo")
    result = engine.approve_transfer("gcs-bravo")
    assert result.allowed is False
    assert engine.owner_id == "gcs-alpha"


def test_deny_transfer():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.request_transfer("gcs-bravo")
    result = engine.deny_transfer("gcs-alpha")
    assert result.allowed is True
    assert engine.status == Status.OWNED
    assert engine.owner_id == "gcs-alpha"
    assert engine.requester_id is None


def test_force_claim_overrides():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha", priority=0)
    result = engine.force_claim("gcs-safety", priority=10)
    assert result.allowed is True
    assert engine.owner_id == "gcs-safety"
    assert engine.owner_priority == 10


def test_force_claim_denied_if_lower_priority():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha", priority=5)
    engine.owner_priority = 5
    result = engine.force_claim("gcs-bravo", priority=3)
    assert result.allowed is False
    assert engine.owner_id == "gcs-alpha"


def test_disconnect_starts_timer():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.client_disconnected("gcs-alpha")
    timer_actions = [a for a in result.actions if a.type == ActionType.START_DISCONNECT_TIMER]
    assert len(timer_actions) == 1


def test_disconnect_timeout_releases():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.client_disconnected("gcs-alpha")
    result = engine.disconnect_timeout_fired("gcs-alpha")
    assert engine.status == Status.UNOWNED
    assert engine.owner_id is None


def test_reconnect_cancels_timer():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.client_disconnected("gcs-alpha")
    result = engine.client_reconnected("gcs-alpha")
    cancel_actions = [a for a in result.actions if a.type == ActionType.CANCEL_DISCONNECT_TIMER]
    assert len(cancel_actions) == 1
    assert engine.owner_id == "gcs-alpha"


def test_non_owner_disconnect_is_harmless():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    result = engine.client_disconnected("gcs-bravo")
    timer_actions = [a for a in result.actions if a.type == ActionType.START_DISCONNECT_TIMER]
    assert len(timer_actions) == 0
    assert engine.owner_id == "gcs-alpha"


def test_requester_disconnect_cancels_pending():
    engine = OwnershipEngine()
    engine.claim("gcs-alpha")
    engine.request_transfer("gcs-bravo")
    assert engine.status == Status.PENDING
    engine.client_disconnected("gcs-bravo")
    assert engine.status == Status.OWNED
    assert engine.requester_id is None


def test_get_state():
    engine = OwnershipEngine()
    state = engine.get_state()
    assert state["status"] == "unowned"
    assert state["owner"] is None

    engine.claim("gcs-alpha")
    state = engine.get_state()
    assert state["status"] == "owned"
    assert state["owner"] == "gcs-alpha"


def test_full_lifecycle():
    """End-to-end: unowned → claim → transfer → release."""
    engine = OwnershipEngine()

    # Unowned — both can send
    assert engine.check_command("A") is True
    assert engine.check_command("B") is True

    # A claims
    engine.claim("A")
    assert engine.check_command("A") is True
    assert engine.check_command("B") is False

    # B requests transfer
    engine.request_transfer("B")
    assert engine.status == Status.PENDING

    # A approves
    engine.approve_transfer("A")
    assert engine.owner_id == "B"
    assert engine.check_command("B") is True
    assert engine.check_command("A") is False

    # B releases
    engine.release("B")
    assert engine.status == Status.UNOWNED
    assert engine.check_command("A") is True
