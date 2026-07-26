"""OIDC security plugin — validates Authentik JWTs and maps groups to roles.

Supports two modes:
  - Online: fetches JWKS from the Authentik well-known endpoint
  - Offline: uses a pre-shared public key (for air-gapped deployments)

Group→role mapping is configured in TOML:
  [security.oidc]
  issuer = "https://auth.example.com/application/o/mavguard/"
  audience = "mavguard"
  pilot_groups = ["mavguard-pilots"]
  payload_op_groups = ["mavguard-payload-ops"]
  jwks_cache_ttl = 3600
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from mavguard.filtering import Role
from mavguard.security.base import SecurityPlugin

log = logging.getLogger(__name__)

try:
    import jwt as pyjwt
    from jwt import PyJWKClient

    HAS_PYJWT = True
except ImportError:
    HAS_PYJWT = False


class OidcSecurity(SecurityPlugin):
    def __init__(
        self,
        issuer: str,
        audience: str,
        pilot_groups: list[str] | None = None,
        payload_op_groups: list[str] | None = None,
        public_key_file: str | None = None,
        jwks_cache_ttl: int = 3600,
    ):
        if not HAS_PYJWT:
            raise RuntimeError("PyJWT is required for OIDC security: pip install 'mavguard[oidc]'")

        self._issuer = issuer.rstrip("/")
        self._audience = audience
        self._pilot_groups = set(pilot_groups or [])
        self._payload_op_groups = set(payload_op_groups or [])
        self._jwks_cache_ttl = jwks_cache_ttl

        self._public_key: Any = None
        if public_key_file:
            self._public_key = Path(public_key_file).read_text()
            log.info("OIDC: using static public key from %s", public_key_file)

        self._jwks_client: PyJWKClient | None = None
        if not self._public_key:
            jwks_uri = f"{self._issuer}/protocol/openid-connect/certs"
            self._jwks_client = PyJWKClient(jwks_uri, cache_ttl=jwks_cache_ttl)
            log.info("OIDC: JWKS from %s (ttl=%ds)", jwks_uri, jwks_cache_ttl)

        self._authenticated_clients: dict[str, dict] = {}

    async def authenticate(self, client_id: str, credentials: dict) -> bool:
        token = credentials.get("token") or credentials.get("id_token")
        if not token:
            return False

        claims = self._validate_token(token)
        if claims is None:
            return False

        self._authenticated_clients[client_id] = claims
        log.info(
            "OIDC auth OK: client=%s sub=%s groups=%s",
            client_id,
            claims.get("sub"),
            claims.get("groups", []),
        )
        return True

    def authorize_claim(self, client_id: str) -> bool:
        claims = self._authenticated_clients.get(client_id)
        if not claims:
            return False
        role = self.resolve_role(claims)
        return role == Role.PILOT

    def resolve_role(self, claims: dict) -> Role:
        groups = set(claims.get("groups", []))
        if groups & self._pilot_groups:
            return Role.PILOT
        if groups & self._payload_op_groups:
            return Role.PAYLOAD_OP
        return Role.OBSERVER

    def get_role_for_client(self, client_id: str) -> Role:
        claims = self._authenticated_clients.get(client_id)
        if not claims:
            return Role.OBSERVER
        return self.resolve_role(claims)

    def get_display_name(self, client_id: str) -> str | None:
        claims = self._authenticated_clients.get(client_id)
        if not claims:
            return None
        return claims.get("preferred_username") or claims.get("name") or claims.get("sub")

    def _validate_token(self, token: str) -> dict | None:
        try:
            if self._public_key:
                claims = pyjwt.decode(
                    token,
                    self._public_key,
                    algorithms=["RS256", "ES256"],
                    audience=self._audience,
                    issuer=self._issuer,
                )
            elif self._jwks_client:
                signing_key = self._jwks_client.get_signing_key_from_jwt(token)
                claims = pyjwt.decode(
                    token,
                    signing_key.key,
                    algorithms=["RS256", "ES256"],
                    audience=self._audience,
                    issuer=self._issuer,
                )
            else:
                return None

            return claims

        except pyjwt.ExpiredSignatureError:
            log.warning("OIDC: token expired")
        except pyjwt.InvalidAudienceError:
            log.warning("OIDC: invalid audience")
        except pyjwt.InvalidIssuerError:
            log.warning("OIDC: invalid issuer")
        except Exception:
            log.exception("OIDC: token validation failed")
        return None
