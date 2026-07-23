from __future__ import annotations

import json
import logging
from pathlib import Path

from mavguard.security.base import SecurityPlugin

log = logging.getLogger(__name__)


class TokenSecurity(SecurityPlugin):
    def __init__(self, tokens_file: str):
        self._tokens: dict[str, dict] = {}
        self._load_tokens(tokens_file)

    def _load_tokens(self, path: str) -> None:
        try:
            data = json.loads(Path(path).read_text())
            for entry in data.get("tokens", []):
                self._tokens[entry["token"]] = {
                    "client_id": entry.get("client_id"),
                    "priority": entry.get("priority", 0),
                    "can_claim": entry.get("can_claim", True),
                }
            log.info("Loaded %d tokens from %s", len(self._tokens), path)
        except FileNotFoundError:
            log.warning("Tokens file not found: %s — no clients will authenticate", path)
        except Exception:
            log.exception("Failed to load tokens from %s", path)

    async def authenticate(self, client_id: str, credentials: dict) -> bool:
        token = credentials.get("token")
        if not token:
            return False
        return token in self._tokens

    def authorize_claim(self, client_id: str) -> bool:
        for info in self._tokens.values():
            if info.get("client_id") == client_id:
                return info.get("can_claim", True)
        return True

    def get_priority(self, token: str) -> int:
        info = self._tokens.get(token)
        return info.get("priority", 0) if info else 0
