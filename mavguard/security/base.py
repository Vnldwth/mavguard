from __future__ import annotations

from abc import ABC, abstractmethod


class SecurityPlugin(ABC):
    @abstractmethod
    async def authenticate(self, client_id: str, credentials: dict) -> bool:
        """Validate client credentials during identify."""

    @abstractmethod
    def authorize_claim(self, client_id: str) -> bool:
        """Check if client is allowed to claim ownership."""
