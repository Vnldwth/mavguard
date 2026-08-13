from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib


@dataclass
class FcConfig:
    transport: str = "serial"
    port: str = "/dev/ttyAMA0"
    baud: int = 57600
    host: str = "127.0.0.1"
    # Telemetry the broker asks the autopilot to send. 4 Hz is the usual GCS
    # default and fits comfortably in a 57.6k radio link alongside commands;
    # drop it on a congested Silvus link that is also carrying video. 0
    # disables the request entirely, for a link where something else (a GCS,
    # or non-zero SRn_* params) is already driving the streams.
    stream_rate_hz: int = 4
    stream_request_interval_s: float = 15.0


@dataclass
class TcpClientConfig:
    bind: str = "0.0.0.0"
    port: int = 5760


@dataclass
class UdpClientConfig:
    bind: str = "0.0.0.0"
    port: int = 14550


@dataclass
class WsClientConfig:
    bind: str = "0.0.0.0"
    port: int = 5780


@dataclass
class ClientsConfig:
    transports: list[str] = field(default_factory=lambda: ["tcp"])
    tcp: TcpClientConfig = field(default_factory=TcpClientConfig)
    udp: UdpClientConfig = field(default_factory=UdpClientConfig)
    websocket: WsClientConfig = field(default_factory=WsClientConfig)


@dataclass
class OwnershipConfig:
    mode: str = "open"
    disconnect_timeout_s: float = 5.0
    request_timeout_s: float = 30.0


@dataclass
class ControlConfig:
    bind: str = "0.0.0.0"
    port: int = 5790


@dataclass
class TokenSecurityConfig:
    tokens_file: str = "/etc/mavguard/tokens.json"


@dataclass
class OidcSecurityConfig:
    issuer: str = ""
    # Providers put the *client_id* in the `aud` claim, so audience must equal
    # client_id unless a custom mapping says otherwise. Getting this wrong
    # fails every token and silently makes everyone an observer.
    audience: str = ""
    client_id: str = ""
    scopes: list[str] = field(
        default_factory=lambda: ["openid", "profile", "email", "groups"])
    pilot_groups: list[str] = field(default_factory=list)
    payload_op_groups: list[str] = field(default_factory=list)
    public_key_file: str = ""
    jwks_cache_ttl: int = 3600
    groups_claim: str = "groups"

    def __post_init__(self) -> None:
        # One less way to misconfigure it.
        if not self.audience and self.client_id:
            self.audience = self.client_id


@dataclass
class SecurityConfig:
    tier: str = "minimal"
    token: TokenSecurityConfig = field(default_factory=TokenSecurityConfig)
    oidc: OidcSecurityConfig = field(default_factory=OidcSecurityConfig)


@dataclass
class NotificationsConfig:
    statustext: bool = True
    statustext_severity: int = 4  # MAV_SEVERITY_WARNING — triggers QGC voice
    control_status_hz: float = 1.0


@dataclass
class ProtocolConfig:
    payload_bypass_ownership: bool = True
    default_role: str = "observer"


@dataclass
class RoleMappingConfig:
    pilots: list[str] = field(default_factory=list)
    payload_ops: list[str] = field(default_factory=list)


@dataclass
class TakConfig:
    enabled: bool = False
    server_host: str = "192.0.2.103"
    server_port: int = 8089
    protocol: str = "tcp"
    callsign: str = "MAVGUARD-1"
    cot_type: str = "a-f-A-M-H-Q"
    stale_seconds: int = 30
    rate_hz: float = 1.0
    uid: str = ""


@dataclass
class BrokerLogConfig:
    enabled: bool = True
    directory: str = "/var/lib/mavguard/logs"
    retention_days: int = 90


@dataclass
class SimConfig:
    """Built-in fake flight controller, for running without a vehicle.

    When `enabled`, the broker hosts the simulator in-process and it can be
    started/stopped/retuned live from the web UI's Settings panel.
    `auto_start` brings it up with the broker so a fresh container has
    telemetry immediately.
    """

    enabled: bool = False
    auto_start: bool = False
    allow_remote_control: bool = True
    bind: str = "127.0.0.1"
    port: int = 5762
    # Richard T. Steed Memorial Park, San Clemente CA — open playing fields, a plausible flying site.
    lat: float = 33.4445
    lon: float = -117.5843
    alt: float = 50.0
    pattern: str = "circle"
    speed: float = 5.0
    radius: float = 100.0


