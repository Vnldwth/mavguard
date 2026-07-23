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


@dataclass
class TcpClientConfig:
    bind: str = "0.0.0.0"
    port: int = 5760


@dataclass
class UdpClientConfig:
    bind: str = "0.0.0.0"
    port: int = 14550


@dataclass
class ClientsConfig:
    transports: list[str] = field(default_factory=lambda: ["tcp"])
    tcp: TcpClientConfig = field(default_factory=TcpClientConfig)
    udp: UdpClientConfig = field(default_factory=UdpClientConfig)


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
class SecurityConfig:
    tier: str = "minimal"
    token: TokenSecurityConfig = field(default_factory=TokenSecurityConfig)


@dataclass
class MavguardConfig:
    system_id: int = 1
    component_id: int = 191
    fc: FcConfig = field(default_factory=FcConfig)
    clients: ClientsConfig = field(default_factory=ClientsConfig)
    ownership: OwnershipConfig = field(default_factory=OwnershipConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)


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

    fc = FcConfig(**{k: v for k, v in fc_data.items() if k in FcConfig.__dataclass_fields__})

    tcp_data = clients_data.pop("tcp", {})
    udp_data = clients_data.pop("udp", {})
    clients = ClientsConfig(
        transports=clients_data.get("transports", ["tcp"]),
        tcp=TcpClientConfig(**tcp_data) if tcp_data else TcpClientConfig(),
        udp=UdpClientConfig(**udp_data) if udp_data else UdpClientConfig(),
    )

    ownership = OwnershipConfig(**{k: v for k, v in ownership_data.items() if k in OwnershipConfig.__dataclass_fields__})
    control = ControlConfig(**{k: v for k, v in control_data.items() if k in ControlConfig.__dataclass_fields__})

    token_data = security_data.pop("token", {})
    security = SecurityConfig(
        tier=security_data.get("tier", "minimal"),
        token=TokenSecurityConfig(**token_data) if token_data else TokenSecurityConfig(),
    )

    return MavguardConfig(
        system_id=top.get("system_id", 1),
        component_id=top.get("component_id", 191),
        fc=fc,
        clients=clients,
        ownership=ownership,
        control=control,
        security=security,
    )
