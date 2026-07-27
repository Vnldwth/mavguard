"""Tests for config parsing — especially the new phase 2/3 sections."""

from pathlib import Path

from mavguard.config import load_config


def _write_config(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "mavguard.toml"
    p.write_text(content)
    return p


def test_defaults(tmp_path):
    cfg = load_config(_write_config(tmp_path, "[mavguard]\n"))
    assert cfg.system_id == 1
    assert cfg.notifications.statustext is True
    assert cfg.notifications.control_status_hz == 1.0
    assert cfg.protocol.payload_bypass_ownership is True
    assert cfg.protocol.default_role == "observer"
    assert cfg.roles.pilots == []
    assert cfg.roles.payload_ops == []
    # Was "mavguard" — but providers put the *client_id* in `aud`, so a
    # literal app-name default silently failed every token. Empty now, and
    # filled from client_id when that is set.
    assert cfg.security.oidc.audience == ""


def test_notifications_section(tmp_path):
    cfg = load_config(_write_config(tmp_path, """
[mavguard]
[notifications]
statustext = false
statustext_severity = 6
control_status_hz = 0.5
"""))
    assert cfg.notifications.statustext is False
    assert cfg.notifications.statustext_severity == 6
    assert cfg.notifications.control_status_hz == 0.5


def test_protocol_section(tmp_path):
    cfg = load_config(_write_config(tmp_path, """
[mavguard]
[protocol]
payload_bypass_ownership = false
default_role = "pilot"
"""))
    assert cfg.protocol.payload_bypass_ownership is False
    assert cfg.protocol.default_role == "pilot"


def test_roles_section(tmp_path):
    cfg = load_config(_write_config(tmp_path, """
[mavguard]
[roles]
pilots = ["tcp-198.51.100.10:14550", "gcs-main"]
payload_ops = ["tcp-198.51.100.20:14550"]
"""))
    assert cfg.roles.pilots == ["tcp-198.51.100.10:14550", "gcs-main"]
    assert cfg.roles.payload_ops == ["tcp-198.51.100.20:14550"]


def test_oidc_section(tmp_path):
    cfg = load_config(_write_config(tmp_path, """
[mavguard]
[security]
tier = "oidc"

[security.oidc]
issuer = "https://auth.example.com/app/o/mavguard/"
audience = "my-app"
pilot_groups = ["admin", "pilots"]
payload_op_groups = ["camera-ops"]
jwks_cache_ttl = 7200
"""))
    assert cfg.security.tier == "oidc"
    assert cfg.security.oidc.issuer == "https://auth.example.com/app/o/mavguard/"
    assert cfg.security.oidc.audience == "my-app"
    assert cfg.security.oidc.pilot_groups == ["admin", "pilots"]
    assert cfg.security.oidc.payload_op_groups == ["camera-ops"]
    assert cfg.security.oidc.jwks_cache_ttl == 7200


def test_websocket_section(tmp_path):
    cfg = load_config(_write_config(tmp_path, """
[mavguard]
[clients]
transports = ["tcp", "websocket"]

[clients.websocket]
bind = "127.0.0.1"
port = 8080
"""))
    assert "websocket" in cfg.clients.transports
    assert cfg.clients.websocket.bind == "127.0.0.1"
    assert cfg.clients.websocket.port == 8080


def test_full_example_config(tmp_path):
    """Parse the actual example config file."""
    import shutil
    example = Path(__file__).parent.parent / "mavguard.toml"
    if example.exists():
        cfg = load_config(example)
        assert cfg.system_id == 1
        assert cfg.notifications.statustext is True
        assert cfg.protocol.payload_bypass_ownership is True