@dataclass
class MavguardConfig:
    system_id: int = 1
    component_id: int = 191
    fc: FcConfig = field(default_factory=FcConfig)
    clients: ClientsConfig = field(default_factory=ClientsConfig)
    ownership: OwnershipConfig = field(default_factory=OwnershipConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    protocol: ProtocolConfig = field(default_factory=ProtocolConfig)
    roles: RoleMappingConfig = field(default_factory=RoleMappingConfig)
    tak: TakConfig = field(default_factory=TakConfig)
    sim: SimConfig = field(default_factory=SimConfig)
    log: BrokerLogConfig = field(default_factory=BrokerLogConfig)


def _merge_dataclass(cls, data: dict):
    kwargs = {}
    for f in cls.__dataclass_fields__.values():
        if f.name in data:
            val = data[f.name]
            if hasattr(f.type, "__dataclass_fields__") or (
                isinstance(val, dict) and f.name in cls.__dataclass_fields__
            ):
                inner_cls = cls.__dataclass_fields__[f.name].type
                if isinstance(inner_cls, str):
                    inner_cls = globals().get(inner_cls) or locals().get(inner_cls)
                if inner_cls and hasattr(inner_cls, "__dataclass_fields__") and isinstance(val, dict):
                    kwargs[f.name] = _merge_dataclass(inner_cls, val)
                else:
                    kwargs[f.name] = val
            else:
                kwargs[f.name] = val
    return cls(**kwargs)


def load_config(path: Path) -> MavguardConfig:
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    top = raw.get("mavguard", {})
    fc_data = raw.get("fc", {})
    clients_data = raw.get("clients", {})
    ownership_data = raw.get("ownership", {})
    control_data = raw.get("control", {})
    security_data = raw.get("security", {})
    notifications_data = raw.get("notifications", {})
    protocol_data = raw.get("protocol", {})
    roles_data = raw.get("roles", {})
    tak_data = raw.get("tak", {})
    sim_data = raw.get("sim", {})
    log_data = raw.get("log", {})

    fc = FcConfig(**{k: v for k, v in fc_data.items() if k in FcConfig.__dataclass_fields__})

    tcp_data = clients_data.pop("tcp", {})
    udp_data = clients_data.pop("udp", {})
    ws_data = clients_data.pop("websocket", {})
    clients = ClientsConfig(
        transports=clients_data.get("transports", ["tcp"]),
        tcp=TcpClientConfig(**tcp_data) if tcp_data else TcpClientConfig(),
        udp=UdpClientConfig(**udp_data) if udp_data else UdpClientConfig(),
        websocket=WsClientConfig(**ws_data) if ws_data else WsClientConfig(),
    )

    ownership = OwnershipConfig(**{k: v for k, v in ownership_data.items() if k in OwnershipConfig.__dataclass_fields__})
    control = ControlConfig(**{k: v for k, v in control_data.items() if k in ControlConfig.__dataclass_fields__})

    token_data = security_data.pop("token", {})
    oidc_data = security_data.pop("oidc", {})
    security = SecurityConfig(
        tier=security_data.get("tier", "minimal"),
        token=TokenSecurityConfig(**token_data) if token_data else TokenSecurityConfig(),
        oidc=OidcSecurityConfig(**{k: v for k, v in oidc_data.items() if k in OidcSecurityConfig.__dataclass_fields__}) if oidc_data else OidcSecurityConfig(),
    )

    notifications = NotificationsConfig(**{k: v for k, v in notifications_data.items() if k in NotificationsConfig.__dataclass_fields__})
    protocol = ProtocolConfig(**{k: v for k, v in protocol_data.items() if k in ProtocolConfig.__dataclass_fields__})
    roles = RoleMappingConfig(**{k: v for k, v in roles_data.items() if k in RoleMappingConfig.__dataclass_fields__})
    tak = TakConfig(**{k: v for k, v in tak_data.items() if k in TakConfig.__dataclass_fields__}) if tak_data else TakConfig()
    sim = SimConfig(**{k: v for k, v in sim_data.items() if k in SimConfig.__dataclass_fields__}) if sim_data else SimConfig()
    broker_log = BrokerLogConfig(**{k: v for k, v in log_data.items() if k in BrokerLogConfig.__dataclass_fields__}) if log_data else BrokerLogConfig()

    return MavguardConfig(
        system_id=top.get("system_id", 1),
        component_id=top.get("component_id", 191),
        fc=fc,
        clients=clients,
        ownership=ownership,
        control=control,
        security=security,
        notifications=notifications,
        protocol=protocol,
        roles=roles,
        tak=tak,
        sim=sim,
        log=broker_log,
    )
