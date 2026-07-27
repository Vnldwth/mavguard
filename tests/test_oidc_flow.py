"""OIDC discovery, config, and browser-flow plumbing.

test_oidc.py covers token validation against a static key. This file covers
the parts that were actually broken in deployment — every one of which has the
same symptom, an operator who signs in successfully and is silently an
observer with no authority over the aircraft.
"""

from __future__ import annotations

import base64
import json
import time
from unittest.mock import patch

import pytest

pytest.importorskip("jwt")
pytest.importorskip("cryptography")

import jwt as pyjwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mavguard.config import MavguardConfig, OidcSecurityConfig, load_config
from mavguard.filtering import Role
from mavguard.security.oidc import OidcSecurity, discover, discover_jwks_uri

ISSUER = "https://auth.example.test/application/o/mavguard"
CLIENT_ID = "test-client-id"


def _fake_urlopen(payload: bytes):
    class FakeResp:
        def read(self): return payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
    return FakeResp()


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo)
    path = tmp_path_factory.mktemp("k") / "pub.pem"
    path.write_bytes(pub)
    return {"priv": priv, "file": str(path)}


def token(keys, *, groups=None, aud=CLIENT_ID, iss=ISSUER, exp_delta=3600, **extra):
    claims = {"sub": "u1", "iss": iss, "aud": aud,
              "exp": int(time.time()) + exp_delta,
              "preferred_username": "evan", **extra}
    if groups is not None:
        claims["groups"] = groups
    return pyjwt.encode(claims, keys["priv"], algorithm="RS256")


@pytest.fixture
def sec(keys):
    return OidcSecurity(issuer=ISSUER, audience=CLIENT_ID,
                        pilot_groups=["mavguard-pilots"],
                        payload_op_groups=["mavguard-payload-ops"],
                        public_key_file=keys["file"])


class TestDiscovery:
    def test_reads_jwks_uri_from_provider(self):
        doc = json.dumps({"jwks_uri": f"{ISSUER}/jwks/"}).encode()
        with patch("urllib.request.urlopen", return_value=_fake_urlopen(doc)):
            assert discover_jwks_uri(ISSUER) == f"{ISSUER}/jwks/"

    def test_does_not_assume_keycloak_layout(self):
        """The shipped bug: `{issuer}/protocol/openid-connect/certs` was
        hardcoded. Authentik serves `{issuer}jwks/`, so no token ever
        validated and every operator fell back to observer."""
        doc = json.dumps({"jwks_uri": f"{ISSUER}/jwks/"}).encode()
        with patch("urllib.request.urlopen", return_value=_fake_urlopen(doc)):
            uri = discover_jwks_uri(ISSUER)
        assert "protocol/openid-connect/certs" not in uri

    def test_unreachable_provider_returns_none(self):
        with patch("urllib.request.urlopen", side_effect=OSError("no route")):
            assert discover_jwks_uri(ISSUER) is None

    def test_malformed_document_returns_none(self):
        with patch("urllib.request.urlopen",
                   return_value=_fake_urlopen(b"not json")):
            assert discover_jwks_uri(ISSUER) is None

    def test_document_without_jwks_uri_returns_none(self):
        doc = json.dumps({"issuer": ISSUER}).encode()
        with patch("urllib.request.urlopen", return_value=_fake_urlopen(doc)):
            assert discover_jwks_uri(ISSUER) is None

    def test_trailing_slash_issuer_builds_one_slash(self):
        seen = {}

        def capture(url, timeout=None):
            seen["url"] = url
            return _fake_urlopen(json.dumps({"jwks_uri": "x"}).encode())

        with patch("urllib.request.urlopen", side_effect=capture):
            discover_jwks_uri(ISSUER + "/")
        assert "//.well-known" not in seen["url"]
        assert seen["url"].endswith("/.well-known/openid-configuration")


