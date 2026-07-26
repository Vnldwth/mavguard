from __future__ import annotations

import time
from dataclasses import dataclass, field

from mavguard.filtering import Role


@dataclass
class Client:
    client_id: str
    transport_type: str
    authenticated: bool = False
    priority: int = 0
    last_seen: float = field(default_factory=time.monotonic)
    connected_at: float = field(default_factory=time.monotonic)
    has_control_channel: bool = False
    display_name: str | None = None
    dropped_messages: int = 0
    role: Role = Role.OBSERVER

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def age(self) -> float:
        return time.monotonic() - self.last_seen
