"""Core broker: routes MAVLink between FC and clients, enforces two-gate auth.

Gate 1 (Role): static — does the client's role permit this command group?
Gate 2 (Ownership): dynamic — does the client own the vehicle?

Payload commands bypass Gate 2 when payload_bypass_ownership is enabled.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time

from mavguard.broker_log import BrokerLog
from mavguard.client import Client
from mavguard.config import MavguardConfig
from mavguard.filtering import (
    CommandGroup,
    Role,
    get_command_group,
    is_command,
    role_allows,
    PAYLOAD_MAV_CMDS,
)
from mavguard.mavlink_util import (
    build_change_operator_control_ack_v2,
    build_command_ack_v2,
    build_control_status_v2,
    build_heartbeat_v2,
    build_request_data_stream_v2,
    build_statustext_v2,
    extract_frames,
    get_component_id,
    get_system_id,
    STREAM_ALL,
)
from mavguard.ownership import ActionType, OwnershipEngine, Result
from mavguard.protocol import ControlServer
from mavguard.security.base import SecurityPlugin
from mavguard.security.minimal import MinimalSecurity
from mavguard.security.token import TokenSecurity
from mavguard.sim import PATTERNS, SimulatedFC

try:
    from mavguard.security.oidc import OidcSecurity
    HAS_OIDC = True
except ImportError:
    HAS_OIDC = False
from mavguard.tak_bridge import TakBridge
from mavguard.tak_bridge import TakConfig as TakBridgeConfig
from mavguard.transports.base import ClientTransport, FcTransport
from mavguard.transports.serial import SerialFcTransport
from mavguard.transports.tcp import TcpClientTransport, TcpFcTransport
from mavguard.transports.udp import UdpClientTransport

try:
    from mavguard.transports.websocket import WebSocketClientTransport
    HAS_WEBSOCKET = True
except ImportError:
    HAS_WEBSOCKET = False

log = logging.getLogger(__name__)

COMMAND_LONG_ID = 76
COMMAND_INT_ID = 75
CHANGE_OPERATOR_CONTROL_ID = 5
CHANGE_OPERATOR_CONTROL_ACK_ID = 6

_ROLE_MAP = {
    "pilot": Role.PILOT,
    "payload-op": Role.PAYLOAD_OP,
    "payload_op": Role.PAYLOAD_OP,
    "observer": Role.OBSERVER,
}


class Broker:
    def __init__(self, config: MavguardConfig):
        self._config = config
        self._fc: FcTransport | None = None
        self._client_transports: list[ClientTransport] = []
        self._clients: dict[str, Client] = {}
        self._ownership = OwnershipEngine(
            disconnect_timeout=config.ownership.disconnect_timeout_s,
            request_timeout=config.ownership.request_timeout_s,
        )
        self._control: ControlServer | None = None
        self._security: SecurityPlugin = self._build_security(config)
        self._seq = 0

        self._transport_of: dict[str, str] = {}
        self._client_buffers: dict[str, bytearray] = {}
        self._fc_buffer = bytearray()

        self._client_to_ctrl: dict[str, str] = {}
        self._ctrl_to_client: dict[str, str] = {}

        self._ws_transport: WebSocketClientTransport | None = None if not HAS_WEBSOCKET else None
        self._audit = BrokerLog(config.log)
        self._disconnect_timer: asyncio.TimerHandle | None = None
        self._request_timer: asyncio.TimerHandle | None = None

        self._tak = TakBridge(TakBridgeConfig(
            enabled=config.tak.enabled,
            server_host=config.tak.server_host,
            server_port=config.tak.server_port,
            protocol=config.tak.protocol,
            callsign=config.tak.callsign,
            cot_type=config.tak.cot_type,
            stale_seconds=config.tak.stale_seconds,
            rate_hz=config.tak.rate_hz,
            uid=config.tak.uid,
        ))

        self._default_role = _ROLE_MAP.get(
            config.protocol.default_role, Role.OBSERVER
        )
        self._pilot_ids: set[str] = set(config.roles.pilots)
        self._payload_op_ids: set[str] = set(config.roles.payload_ops)

        self._commands_forwarded = 0
        self._commands_denied = 0

        self._sim: SimulatedFC | None = None
        if config.sim.enabled:
            self._sim = SimulatedFC(
                port=config.sim.port,
                bind=config.sim.bind,
                lat=config.sim.lat,
                lon=config.sim.lon,
                alt=config.sim.alt,
                pattern=config.sim.pattern,
                speed=config.sim.speed,
                radius=config.sim.radius,
                sys_id=config.system_id,
            )

    def _build_security(self, config: MavguardConfig) -> SecurityPlugin:
        if config.security.tier == "oidc":
            if not HAS_OIDC:
                raise RuntimeError("OIDC security requires PyJWT: pip install 'mavguard[oidc]'")
            oidc_cfg = config.security.oidc
            return OidcSecurity(
                issuer=oidc_cfg.issuer,
                audience=oidc_cfg.audience,
                pilot_groups=oidc_cfg.pilot_groups,
                payload_op_groups=oidc_cfg.payload_op_groups,
                public_key_file=oidc_cfg.public_key_file or None,
                jwks_cache_ttl=oidc_cfg.jwks_cache_ttl,
                groups_claim=oidc_cfg.groups_claim,
            )
        if config.security.tier == "token":
            return TokenSecurity(config.security.token.tokens_file)
        return MinimalSecurity()

    def _build_fc_transport(self) -> FcTransport:
        fc = self._config.fc
        if fc.transport == "tcp":
            return TcpFcTransport(fc.host, fc.port if isinstance(fc.port, int) else int(fc.port))
        return SerialFcTransport(fc.port, fc.baud)

    def _build_client_transports(self) -> list[ClientTransport]:
        transports = []
        clients = self._config.clients
        for t in clients.transports:
            if t == "tcp":
                transports.append(TcpClientTransport(clients.tcp.bind, clients.tcp.port))
            elif t == "udp":
                transports.append(UdpClientTransport(clients.udp.bind, clients.udp.port))
            elif t == "websocket":
                if not HAS_WEBSOCKET:
                    raise RuntimeError("aiohttp required for WebSocket: pip install 'mavguard[websocket]'")
                transports.append(WebSocketClientTransport(
                    clients.websocket.bind, clients.websocket.port,
                    auth_info=self.auth_info(),
                    sim=self._config.is_sim))
        return transports

    def auth_info(self) -> dict:
        """What a browser needs to log in, or that it needn't.

        Only ever describes a PKCE public-client flow, so nothing secret is
        exposed: the client_id is public by design, and there is no secret to
        leak. A broker on the `minimal` or `token` tier reports
        required=False, which is what lets a field laptop with no network
        reach the vehicle at all.
        """
        if self._config.security.tier != "oidc":
            return {"required": False, "tier": self._config.security.tier}
        oidc = self._config.security.oidc
        return {
            "required": True,
            "tier": "oidc",
            "issuer": oidc.issuer,
            "client_id": oidc.client_id,
            "scopes": oidc.scopes,
        }

    def _resolve_role(self, client_id: str) -> Role:
        if client_id in self._pilot_ids:
            return Role.PILOT
        if client_id in self._payload_op_ids:
            return Role.PAYLOAD_OP
        return self._default_role

    def apply_policy(self, policy: dict) -> None:
        """Hot-apply per-device policy pushed from the hub.

        Only touches fields the hub is allowed to override; the security
        tier and OIDC config stay as the broker's own TOML says — the hub
        holds no signing keys and cannot change who validates tokens.
        """
        if "default_role" in policy:
            role = _ROLE_MAP.get(policy["default_role"])
            if role is not None:
                self._default_role = role
                log.info("Policy: default_role → %s", role.value)
        if "allowed_pilots" in policy:
            self._pilot_ids = set(policy["allowed_pilots"])
            log.info("Policy: allowed_pilots → %s", self._pilot_ids)
        if "allowed_payload_ops" in policy:
            self._payload_op_ids = set(policy["allowed_payload_ops"])
            log.info("Policy: allowed_payload_ops → %s", self._payload_op_ids)
        for cid, client in self._clients.items():
            client.role = self._resolve_role(cid)

    def inject(self, fc=None, clients=None, control=None) -> None:
        """Supply transports instead of building them from config.

        mavguard-router runs a broker whose flight controller is a serial
        radio and whose clients arrive down a WebSocket to a hub. Rather than
        reimplement the two gates out there — where they would drift from
        these — it borrows this broker whole and swaps the plumbing.
        """
        if fc is not None:
            self._fc = fc
        if clients is not None:
            self._client_transports = list(clients)
        if control is not None:
            self._control = control

    async def start(self) -> None:
        # The sim must be listening before the FC transport dials it, or the
        # transport burns its first retry interval on a refused connection.
        if self._sim and self._config.sim.auto_start:
            await self._sim.start()

        if self._fc is None:
            self._fc = self._build_fc_transport()
        if not self._client_transports:
            self._client_transports = self._build_client_transports()

        await self._fc.start(self._on_fc_data)

        for ct in self._client_transports:
            label = type(ct).__name__.replace("ClientTransport", "").lower()

            def _connect(cid, writer, _label=label):
                self._transport_of[cid] = _label
                self._on_client_connect(cid, writer)

            await ct.start(_connect, self._on_client_data, self._on_client_disconnect)
            if HAS_WEBSOCKET and isinstance(ct, WebSocketClientTransport):
                ct.set_control_handler(self._on_control_message)
                self._ws_transport = ct

        if self._control is None:
            self._control = ControlServer(
                self._config.control.bind,
                self._config.control.port,
                self._on_control_message,
            )
        await self._control.start()

        await self._tak.start()
        asyncio.create_task(self._heartbeat_loop())
        asyncio.create_task(self._request_streams())

        self._audit.write("broker_start", {
            "fc_transport": self._config.fc.transport,
            "client_transports": self._config.clients.transports,
            "security_tier": self._config.security.tier,
            "default_role": self._config.protocol.default_role,
        })
        log.info(
            "Broker started — FC: %s, clients: %s, security: %s",
            self._config.fc.transport,
            self._config.clients.transports,
            self._config.security.tier,
        )

    async def stop(self) -> None:
        if self._sim:
            await self._sim.stop()
        await self._tak.stop()
        if self._fc:
            await self._fc.stop()
        for ct in self._client_transports:
            await ct.stop()
        if self._control:
            await self._control.stop()
        if self._disconnect_timer:
            self._disconnect_timer.cancel()
        if self._request_timer:
            self._request_timer.cancel()
        self._audit.write("broker_stop", {
            "commands_forwarded": self._commands_forwarded,
            "commands_denied": self._commands_denied,
        })
        self._audit.close()
        log.info(
            "Broker stopped — forwarded: %d, denied: %d",
            self._commands_forwarded,
            self._commands_denied,
        )

    # ── FC data handling ─────────────────────────────────────────────

    def _on_fc_data(self, data: bytes) -> None:
        for ct in self._client_transports:
            asyncio.create_task(ct.broadcast(data))

        if self._config.tak.enabled:
            self._fc_buffer.extend(data)
            frames = extract_frames(self._fc_buffer)
            for frame_bytes, msg_id in frames:
                if frame_bytes[0] == 0xFD:
                    payload_start = 10
                else:
                    payload_start = 6
                self._tak.update_from_mavlink(msg_id, frame_bytes, payload_start)

    # ── Client connection lifecycle ──────────────────────────────────

    def _on_client_connect(self, client_id: str, writer) -> None:
        # Clients may name themselves now, so the id prefix is not a
        # transport label. Take it from whichever transport reported them.
        transport_type = self._transport_of.get(client_id, "unknown")
        self._clients[client_id] = Client(
            client_id=client_id,
            transport_type=transport_type,
            role=self._resolve_role(client_id),
        )
        self._client_buffers[client_id] = bytearray()
        self._audit.client_event("client_connect", client_id=client_id,
                                 role=self._clients[client_id].role.value,
                                 transport=transport_type)
        log.info("Client registered: %s (role=%s)", client_id, self._clients[client_id].role.value)

        result = self._ownership.client_reconnected(client_id)
        self._execute_actions(result)

    def _on_client_disconnect(self, client_id: str) -> None:
        self._clients.pop(client_id, None)
        self._transport_of.pop(client_id, None)
        self._client_buffers.pop(client_id, None)

        ctrl_id = self._client_to_ctrl.pop(client_id, None)
        if ctrl_id:
            self._ctrl_to_client.pop(ctrl_id, None)

        result = self._ownership.client_disconnected(client_id)
        self._execute_actions(result)
        self._audit.client_event("client_disconnect", client_id=client_id)
        log.info("Client unregistered: %s", client_id)

    def _on_client_data(self, client_id: str, data: bytes) -> None:
        """Two-gate authorization for every inbound frame."""
        buf = self._client_buffers.get(client_id)
        if buf is None:
            return

        buf.extend(data)
        frames = extract_frames(buf)

        client = self._clients.get(client_id)
        if not client:
            return

        client.touch()

        for frame_bytes, msg_id in frames:
            if msg_id == CHANGE_OPERATOR_CONTROL_ID:
                self._handle_change_operator_control(client_id, frame_bytes)
                continue

            group = self._classify_frame(frame_bytes, msg_id)
            mav_cmd = None
            if msg_id in (COMMAND_LONG_ID, COMMAND_INT_ID):
                mav_cmd = self._extract_command_field(frame_bytes, msg_id)

            if group == CommandGroup.PASSTHROUGH:
                self._forward_to_fc(frame_bytes)
                continue

            # Gate 1: Role check
            if not role_allows(client.role, group):
                self._deny_command(client_id, frame_bytes, msg_id, "role")
                self._commands_denied += 1
                self._audit.command(client_id=client_id,
                                    role=client.role.value,
                                    msg_id=msg_id, group=group.value,
                                    allowed=False, reason="role",
                                    mav_cmd=mav_cmd)
                continue

            # Gate 2: Ownership check (payload bypasses when configured)
            if group == CommandGroup.PAYLOAD and self._config.protocol.payload_bypass_ownership:
                self._forward_to_fc(frame_bytes)
                self._commands_forwarded += 1
                self._audit.command(client_id=client_id,
                                    role=client.role.value,
                                    msg_id=msg_id, group=group.value,
                                    allowed=True, mav_cmd=mav_cmd)
                continue

            if self._ownership.check_command(client_id):
                self._forward_to_fc(frame_bytes)
                self._commands_forwarded += 1
                self._audit.command(client_id=client_id,
                                    role=client.role.value,
                                    msg_id=msg_id, group=group.value,
                                    allowed=True, mav_cmd=mav_cmd)
            else:
                self._deny_command(client_id, frame_bytes, msg_id, "ownership")
                self._commands_denied += 1
                self._audit.command(client_id=client_id,
                                    role=client.role.value,
                                    msg_id=msg_id, group=group.value,
                                    allowed=False, reason="ownership",
                                    mav_cmd=mav_cmd)

    def _handle_change_operator_control(self, client_id: str, frame_bytes: bytes) -> None:
        """Handle MAVLink CHANGE_OPERATOR_CONTROL (msg 5).

        Payload: uint8 target_system, uint8 control_request, uint8 version,
                 char[25] passkey.
        control_request: 0=release, 1=request control.
        """
        if frame_bytes[0] == 0xFD:
            payload_start = 10
        else:
            payload_start = 6

        if payload_start + 3 > len(frame_bytes):
            return

        gcs_sys = get_system_id(frame_bytes)
        control_request = frame_bytes[payload_start + 1]

        client = self._clients.get(client_id)
        if not client:
            return

        if control_request == 1:
            if client.role != Role.PILOT:
                self._send_operator_ack(client_id, gcs_sys, 1, 2)
                return
            result = self._ownership.claim(client_id)
            self._execute_actions(result)
            if result.allowed:
                self._send_operator_ack(client_id, gcs_sys, 1, 0)
                name = client.display_name or client_id
                self._inject_statustext(f"MAVGUARD: {name} claimed (MAVLink)")
            else:
                self._send_operator_ack(client_id, gcs_sys, 1, 2)
        elif control_request == 0:
            result = self._ownership.release(client_id)
            self._execute_actions(result)
            if result.allowed:
                self._send_operator_ack(client_id, gcs_sys, 0, 0)
                name = client.display_name or client_id
                self._inject_statustext(f"MAVGUARD: {name} released (MAVLink)")
            else:
                self._send_operator_ack(client_id, gcs_sys, 0, 3)

    def _send_operator_ack(self, client_id: str, gcs_sys: int, control_request: int, ack: int) -> None:
        frame = build_change_operator_control_ack_v2(
            system_id=self._config.system_id,
            component_id=self._config.component_id,
            gcs_system_id=gcs_sys,
            control_request=control_request,
            ack=ack,
            seq=self._next_seq(),
        )
        self._send_to_client(client_id, frame)

    def _classify_frame(self, frame_bytes: bytes, msg_id: int) -> CommandGroup:
        mav_cmd = None
        if msg_id in (COMMAND_LONG_ID, COMMAND_INT_ID):
            mav_cmd = self._extract_command_field(frame_bytes, msg_id)
        return get_command_group(msg_id, mav_cmd=mav_cmd)

    def _forward_to_fc(self, frame_bytes: bytes) -> None:
        if self._fc:
            asyncio.create_task(self._fc.write(frame_bytes))

    def _deny_command(self, client_id: str, frame_bytes: bytes, msg_id: int, reason: str) -> None:
        log.debug("Denied msg_id=%d from %s (%s)", msg_id, client_id, reason)

        if msg_id in (COMMAND_LONG_ID, COMMAND_INT_ID):
            src_sys = get_system_id(frame_bytes)
            src_comp = get_component_id(frame_bytes)
            cmd = self._extract_command_field(frame_bytes, msg_id)
            ack = build_command_ack_v2(
                system_id=self._config.system_id,
                component_id=self._config.component_id,
                command=cmd,
                result=4,  # MAV_RESULT_DENIED
                target_system=src_sys,
                target_component=src_comp,
                seq=self._next_seq(),
            )
            self._send_to_client(client_id, ack)

    def _extract_command_field(self, frame_bytes: bytes, msg_id: int) -> int:
        if frame_bytes[0] == 0xFD:  # v2
            payload_start = 10
        else:  # v1
            payload_start = 6

        if msg_id == COMMAND_LONG_ID:
            offset = payload_start + 28
        else:
            offset = payload_start + 28

        if offset + 2 <= len(frame_bytes):
            return struct.unpack_from("<H", frame_bytes, offset)[0]
        return 0

    def _send_to_client(self, client_id: str, data: bytes) -> None:
        for ct in self._client_transports:
            asyncio.create_task(ct.send(client_id, data))

    def _broadcast_to_clients(self, data: bytes) -> None:
        for ct in self._client_transports:
            asyncio.create_task(ct.broadcast(data))

    # ── STATUSTEXT injection ─────────────────────────────────────────

    def _inject_statustext(self, text: str) -> None:
        if not self._config.notifications.statustext:
            return
        frame = build_statustext_v2(
            system_id=self._config.system_id,
            component_id=self._config.component_id,
            severity=self._config.notifications.statustext_severity,
            text=text,
            seq=self._next_seq(),
        )
        self._broadcast_to_clients(frame)

    # ── Control protocol ─────────────────────────────────────────────

    async def _on_control_message(self, msg: dict, ctrl_id: str) -> dict | None:
        op = msg.get("op")

        if op == "identify":
            return await self._handle_identify(msg, ctrl_id)
        elif op == "claim":
            return self._handle_claim(ctrl_id)
        elif op == "release":
            return self._handle_release(ctrl_id)
        elif op == "request":
            return self._handle_request(ctrl_id)
        elif op == "approve":
            return self._handle_approve(ctrl_id)
        elif op == "deny":
            return self._handle_deny(ctrl_id)
        elif op == "force_claim":
            return self._handle_force_claim(msg, ctrl_id)
        elif op == "status":
            return self._handle_status()
        elif op == "set_role":
            return self._handle_set_role(msg, ctrl_id)
        elif op == "sim_status":
            return self._handle_sim_status()
        elif op in ("sim_start", "sim_stop", "sim_config"):
            return await self._handle_sim_control(op, msg, ctrl_id)
        else:
            return {"error": f"unknown op: {op}"}

    # ── Simulator control ────────────────────────────────────────────

    def _handle_sim_status(self) -> dict:
        if not self._sim:
            return {"op": "sim_status", "available": False}
        return {
            "op": "sim_status",
            "available": True,
            "controllable": self._config.sim.allow_remote_control,
            **self._sim.status(),
        }

    async def _handle_sim_control(self, op: str, msg: dict, ctrl_id: str) -> dict:
        """Start/stop/retune the built-in simulator.

        Gated on the pilot role — the sim is the vehicle as far as every other
        client is concerned, so moving it is a piloting action, not a view
        preference.
        """
        ref = op
        if not self._sim:
            return {"op": "ack", "ref": ref, "result": "error",
                    "reason": "simulator not enabled"}
        if not self._config.sim.allow_remote_control:
            return {"op": "ack", "ref": ref, "result": "denied",
                    "reason": "remote sim control disabled"}

        client_id = self._ctrl_to_client.get(ctrl_id)
        client = self._clients.get(client_id) if client_id else None
        if client and client.role != Role.PILOT:
            return {"op": "ack", "ref": ref, "result": "denied",
                    "reason": "only pilots can control the simulator"}

        who = (client.display_name if client else None) or client_id or ctrl_id

        try:
            if op == "sim_start":
                await self._sim.start()
                log.info("Simulator started by %s", who)
                self._inject_statustext("MAVGUARD: simulator started")
            elif op == "sim_stop":
                await self._sim.stop()
                log.info("Simulator stopped by %s", who)
                self._inject_statustext("MAVGUARD: simulator stopped")
            else:
                self._apply_sim_config(msg)
                log.info("Simulator reconfigured by %s", who)
        except ValueError as e:
            return {"op": "ack", "ref": ref, "result": "error", "reason": str(e)}

        status = self._handle_sim_status()
        if self._ws_transport:
            asyncio.create_task(self._ws_transport.broadcast_control(status))
        if self._control:
            asyncio.create_task(self._control.broadcast(status))

        return {"op": "ack", "ref": ref, "result": "ok", **self._sim.status()}

    def _apply_sim_config(self, msg: dict) -> None:
        assert self._sim is not None
        if "pattern" in msg:
            pattern = msg["pattern"]
            if pattern not in PATTERNS:
                raise ValueError(f"unknown pattern: {pattern}")
            self._sim.set_pattern(pattern)
        if "speed" in msg:
            self._sim.set_speed(float(msg["speed"]))
        if "radius" in msg:
            self._sim.set_radius(float(msg["radius"]))
        if "armed" in msg:
            self._sim.set_armed(bool(msg["armed"]))
        if "battery" in msg:
            self._sim.set_battery(float(msg["battery"]))
        if "lat" in msg and "lon" in msg:
            self._sim.set_home(float(msg["lat"]), float(msg["lon"]))

    async def _handle_identify(self, msg: dict, ctrl_id: str) -> dict:
        client_id = msg.get("client_id")
        if not client_id:
            return {"op": "ack", "ref": "identify", "result": "error", "reason": "missing client_id"}

        authenticated = await self._security.authenticate(client_id, msg)
        if not authenticated and self._config.security.tier != "minimal":
            return {"op": "ack", "ref": "identify", "result": "error", "reason": "auth failed"}

        self._ctrl_to_client[ctrl_id] = client_id
        self._client_to_ctrl[client_id] = ctrl_id

        client = self._clients.get(client_id)
        if client:
            client.has_control_channel = True
            client.display_name = msg.get("name", client_id)
            if HAS_OIDC and isinstance(self._security, OidcSecurity):
                client.role = self._security.get_role_for_client(client_id)
                oidc_name = self._security.get_display_name(client_id)
                if oidc_name:
                    client.display_name = oidc_name
            else:
                client.role = self._resolve_role(client_id)

        resolved_role = client.role.value if client else self._default_role.value
        self._audit.client_event("identify", client_id=client_id,
                                 role=resolved_role,
                                 name=msg.get("name", ""))
        return {
            "op": "ack",
            "ref": "identify",
            "result": "ok",
            "client_id": client_id,
            "role": resolved_role,
        }

    def _handle_claim(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "claim", "result": "error", "reason": "not identified"}

        client = self._clients.get(client_id)
        if client and client.role != Role.PILOT:
            return {"op": "ack", "ref": "claim", "result": "denied", "reason": "only pilots can claim"}

        if not self._security.authorize_claim(client_id):
            return {"op": "ack", "ref": "claim", "result": "denied", "reason": "not authorized"}

        result = self._ownership.claim(client_id)
        self._execute_actions(result)
        state = self._ownership.get_state()

        if result.allowed:
            name = (client.display_name if client else client_id) or client_id
            self._inject_statustext(f"MAVGUARD: {name} claimed control")

        return {
            "op": "ack",
            "ref": "claim",
            "result": "ok" if result.allowed else "denied",
            **state,
        }

    def _handle_release(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "release", "result": "error", "reason": "not identified"}

        result = self._ownership.release(client_id)
        self._execute_actions(result)
        state = self._ownership.get_state()

        if result.allowed:
            client = self._clients.get(client_id)
            name = (client.display_name if client else client_id) or client_id
            self._inject_statustext(f"MAVGUARD: {name} released control")

        return {"op": "ack", "ref": "release", "result": "ok" if result.allowed else "denied", **state}

    def _handle_request(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "request", "result": "error", "reason": "not identified"}

        client = self._clients.get(client_id)
        if client and client.role != Role.PILOT:
            return {"op": "ack", "ref": "request", "result": "denied", "reason": "only pilots can request"}

        result = self._ownership.request_transfer(client_id)
        self._execute_actions(result)

        if result.allowed:
            name = (client.display_name if client else client_id) or client_id
            self._inject_statustext(f"MAVGUARD: {name} requesting control")

        return {"op": "ack", "ref": "request", "result": "ok" if result.allowed else "denied"}

    def _handle_approve(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "approve", "result": "error", "reason": "not identified"}

        result = self._ownership.approve_transfer(client_id)
        self._execute_actions(result)
        state = self._ownership.get_state()

        if result.allowed:
            self._inject_statustext(f"MAVGUARD: control transferred to {state.get('owner', '?')}")

        return {"op": "ack", "ref": "approve", "result": "ok" if result.allowed else "denied", **state}

    def _handle_deny(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "deny", "result": "error", "reason": "not identified"}

        result = self._ownership.deny_transfer(client_id)
        self._execute_actions(result)
        return {"op": "ack", "ref": "deny", "result": "ok" if result.allowed else "denied"}

    def _handle_force_claim(self, msg: dict, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "force_claim", "result": "error", "reason": "not identified"}

        client = self._clients.get(client_id)
        if client and client.role != Role.PILOT:
            return {"op": "ack", "ref": "force_claim", "result": "denied", "reason": "only pilots can claim"}

        priority = msg.get("priority", 0)
        result = self._ownership.force_claim(client_id, priority)
        self._execute_actions(result)
        state = self._ownership.get_state()

        if result.allowed:
            name = (client.display_name if client else client_id) or client_id
            self._inject_statustext(f"MAVGUARD: {name} FORCE claimed (pri={priority})")

        return {
            "op": "ack",
            "ref": "force_claim",
            "result": "ok" if result.allowed else "denied",
            **state,
        }

    def _handle_set_role(self, msg: dict, ctrl_id: str) -> dict:
        target_id = msg.get("target_client_id")
        new_role_str = msg.get("role", "")
        if not target_id:
            return {"op": "ack", "ref": "set_role", "result": "error", "reason": "missing target_client_id"}
        new_role = _ROLE_MAP.get(new_role_str)
        if new_role is None:
            return {"op": "ack", "ref": "set_role", "result": "error", "reason": f"unknown role: {new_role_str}"}

        target = self._clients.get(target_id)
        if not target:
            return {"op": "ack", "ref": "set_role", "result": "error", "reason": "client not found"}

        prev_role = target.role.value
        target.role = new_role
        self._audit.client_event("role_change", client_id=target_id,
                                 role=new_role.value,
                                 extra={"prev_role": prev_role, "by": ctrl_id})
        log.info("Role changed: %s → %s (by %s)", target_id, new_role.value, ctrl_id)
        return {"op": "ack", "ref": "set_role", "result": "ok", "client_id": target_id, "role": new_role.value}

    def _handle_status(self) -> dict:
        state = self._ownership.get_state()
        client_info = {
            cid: {"role": c.role.value, "name": c.display_name, "transport": c.transport_type}
            for cid, c in self._clients.items()
        }
        return {
            "op": "status",
            **state,
            "clients": client_info,
            "stats": {
                "commands_forwarded": self._commands_forwarded,
                "commands_denied": self._commands_denied,
            },
        }

    # ── Action executor ──────────────────────────────────────────────

    def _execute_actions(self, result: Result) -> None:
        for action in result.actions:
            if action.type in (ActionType.NOTIFY_ALL, ActionType.NOTIFY_CLIENT):
                event = action.data.get("event")
                if event:
                    self._audit.ownership(event, action.data)

        loop = asyncio.get_event_loop()
        for action in result.actions:
            if action.type == ActionType.NOTIFY_CLIENT and action.client_id:
                ctrl_id = self._client_to_ctrl.get(action.client_id)
                if ctrl_id and self._control:
                    asyncio.create_task(
                        self._control.send_to(ctrl_id, {"op": "notify", **action.data})
                    )
                if ctrl_id and self._ws_transport:
                    asyncio.create_task(
                        self._ws_transport.send_control(ctrl_id, {"op": "notify", **action.data})
                    )
            elif action.type == ActionType.NOTIFY_ALL:
                notify_msg = {"op": "notify", **action.data}
                if self._control:
                    asyncio.create_task(self._control.broadcast(notify_msg))
                if self._ws_transport:
                    asyncio.create_task(self._ws_transport.broadcast_control(notify_msg))
                event = action.data.get("event", "")
                if event in ("released", "owner_disconnecting"):
                    owner = action.data.get("prev_owner") or action.data.get("owner", "?")
                    if event == "released":
                        self._inject_statustext(f"MAVGUARD: {owner} released control")
                    else:
                        timeout = action.data.get("timeout", 5.0)
                        self._inject_statustext(f"MAVGUARD: owner disconnecting ({timeout:.0f}s)")
            elif action.type == ActionType.START_DISCONNECT_TIMER:
                if self._disconnect_timer:
                    self._disconnect_timer.cancel()
                timeout = action.data.get("timeout", 5.0)
                cid = action.data.get("client_id", "")
                self._disconnect_timer = loop.call_later(
                    timeout,
                    lambda c=cid: self._on_disconnect_timeout(c),
                )
            elif action.type == ActionType.CANCEL_DISCONNECT_TIMER:
                if self._disconnect_timer:
                    self._disconnect_timer.cancel()
                    self._disconnect_timer = None
            elif action.type == ActionType.START_REQUEST_TIMER:
                if self._request_timer:
                    self._request_timer.cancel()
                timeout = action.data.get("timeout", 30.0)
                self._request_timer = loop.call_later(
                    timeout, self._on_request_timeout
                )
            elif action.type == ActionType.CANCEL_REQUEST_TIMER:
                if self._request_timer:
                    self._request_timer.cancel()
                    self._request_timer = None

    def _on_disconnect_timeout(self, client_id: str) -> None:
        log.info("Owner disconnect timeout: %s", client_id)
        self._audit.ownership("disconnect_timeout", {"client": client_id})
        result = self._ownership.disconnect_timeout_fired(client_id)
        self._execute_actions(result)
        self._inject_statustext("MAVGUARD: control released (timeout)")

    def _on_request_timeout(self) -> None:
        log.info("Transfer request timed out")
        self._audit.ownership("request_timeout", {
            "owner": self._ownership.owner_id,
            "requester": self._ownership.requester_id,
        })
        requester = self._ownership.requester_id
        if requester:
            result = self._ownership.deny_transfer(self._ownership.owner_id or "")
            self._execute_actions(result)

    # ── Heartbeat + CONTROL_STATUS broadcast ─────────────────────────

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                hb = build_heartbeat_v2(
                    self._config.system_id,
                    self._config.component_id,
                    self._next_seq(),
                )
                self._broadcast_to_clients(hb)

                if self._config.notifications.control_status_hz > 0:
                    owner_sys = 0
                    owner_comp = 0
                    if self._ownership.owner_id:
                        owner = self._clients.get(self._ownership.owner_id)
                        if owner:
                            owner_sys = 1
                    cs = build_control_status_v2(
                        system_id=self._config.system_id,
                        component_id=self._config.component_id,
                        sysid_in_control=owner_sys,
                        compid_in_control=owner_comp,
                        seq=self._next_seq(),
                    )
                    self._broadcast_to_clients(cs)

                await asyncio.sleep(1.0 / max(self._config.notifications.control_status_hz, 0.1))
        except asyncio.CancelledError:
            pass

    async def _request_streams(self) -> None:
        """Ask the FC to stream telemetry, and keep asking.

        Repeated on purpose: the request is a fire-and-forget message on a
        lossy link, an autopilot that reboots forgets it, and a radio that
        drops for 30s comes back streaming nothing. Re-asking every
        `stream_request_interval_s` costs a handful of bytes a minute and
        removes a whole class of "connected but blank" reports.
        """
        cfg = self._config.fc
        rate = getattr(cfg, "stream_rate_hz", 4)
        interval = getattr(cfg, "stream_request_interval_s", 15.0)
        if rate <= 0:
            return
        try:
            while True:
                if self._fc:
                    frame = build_request_data_stream_v2(
                        system_id=self._config.system_id,
                        component_id=self._config.component_id,
                        target_system=0,      # broadcast: we don't know the
                        target_component=0,   # sysid until the first heartbeat
                        stream_id=STREAM_ALL,
                        rate_hz=rate,
                        seq=self._next_seq(),
                    )
                    await self._fc.write(frame)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("stream request loop stopped")

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) % 256
        return self._seq