class TestStartupResilience:
    def test_offline_start_does_not_raise(self):
        """An aircraft that powers up before its link is available must still
        start; it just can't authorise anyone yet."""
        with patch("mavguard.security.oidc.discover_jwks_uri", return_value=None):
            assert OidcSecurity(issuer=ISSUER, audience=CLIENT_ID) is not None

    def test_require_discovery_makes_it_fatal(self):
        with patch("mavguard.security.oidc.discover_jwks_uri", return_value=None):
            with pytest.raises(RuntimeError):
                OidcSecurity(issuer=ISSUER, audience=CLIENT_ID,
                             require_discovery=True)

    def test_static_key_skips_discovery(self, keys):
        with patch("mavguard.security.oidc.discover_jwks_uri") as disc:
            OidcSecurity(issuer=ISSUER, audience=CLIENT_ID,
                         public_key_file=keys["file"])
        disc.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_discovery_denies_rather_than_admits(self):
        """Failing closed matters more than failing loudly here."""
        with patch("mavguard.security.oidc.discover_jwks_uri", return_value=None):
            sec = OidcSecurity(issuer=ISSUER, audience=CLIENT_ID,
                               pilot_groups=["mavguard-pilots"])
            assert await sec.authenticate("c1", {"token": "anything"}) is False
            assert sec.get_role_for_client("c1") == Role.OBSERVER


class TestTokenHardening:
    @pytest.mark.asyncio
    async def test_unsigned_alg_none_rejected(self, sec):
        """A token claiming alg=none must never be honoured."""
        def seg(d):
            return base64.urlsafe_b64encode(
                json.dumps(d).encode()).rstrip(b"=").decode()
        forged = ".".join([
            seg({"alg": "none", "typ": "JWT"}),
            seg({"sub": "x", "iss": ISSUER, "aud": CLIENT_ID,
                 "exp": int(time.time()) + 3600,
                 "groups": ["mavguard-pilots"]}),
            "",
        ])
        assert await sec.authenticate("c1", {"token": forged}) is False

    @pytest.mark.asyncio
    async def test_token_without_exp_rejected(self, sec, keys):
        no_exp = pyjwt.encode(
            {"sub": "x", "iss": ISSUER, "aud": CLIENT_ID,
             "groups": ["mavguard-pilots"]},
            keys["priv"], algorithm="RS256")
        assert await sec.authenticate("c1", {"token": no_exp}) is False

    @pytest.mark.asyncio
    async def test_garbage_rejected(self, sec):
        assert await sec.authenticate("c1", {"token": "not.a.jwt"}) is False

    @pytest.mark.asyncio
    async def test_id_token_field_accepted(self, sec, keys):
        assert await sec.authenticate(
            "c1", {"id_token": token(keys, groups=["mavguard-pilots"])}) is True

    @pytest.mark.asyncio
    async def test_session_expiring_mid_flight_loses_authority(self, sec, keys):
        """Valid at connect, expired now — must not still authorise a claim."""
        await sec.authenticate("c1", {"token": token(
            keys, groups=["mavguard-pilots"])})
        assert sec.authorize_claim("c1") is True
        sec._authenticated_clients["c1"]["exp"] = int(time.time()) - 1
        assert sec.authorize_claim("c1") is False
        assert sec.get_role_for_client("c1") == Role.OBSERVER

    @pytest.mark.asyncio
    async def test_forget_drops_authority(self, sec, keys):
        await sec.authenticate("c1", {"token": token(
            keys, groups=["mavguard-pilots"])})
        sec.forget("c1")
        assert sec.get_role_for_client("c1") == Role.OBSERVER


