"""OIDC security plugin — validates JWTs and maps groups to roles.

This is the tier that makes the role gate mean something: the aircraft's
broker verifies the token signature itself, so nothing between the operator
and the vehicle — including a mavguard hub — can claim a role it wasn't
granted.

Two modes:
  - Online: resolves the JWKS URI from the provider's discovery document and
    fetches signing keys from it.
  - Offline: uses a pre-shared public key, for air-gapped aircraft that can't
    reach the identity provider in the field.

Group→role mapping is configured in TOML:
  [security.oidc]
  issuer = "https://auth.example.com/application/o/mavguard/"
  audience = "<client_id>"          # providers put the client_id in `aud`
  pilot_groups = ["mavguard-pilots"]
  payload_op_groups = ["mavguard-payload-ops"]
  jwks_cache_ttl = 3600
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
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

DISCOVERY_SUFFIX = ".well-known/openid-configuration"
DISCOVERY_TIMEOUT = 10


def _make_jwks_client(uri: str, cache_ttl: int):
    """PyJWT renamed the key-cache lifetime argument between releases
    (`cache_ttl` → `lifespan`), so bind whichever this version accepts."""
    import inspect

    params = inspect.signature(PyJWKClient.__init__).parameters
    for name in ("lifespan", "cache_ttl"):
        if name in params:
            return PyJWKClient(uri, **{name: cache_ttl})
    return PyJWKClient(uri)


def discover(issuer: str, timeout: int = DISCOVERY_TIMEOUT) -> dict | None:
    """Fetch the provider's OIDC discovery document.

    Two things must come from here rather than be guessed:

    `jwks_uri` — providers disagree on the path. Keycloak serves
    `{issuer}/protocol/openid-connect/certs`, others serve `{issuer}jwks/`.

    `issuer` — the exact string the provider stamps into the `iss` claim,
    trailing slash and all. Normalising it locally (say, rstrip("/")) makes
    validation reject every genuine token, because `iss` still carries the
    slash. The provider is the authority on its own name.

    Both failures look identical in production: a successful login with no
    authority.
    """
    url = issuer.rstrip("/") + "/" + DISCOVERY_SUFFIX
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as e:
        log.warning("OIDC: discovery failed at %s (%s)", url, e)
        return None

    if not doc.get("jwks_uri"):
        log.warning("OIDC: discovery document at %s has no jwks_uri", url)
        return None
    return doc


def discover_jwks_uri(issuer: str, timeout: int = DISCOVERY_TIMEOUT) -> str | None:
    doc = discover(issuer, timeout)
    return doc.get("jwks_uri") if doc else None


class OidcSecurity(SecurityPlugin):
    def __init__(
        self,
        issuer: str,
        audience: str,
        pilot_groups: list[str] | None = None,
        payload_op_groups: list[str] | None = None,
        public_key_file: str | None = None,
        jwks_cache_ttl: int = 3600,
        groups_claim: str = "groups",
        require_discovery: bool = False,
    ):
        if not HAS_PYJWT:
            raise RuntimeError(
                "PyJWT is required for OIDC security: pip install 'mavguard[oidc]'")

        # Kept verbatim — the `iss` claim must match byte for byte, and
        # providers do include the trailing slash. Discovery overrides this
        # with the provider's own answer when it is reachable.
        self._issuer = issuer
        self._audience = audience
        self._pilot_groups = set(pilot_groups or [])
        self._payload_op_groups = set(payload_op_groups or [])
        self._jwks_cache_ttl = jwks_cache_ttl
        self._groups_claim = groups_claim

        self._public_key: Any = None
        self._jwks_client: PyJWKClient | None = None
        self._jwks_uri: str | None = None

        if public_key_file:
            self._public_key = Path(public_key_file).read_text()
            log.info("OIDC: using static public key from %s", public_key_file)
        else:
            doc = discover(self._issuer)
            if doc:
                self._apply_discovery(doc, jwks_cache_ttl)
                self._jwks_uri = doc["jwks_uri"]
            elif require_discovery:
                raise RuntimeError(
                    f"OIDC discovery failed for issuer {self._issuer!r} and "
                    "require_discovery is set")
            else:
                # Deferred rather than fatal: an aircraft that boots before its
                # network is up should keep retrying, not refuse to start. Until
                # it succeeds, no token validates and everyone is an observer —
                # which is the safe direction to fail.
                log.error("OIDC: discovery failed; will retry on first auth. "
                          "Until it succeeds, all clients are observers.")

        if not self._pilot_groups and not self._payload_op_groups:
            log.warning("OIDC: no pilot_groups or payload_op_groups configured "
                        "— every authenticated client will be an observer")

        self._authenticated_clients: dict[str, dict] = {}

    # ── authentication ───────────────────────────────────────────

    async def authenticate(self, client_id: str, credentials: dict) -> bool:
        token = credentials.get("token") or credentials.get("id_token")
        if not token:
            return False

        claims = self._validate_token(token)
        if claims is None:
            return False

        self._authenticated_clients[client_id] = claims
        log.info("OIDC auth OK: client=%s sub=%s user=%s groups=%s → %s",
                 client_id, claims.get("sub"),
                 claims.get("preferred_username"),
                 claims.get(self._groups_claim, []),
                 self.resolve_role(claims).value)
        return True

    def forget(self, client_id: str) -> None:
        self._authenticated_clients.pop(client_id, None)

    # ── authorization ────────────────────────────────────────────

    def authorize_claim(self, client_id: str) -> bool:
        claims = self._authenticated_clients.get(client_id)
        if not claims:
            return False
        if self._is_expired(claims):
            log.info("OIDC: token for %s expired — dropping to observer",
                     client_id)
            self.forget(client_id)
            return False
        return self.resolve_role(claims) == Role.PILOT

    def resolve_role(self, claims: dict) -> Role:
        groups = claims.get(self._groups_claim) or []
        if isinstance(groups, str):
            groups = [groups]
        groups = set(groups)
        if groups & self._pilot_groups:
            return Role.PILOT
        if groups & self._payload_op_groups:
            return Role.PAYLOAD_OP
        return Role.OBSERVER

    def get_role_for_client(self, client_id: str) -> Role:
        claims = self._authenticated_clients.get(client_id)
        if not claims or self._is_expired(claims):
            return Role.OBSERVER
        return self.resolve_role(claims)

    def get_display_name(self, client_id: str) -> str | None:
        claims = self._authenticated_clients.get(client_id)
        if not claims:
            return None
        return (claims.get("preferred_username") or claims.get("name")
                or claims.get("email") or claims.get("sub"))

    @staticmethod
    def _is_expired(claims: dict) -> bool:
        exp = claims.get("exp")
        return bool(exp) and time.time() >= exp

    # ── token validation ─────────────────────────────────────────

    def _apply_discovery(self, doc: dict, cache_ttl: int) -> None:
        self._jwks_client = _make_jwks_client(doc["jwks_uri"], cache_ttl)
        discovered_issuer = doc.get("issuer")
        if discovered_issuer and discovered_issuer != self._issuer:
            log.info("OIDC: issuer corrected by discovery: %r -> %r",
                     self._issuer, discovered_issuer)
            self._issuer = discovered_issuer
        log.info("OIDC: JWKS from %s (ttl=%ds)", doc["jwks_uri"], cache_ttl)

    def _signing_key_for(self, token: str):
        if self._jwks_client is None:
            # Discovery failed at startup — try again now that we may have a
            # network. Costs one HTTP round trip per auth until it works.
            doc = discover(self._issuer)
            if not doc:
                return None
            self._apply_discovery(doc, self._jwks_cache_ttl)
            self._jwks_uri = doc["jwks_uri"]
        return self._jwks_client.get_signing_key_from_jwt(token).key

    def _validate_token(self, token: str) -> dict | None:
        try:
            if self._public_key:
                key = self._public_key
            else:
                key = self._signing_key_for(token)
                if key is None:
                    return None

            return pyjwt.decode(
                token,
                key,
                algorithms=["RS256", "ES256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "iss", "aud"]},
            )

        except pyjwt.ExpiredSignatureError:
            log.warning("OIDC: token expired")
        except pyjwt.InvalidAudienceError:
            log.warning("OIDC: wrong audience (expecting %r) — check that "
                        "security.oidc.audience matches the client_id",
                        self._audience)
        except pyjwt.InvalidIssuerError:
            log.warning("OIDC: wrong issuer (expecting %r)", self._issuer)
        except pyjwt.InvalidSignatureError:
            log.warning("OIDC: bad signature")
        except Exception:
            log.exception("OIDC: token validation failed")
        return None
