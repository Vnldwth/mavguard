"""Tests for OIDC security plugin."""

import pytest
import json
import time

try:
    import jwt as pyjwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization

    HAS_DEPS = True
except ImportError:
    HAS_DEPS = False

pytestmark = pytest.mark.skipif(not HAS_DEPS, reason="PyJWT + cryptography required")


def _generate_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def _make_token(private_pem, claims):
    return pyjwt.encode(claims, private_pem, algorithm="RS256")


@pytest.fixture
def keypair():
    return _generate_rsa_keypair()


@pytest.fixture
def oidc_plugin(keypair, tmp_path):
    _, public_pem = keypair
    key_file = tmp_path / "public.pem"
    key_file.write_bytes(public_pem)

    from mavguard.security.oidc import OidcSecurity

    return OidcSecurity(
        issuer="https://auth.example.com",
        audience="mavguard",
        pilot_groups=["pilots"],
        payload_op_groups=["gimbal-ops"],
        public_key_file=str(key_file),
    )


def _valid_claims(**overrides):
    claims = {
        "sub": "user1",
        "iss": "https://auth.example.com",
        "aud": "mavguard",
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
        "preferred_username": "alice",
        "groups": [],
    }
    claims.update(overrides)
    return claims


@pytest.mark.asyncio
async def test_valid_pilot_token(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(groups=["pilots"])
    token = _make_token(private_pem, claims)

    result = await oidc_plugin.authenticate("client-1", {"token": token})
    assert result is True
    assert oidc_plugin.get_role_for_client("client-1").value == "pilot"


@pytest.mark.asyncio
async def test_valid_payload_op_token(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(groups=["gimbal-ops"])
    token = _make_token(private_pem, claims)

    result = await oidc_plugin.authenticate("client-2", {"token": token})
    assert result is True
    assert oidc_plugin.get_role_for_client("client-2").value == "payload-op"


@pytest.mark.asyncio
async def test_no_groups_becomes_observer(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(groups=[])
    token = _make_token(private_pem, claims)

    result = await oidc_plugin.authenticate("client-3", {"token": token})
    assert result is True
    assert oidc_plugin.get_role_for_client("client-3").value == "observer"


@pytest.mark.asyncio
async def test_expired_token_rejected(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(exp=int(time.time()) - 100)
    token = _make_token(private_pem, claims)

    result = await oidc_plugin.authenticate("client-4", {"token": token})
    assert result is False


@pytest.mark.asyncio
async def test_wrong_issuer_rejected(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(iss="https://evil.example.com")
    token = _make_token(private_pem, claims)

    result = await oidc_plugin.authenticate("client-5", {"token": token})
    assert result is False


@pytest.mark.asyncio
async def test_wrong_audience_rejected(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(aud="wrong-app")
    token = _make_token(private_pem, claims)

    result = await oidc_plugin.authenticate("client-6", {"token": token})
    assert result is False


@pytest.mark.asyncio
async def test_no_token_rejected(oidc_plugin):
    result = await oidc_plugin.authenticate("client-7", {})
    assert result is False


@pytest.mark.asyncio
async def test_wrong_key_rejected(oidc_plugin):
    other_private, _ = _generate_rsa_keypair()
    claims = _valid_claims(groups=["pilots"])
    token = _make_token(other_private, claims)

    result = await oidc_plugin.authenticate("client-8", {"token": token})
    assert result is False


@pytest.mark.asyncio
async def test_authorize_claim_requires_pilot(oidc_plugin, keypair):
    private_pem, _ = keypair

    pilot_token = _make_token(private_pem, _valid_claims(groups=["pilots"]))
    await oidc_plugin.authenticate("pilot-1", {"token": pilot_token})
    assert oidc_plugin.authorize_claim("pilot-1") is True

    obs_token = _make_token(private_pem, _valid_claims(groups=[]))
    await oidc_plugin.authenticate("obs-1", {"token": obs_token})
    assert oidc_plugin.authorize_claim("obs-1") is False


@pytest.mark.asyncio
async def test_display_name_from_claims(oidc_plugin, keypair):
    private_pem, _ = keypair
    claims = _valid_claims(preferred_username="alice_pilot")
    token = _make_token(private_pem, claims)

    await oidc_plugin.authenticate("client-9", {"token": token})
    assert oidc_plugin.get_display_name("client-9") == "alice_pilot"


def test_unauthenticated_client_returns_observer(oidc_plugin):
    assert oidc_plugin.get_role_for_client("unknown") .value == "observer"


def test_unauthenticated_client_no_display_name(oidc_plugin):
    assert oidc_plugin.get_display_name("unknown") is None