class TestGroupsClaimShapes:
    @pytest.mark.asyncio
    async def test_missing_groups_claim_is_observer(self, sec, keys):
        """What happens when the provider has no groups mapping at all — the
        exact state Authentik was in before this work."""
        await sec.authenticate("c1", {"token": token(keys)})
        assert sec.get_role_for_client("c1") == Role.OBSERVER

    @pytest.mark.asyncio
    async def test_bare_string_group_tolerated(self, sec, keys):
        await sec.authenticate("c1", {"token": token(
            keys, groups="mavguard-pilots")})
        assert sec.get_role_for_client("c1") == Role.PILOT

    @pytest.mark.asyncio
    async def test_pilot_beats_payload_when_in_both(self, sec, keys):
        await sec.authenticate("c1", {"token": token(
            keys, groups=["mavguard-payload-ops", "mavguard-pilots"])})
        assert sec.get_role_for_client("c1") == Role.PILOT

    @pytest.mark.asyncio
    async def test_custom_claim_name(self, keys):
        sec = OidcSecurity(issuer=ISSUER, audience=CLIENT_ID,
                           pilot_groups=["mavguard-pilots"],
                           public_key_file=keys["file"],
                           groups_claim="roles")
        await sec.authenticate("c1", {"token": token(
            keys, roles=["mavguard-pilots"])})
        assert sec.get_role_for_client("c1") == Role.PILOT

    @pytest.mark.asyncio
    async def test_unrelated_groups_are_observer(self, sec, keys):
        await sec.authenticate("c1", {"token": token(
            keys, groups=["some-other-team"])})
        assert sec.get_role_for_client("c1") == Role.OBSERVER


