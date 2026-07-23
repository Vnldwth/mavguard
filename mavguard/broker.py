"""Core broker: routes MAVLink between FC and clients, enforces ownership."""

from __future__ import annotations

import asyncio
import logging
import time

from mavguard.client import Client
from mavguard.config import MavguardConfig
from mavguard.filtering import is_command
from mavguard.mavlink_util import (
    build_command_ack_v2,
    build_heartbeat_v2,
    extract_frames,
    get_component_id,
    get_system_id,
)
from mavguard.ownership import ActionType, OwnershipEngine, Result
from mavguard.protocol import ControlServer
from mavguard.security.base import SecurityPlugin
from mavguard.security.minimal import MinimalSecurity
from mavguard.security.token import TokenSecurity
from mavguard.transports.base import ClientTransport, FcTransport
from mavguard.transports.serial import SerialFcTransport
from mavguard.transports.tcp import TcpClientTransport, TcpFcTransport
from mavguard.transports.udp import UdpClientTransport

log = logging.getLogger(__name__)

# MAVLink COMMAND_LONG message: command field is at payload offset 28 (uint16)
# but easier to extract with pymavlink. For COMMAND_ACK denied responses,
# we need the command ID from COMMAND_LONG/COMMAND_INT.
COMMAND_LONG_ID = 76
COMMAND_INT_ID = 75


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

        # Per-client inbound buffers for MAVLink frame assembly
        self._client_buffers: dict[str, bytearray] = {}
        # FC inbound buffer
        self._fc_buffer = bytearray()

        # Client ID to control channel ID mapping
        self._client_to_ctrl: dict[str, str] = {}
        self._ctrl_to_client: dict[str, str] = {}

        # Timers
        self._disconnect_timer: asyncio.TimerHandle | None = None
        self._request_timer: asyncio.TimerHandle | None = None

        # Stats
        self._commands_forwarded = 0
        self._commands_denied = 0

    def _build_security(self, config: MavguardConfig) -> SecurityPlugin:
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
        return transports

    async def start(self) -> None:
        self._fc = self._build_fc_transport()
        self._client_transports = self._build_client_transports()

        await self._fc.start(self._on_fc_data)

        for ct in self._client_transports:
            await ct.start(self._on_client_connect, self._on_client_data, self._on_client_disconnect)

        self._control = ControlServer(
            self._config.control.bind,
            self._config.control.port,
            self._on_control_message,
        )
        await self._control.start()

        asyncio.create_task(self._heartbeat_loop())

        log.info(
            "Broker started — FC: %s, clients: %s, security: %s",
            self._config.fc.transport,
            self._config.clients.transports,
            self._config.security.tier,
        )

    async def stop(self) -> None:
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
        log.info(
            "Broker stopped — forwarded: %d, denied: %d",
            self._commands_forwarded,
            self._commands_denied,
        )

    # ── FC data handling ─────────────────────────────────────────────

    def _on_fc_data(self, data: bytes) -> None:
        """Raw bytes arrived from FC — broadcast to all clients."""
        for ct in self._client_transports:
            asyncio.create_task(ct.broadcast(data))

    # ── Client connection lifecycle ──────────────────────────────────

    def _on_client_connect(self, client_id: str, writer) -> None:
        transport_type = client_id.split("-")[0]
        self._clients[client_id] = Client(
            client_id=client_id, transport_type=transport_type
        )
        self._client_buffers[client_id] = bytearray()
        log.info("Client registered: %s", client_id)

        result = self._ownership.client_reconnected(client_id)
        self._execute_actions(result)

    def _on_client_disconnect(self, client_id: str) -> None:
        self._clients.pop(client_id, None)
        self._client_buffers.pop(client_id, None)

        ctrl_id = self._client_to_ctrl.pop(client_id, None)
        if ctrl_id:
            self._ctrl_to_client.pop(ctrl_id, None)

        result = self._ownership.client_disconnected(client_id)
        self._execute_actions(result)
        log.info("Client unregistered: %s", client_id)

    def _on_client_data(self, client_id: str, data: bytes) -> None:
        """Raw bytes from a GCS client — parse frames, filter, forward."""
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
            if is_command(msg_id):
                if self._ownership.check_command(client_id):
                    self._forward_to_fc(frame_bytes)
                    self._commands_forwarded += 1
                else:
                    self._deny_command(client_id, frame_bytes, msg_id)
                    self._commands_denied += 1
            else:
                self._forward_to_fc(frame_bytes)

    def _forward_to_fc(self, frame_bytes: bytes) -> None:
        if self._fc:
            asyncio.create_task(self._fc.write(frame_bytes))

    def _deny_command(self, client_id: str, frame_bytes: bytes, msg_id: int) -> None:
        log.debug("Denied msg_id=%d from %s (not owner)", msg_id, client_id)

        # Send COMMAND_ACK(DENIED) for COMMAND_LONG/COMMAND_INT
        if msg_id in (COMMAND_LONG_ID, COMMAND_INT_ID):
            src_sys = get_system_id(frame_bytes)
            src_comp = get_component_id(frame_bytes)
            # Extract the command field from payload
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
        """Extract the 'command' field from a COMMAND_LONG or COMMAND_INT frame."""
        import struct

        if frame_bytes[0] == 0xFD:  # v2
            payload_start = 10
        else:  # v1
            payload_start = 6

        if msg_id == COMMAND_LONG_ID:
            # COMMAND_LONG: command is uint16 at payload offset 28
            offset = payload_start + 28
        else:
            # COMMAND_INT: command is uint16 at payload offset 28
            offset = payload_start + 28

        if offset + 2 <= len(frame_bytes):
            return struct.unpack_from("<H", frame_bytes, offset)[0]
        return 0

    def _send_to_client(self, client_id: str, data: bytes) -> None:
        for ct in self._client_transports:
            asyncio.create_task(ct.send(client_id, data))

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
        else:
            return {"error": f"unknown op: {op}"}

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

        return {"op": "ack", "ref": "identify", "result": "ok", "client_id": client_id}

    def _handle_claim(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "claim", "result": "error", "reason": "not identified"}

        if not self._security.authorize_claim(client_id):
            return {"op": "ack", "ref": "claim", "result": "denied", "reason": "not authorized"}

        result = self._ownership.claim(client_id)
        self._execute_actions(result)
        state = self._ownership.get_state()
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
        return {"op": "ack", "ref": "release", "result": "ok" if result.allowed else "denied", **state}

    def _handle_request(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "request", "result": "error", "reason": "not identified"}

        result = self._ownership.request_transfer(client_id)
        self._execute_actions(result)
        return {"op": "ack", "ref": "request", "result": "ok" if result.allowed else "denied"}

    def _handle_approve(self, ctrl_id: str) -> dict:
        client_id = self._ctrl_to_client.get(ctrl_id)
        if not client_id:
            return {"op": "ack", "ref": "approve", "result": "error", "reason": "not identified"}

        result = self._ownership.approve_transfer(client_id)
        self._execute_actions(result)
        state = self._ownership.get_state()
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

        priority = msg.get("priority", 0)
        result = self._ownership.force_claim(client_id, priority)
        self._execute_actions(result)
        state = self._ownership.get_state()
        return {
            "op": "ack",
            "ref": "force_claim",
            "result": "ok" if result.allowed else "denied",
            **state,
        }

    def _handle_status(self) -> dict:
        state = self._ownership.get_state()
        return {
            "op": "status",
            **state,
            "clients": list(self._clients.keys()),
            "stats": {
                "commands_forwarded": self._commands_forwarded,
                "commands_denied": self._commands_denied,
            },
        }

    # ── Action executor ──────────────────────────────────────────────

    def _execute_actions(self, result: Result) -> None:
        loop = asyncio.get_event_loop()
        for action in result.actions:
            if action.type == ActionType.NOTIFY_CLIENT and action.client_id:
                ctrl_id = self._client_to_ctrl.get(action.client_id)
                if ctrl_id and self._control:
                    asyncio.create_task(
                        self._control.send_to(ctrl_id, {"op": "notify", **action.data})
                    )
            elif action.type == ActionType.NOTIFY_ALL:
                if self._control:
                    asyncio.create_task(
                        self._control.broadcast({"op": "notify", **action.data})
                    )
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
        result = self._ownership.disconnect_timeout_fired(client_id)
        self._execute_actions(result)

    def _on_request_timeout(self) -> None:
        log.info("Transfer request timed out")
        requester = self._ownership.requester_id
        if requester:
            result = self._ownership.deny_transfer(self._ownership.owner_id or "")
            self._execute_actions(result)

    # ── Heartbeat ────────────────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                hb = build_heartbeat_v2(
                    self._config.system_id,
                    self._config.component_id,
                    self._next_seq(),
                )
                for ct in self._client_transports:
                    asyncio.create_task(ct.broadcast(hb))
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) % 256
        return self._seq
