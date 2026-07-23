from __future__ import annotations

from mavguard.security.base import SecurityPlugin


class MinimalSecurity(SecurityPlugin):
    async def authenticate(self, client_id: str, credentials: dict) -> bool:
        return True

    def authorize_claim(self, client_id: str) -> bool:
        return True
