"""Ownership state machine — pure logic, no I/O.

The broker calls process_event() and executes the returned actions.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field


class Status(enum.Enum):
    UNOWNED = "unowned"
    OWNED = "owned"
    PENDING = "pending"


class ActionType(enum.Enum):
    NOTIFY_CLIENT = "notify_client"
    NOTIFY_ALL = "notify_all"
    START_DISCONNECT_TIMER = "start_disconnect_timer"
    CANCEL_DISCONNECT_TIMER = "cancel_disconnect_timer"
    START_REQUEST_TIMER = "start_request_timer"
    CANCEL_REQUEST_TIMER = "cancel_request_timer"


@dataclass
class Action:
    type: ActionType
    client_id: str | None = None
    data: dict = field(default_factory=dict)


@dataclass
class Result:
    allowed: bool
    actions: list[Action] = field(default_factory=list)


class OwnershipEngine:
    def __init__(self, disconnect_timeout: float = 5.0, request_timeout: float = 30.0):
        self.status = Status.UNOWNED
        self.owner_id: str | None = None
        self.owner_priority: int = 0
        self.requester_id: str | None = None
        self._disconnect_timeout = disconnect_timeout
        self._request_timeout = request_timeout
        self._disconnecting_owner: str | None = None

    def check_command(self, client_id: str) -> bool:
        """Check if a client is allowed to send a command to the FC."""
        if self.status == Status.UNOWNED:
            return True
        return client_id == self.owner_id

    def claim(self, client_id: str, priority: int = 0) -> Result:
        if self.status == Status.UNOWNED:
            self.status = Status.OWNED
            self.owner_id = client_id
            self.owner_priority = priority
            self._disconnecting_owner = None
            return Result(
                allowed=True,
                actions=[
                    Action(ActionType.CANCEL_DISCONNECT_TIMER),
                    Action(
                        ActionType.NOTIFY_ALL,
                        data={"event": "claimed", "owner": client_id},
                    ),
                ],
            )

        if self.owner_id == client_id:
            return Result(allowed=True)

        return Result(
            allowed=False,
            actions=[
                Action(
                    ActionType.NOTIFY_CLIENT,
                    client_id=client_id,
                    data={
                        "event": "denied",
                        "reason": "already owned",
                        "owner": self.owner_id,
                    },
                )
            ],
        )

    def release(self, client_id: str) -> Result:
        if self.owner_id != client_id:
            return Result(
                allowed=False,
                actions=[
                    Action(
                        ActionType.NOTIFY_CLIENT,
                        client_id=client_id,
                        data={"event": "denied", "reason": "not owner"},
                    )
                ],
            )

        prev = self.owner_id
        self.status = Status.UNOWNED
        self.owner_id = None
        self.owner_priority = 0
        self.requester_id = None
        return Result(
            allowed=True,
            actions=[
                Action(ActionType.CANCEL_REQUEST_TIMER),
                Action(
                    ActionType.NOTIFY_ALL,
                    data={"event": "released", "prev_owner": prev},
                ),
            ],
        )

    def request_transfer(self, requester_id: str) -> Result:
        if self.status == Status.UNOWNED:
            return Result(
                allowed=False,
                actions=[
                    Action(
                        ActionType.NOTIFY_CLIENT,
                        client_id=requester_id,
                        data={"event": "denied", "reason": "unowned — just claim it"},
                    )
                ],
            )

        if requester_id == self.owner_id:
            return Result(allowed=False)

        if self.status == Status.PENDING:
            return Result(
                allowed=False,
                actions=[
                    Action(
                        ActionType.NOTIFY_CLIENT,
                        client_id=requester_id,
                        data={"event": "denied", "reason": "transfer already pending"},
                    )
                ],
            )

        self.status = Status.PENDING
        self.requester_id = requester_id
        return Result(
            allowed=True,
            actions=[
                Action(
                    ActionType.NOTIFY_CLIENT,
                    client_id=self.owner_id,
                    data={"event": "transfer_request", "requester": requester_id},
                ),
                Action(
                    ActionType.START_REQUEST_TIMER,
                    data={"timeout": self._request_timeout},
                ),
            ],
        )

    def approve_transfer(self, approver_id: str) -> Result:
        if approver_id != self.owner_id or self.status != Status.PENDING:
            return Result(allowed=False)

        new_owner = self.requester_id
        prev_owner = self.owner_id
        self.owner_id = new_owner
        self.owner_priority = 0
        self.status = Status.OWNED
        self.requester_id = None
        return Result(
            allowed=True,
            actions=[
                Action(ActionType.CANCEL_REQUEST_TIMER),
                Action(
                    ActionType.NOTIFY_ALL,
                    data={
                        "event": "transferred",
                        "prev_owner": prev_owner,
                        "owner": new_owner,
                    },
                ),
            ],
        )

    def deny_transfer(self, denier_id: str) -> Result:
        if denier_id != self.owner_id or self.status != Status.PENDING:
            return Result(allowed=False)

        requester = self.requester_id
        self.status = Status.OWNED
        self.requester_id = None
        return Result(
            allowed=True,
            actions=[
                Action(ActionType.CANCEL_REQUEST_TIMER),
                Action(
                    ActionType.NOTIFY_CLIENT,
                    client_id=requester,
                    data={"event": "transfer_denied", "owner": self.owner_id},
                ),
            ],
        )

    def force_claim(self, client_id: str, priority: int) -> Result:
        if self.status != Status.UNOWNED and priority <= self.owner_priority:
            return Result(
                allowed=False,
                actions=[
                    Action(
                        ActionType.NOTIFY_CLIENT,
                        client_id=client_id,
                        data={"event": "denied", "reason": "insufficient priority"},
                    )
                ],
            )

        prev = self.owner_id
        self.status = Status.OWNED
        self.owner_id = client_id
        self.owner_priority = priority
        self.requester_id = None
        return Result(
            allowed=True,
            actions=[
                Action(ActionType.CANCEL_REQUEST_TIMER),
                Action(ActionType.CANCEL_DISCONNECT_TIMER),
                Action(
                    ActionType.NOTIFY_ALL,
                    data={
                        "event": "force_claimed",
                        "prev_owner": prev,
                        "owner": client_id,
                        "priority": priority,
                    },
                ),
            ],
        )

    def client_disconnected(self, client_id: str) -> Result:
        if client_id == self.requester_id:
            self.requester_id = None
            if self.status == Status.PENDING:
                self.status = Status.OWNED
                return Result(
                    allowed=True,
                    actions=[Action(ActionType.CANCEL_REQUEST_TIMER)],
                )

        if client_id != self.owner_id:
            return Result(allowed=True)

        self._disconnecting_owner = client_id
        return Result(
            allowed=True,
            actions=[
                Action(
                    ActionType.START_DISCONNECT_TIMER,
                    data={"timeout": self._disconnect_timeout, "client_id": client_id},
                ),
                Action(
                    ActionType.NOTIFY_ALL,
                    data={
                        "event": "owner_disconnecting",
                        "owner": client_id,
                        "timeout": self._disconnect_timeout,
                    },
                ),
            ],
        )

    def disconnect_timeout_fired(self, client_id: str) -> Result:
        if client_id != self.owner_id:
            return Result(allowed=True)

        prev = self.owner_id
        self.status = Status.UNOWNED
        self.owner_id = None
        self.owner_priority = 0
        self.requester_id = None
        self._disconnecting_owner = None
        return Result(
            allowed=True,
            actions=[
                Action(
                    ActionType.NOTIFY_ALL,
                    data={"event": "released", "prev_owner": prev, "reason": "timeout"},
                )
            ],
        )

    def client_reconnected(self, client_id: str) -> Result:
        if client_id == self._disconnecting_owner and client_id == self.owner_id:
            self._disconnecting_owner = None
            return Result(
                allowed=True,
                actions=[
                    Action(ActionType.CANCEL_DISCONNECT_TIMER),
                    Action(
                        ActionType.NOTIFY_ALL,
                        data={"event": "owner_reconnected", "owner": client_id},
                    ),
                ],
            )
        return Result(allowed=True)

    def get_state(self) -> dict:
        return {
            "status": self.status.value,
            "owner": self.owner_id,
            "owner_priority": self.owner_priority,
            "requester": self.requester_id,
        }