class TestConfig:
    def test_audience_defaults_to_client_id(self):
        assert OidcSecurityConfig(client_id="abc").audience == "abc"

    def test_explicit_audience_wins(self):
        assert OidcSecurityConfig(client_id="abc",
                                  audience="custom").audience == "custom"

    def test_default_scopes_request_groups(self):
        """No groups scope means no groups claim means everyone's an
        observer — so the default must include it."""
        assert "groups" in OidcSecurityConfig().scopes

    def test_loads_from_toml(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text(
            "[security]\ntier = 'oidc'\n\n"
            "[security.oidc]\n"
            f"issuer = '{ISSUER}'\n"
            "client_id = 'abc123'\n"
            "pilot_groups = ['mavguard-pilots']\n")
        cfg = load_config(path)
        assert cfg.security.tier == "oidc"
        assert cfg.security.oidc.client_id == "abc123"
        assert cfg.security.oidc.audience == "abc123"


class TestBrokerAuthInfo:
    def test_minimal_tier_needs_no_login(self):
        from mavguard.broker import Broker

        assert Broker(MavguardConfig()).auth_info()["required"] is False

    def test_oidc_tier_advertises_where_to_log_in(self):
        from mavguard.broker import Broker

        cfg = MavguardConfig()
        cfg.security.tier = "oidc"
        cfg.security.oidc = OidcSecurityConfig(
            issuer=ISSUER, client_id=CLIENT_ID, pilot_groups=["mavguard-pilots"])
        with patch("mavguard.security.oidc.discover_jwks_uri",
                   return_value=f"{ISSUER}/jwks/"):
            info = Broker(cfg).auth_info()
        assert info["required"] is True
        assert info["issuer"] == ISSUER
        assert info["client_id"] == CLIENT_ID

    def test_auth_info_carries_no_secret(self):
        """This payload is served unauthenticated. PKCE public clients have no
        secret; this pins that we never grow one into it."""
        from mavguard.broker import Broker

        cfg = MavguardConfig()
        cfg.security.tier = "oidc"
        cfg.security.oidc = OidcSecurityConfig(issuer=ISSUER, client_id=CLIENT_ID)
        with patch("mavguard.security.oidc.discover_jwks_uri",
                   return_value=f"{ISSUER}/jwks/"):
            blob = json.dumps(Broker(cfg).auth_info()).lower()
        assert "secret" not in blob and "private" not in blob


class TestHubAuthInfo:
    def test_default_is_offline_friendly(self):
        from mavguard.hub.server import AuthInfo

        assert AuthInfo().to_dict() == {"required": False}

    def test_advertises_when_required(self):
        from mavguard.hub.server import AuthInfo

        info = AuthInfo(required=True, issuer=ISSUER,
                        client_id=CLIENT_ID).to_dict()
        assert info["required"] is True
        assert info["client_id"] == CLIENT_ID
        assert "groups" in info["scopes"]

    def test_carries_no_secret(self):
        from mavguard.hub.server import AuthInfo

        blob = json.dumps(AuthInfo(required=True, issuer=ISSUER,
                                   client_id=CLIENT_ID).to_dict()).lower()
        assert "secret" not in blob

    def test_loads_from_toml(self, tmp_path):
        from mavguard.hub.cli import load_hub_config

        path = tmp_path / "hub.toml"
        path.write_text(
            "[hub]\nport = 5801\n\n[auth]\nrequired = true\n"
            f"issuer = '{ISSUER}'\nclient_id = '{CLIENT_ID}'\n")
        cfg = load_hub_config(path)
        assert cfg.port == 5801
        assert cfg.auth.required is True
        assert cfg.auth.client_id == CLIENT_ID

    def test_absent_auth_block_defaults_to_no_login(self, tmp_path):
        from mavguard.hub.cli import load_hub_config

        path = tmp_path / "hub.toml"
        path.write_text("[hub]\nport = 5801\n")
        assert load_hub_config(path).auth.required is False


class TestIssuerExactness:
    """The `iss` claim must match byte for byte. Normalising it locally —
    rstrip("/"), say — rejects every genuine Authentik token, because
    Authentik's issuer ends in a slash and its tokens say so."""

    def test_configured_issuer_is_not_normalised(self, keys):
        sec = OidcSecurity(issuer=ISSUER + "/", audience=CLIENT_ID,
                           public_key_file=keys["file"])
        assert sec._issuer == ISSUER + "/"

    @pytest.mark.asyncio
    async def test_trailing_slash_issuer_validates(self, keys):
        """Configured with a trailing slash, token carries a trailing slash."""
        sec = OidcSecurity(issuer=ISSUER + "/", audience=CLIENT_ID,
                           pilot_groups=["mavguard-pilots"],
                           public_key_file=keys["file"])
        tok = token(keys, groups=["mavguard-pilots"], iss=ISSUER + "/")
        assert await sec.authenticate("c1", {"token": tok}) is True
        assert sec.get_role_for_client("c1") == Role.PILOT

    @pytest.mark.asyncio
    async def test_slash_mismatch_still_rejected(self, keys):
        """Being exact cuts both ways — a differing issuer is still wrong."""
        sec = OidcSecurity(issuer=ISSUER + "/", audience=CLIENT_ID,
                           pilot_groups=["mavguard-pilots"],
                           public_key_file=keys["file"])
        assert await sec.authenticate(
            "c1", {"token": token(keys, groups=["mavguard-pilots"], iss=ISSUER)}
        ) is False

    def test_discovery_corrects_a_misconfigured_issuer(self):
        """Discovery is authoritative: a config missing the slash gets fixed
        rather than silently failing every token."""
        doc = json.dumps({"issuer": ISSUER + "/",
                          "jwks_uri": f"{ISSUER}/jwks/"}).encode()
        with patch("urllib.request.urlopen", return_value=_fake_urlopen(doc)):
            sec = OidcSecurity(issuer=ISSUER, audience=CLIENT_ID)
        assert sec._issuer == ISSUER + "/"

    def test_discovery_url_never_doubles_the_slash(self):
        seen = {}

        def capture(url, timeout=None):
            seen["url"] = url
            return _fake_urlopen(json.dumps(
                {"issuer": ISSUER, "jwks_uri": "x"}).encode())

        with patch("urllib.request.urlopen", side_effect=capture):
            discover(ISSUER + "/")
        assert "//.well-known" not in seen["url"]
