"""MAVProxy module for mavguard ownership control.

Install:
    cp mavproxy_mavguard.py ~/.mavproxy/mavproxy_mavguard.py
    # In MAVProxy:
    module load mavguard

Commands:
    mavguard status         — show ownership state and connected clients
    mavguard claim          — claim vehicle control
    mavguard release        — release control
    mavguard request        — request transfer from current owner
    mavguard force <pri>    — force claim with priority
    mavguard connect [h:p]  — connect to mavguard control channel
    mavguard disconnect     — disconnect from control channel
"""

import json
import socket
import threading
import time

from MAVProxy.modules.lib import mp_module


class MavguardModule(mp_module.MPModule):
    def __init__(self, mpstate):
        super().__init__(mpstate, "mavguard", "Mavguard ownership control")
        self.add_command("mavguard", self.cmd_mavguard, "mavguard control", [
            "status", "claim", "release", "request", "force", "connect", "disconnect",
        ])
        self._host = "127.0.0.1"
        self._port = 5790
        self._sock = None
        self._client_id = None
        self._connected = False
        self._reader_thread = None
        self._running = False

    def cmd_mavguard(self, args):
        if len(args) < 1:
            self._print_usage()
            return

        cmd = args[0]
        if cmd == "connect":
            addr = args[1] if len(args) > 1 else f"{self._host}:{self._port}"
            self._do_connect(addr)
        elif cmd == "disconnect":
            self._do_disconnect()
        elif cmd == "status":
            self._send_op("status")
        elif cmd == "claim":
            self._send_op("claim")
        elif cmd == "release":
            self._send_op("release")
        elif cmd == "request":
            self._send_op("request")
        elif cmd == "force":
            pri = int(args[1]) if len(args) > 1 else 10
            self._send_json({"op": "force_claim", "priority": pri})
        else:
            self._print_usage()

    def _print_usage(self):
        self.say("Usage: mavguard <status|claim|release|request|force|connect|disconnect>")

    def _do_connect(self, addr):
        if self._connected:
            self.say("Already connected")
            return

        if ":" in addr:
            host, port = addr.rsplit(":", 1)
            self._host = host
            self._port = int(port)
        else:
            self._host = addr

        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.settimeout(5.0)
            self._sock.connect((self._host, self._port))
            self._sock.settimeout(None)
            self._connected = True
            self._running = True

            self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
            self._reader_thread.start()

            sysid = self.master.sysid if hasattr(self.master, 'sysid') else 255
            self._client_id = f"mavproxy-{sysid}"
            self._send_json({
                "op": "identify",
                "client_id": self._client_id,
                "name": f"MAVProxy (sys {sysid})",
            })
            self.say(f"Connected to mavguard at {self._host}:{self._port}")

        except OSError as e:
            self.say(f"Failed to connect: {e}")
            self._connected = False

    def _do_disconnect(self):
        self._running = False
        self._connected = False
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self.say("Disconnected from mavguard")

    def _send_op(self, op):
        if not self._connected:
            self.say("Not connected — run 'mavguard connect' first")
            return
        self._send_json({"op": op})

    def _send_json(self, msg):
        if not self._sock:
            return
        try:
            data = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
            self._sock.sendall(data)
        except OSError as e:
            self.say(f"Send failed: {e}")
            self._do_disconnect()

    def _reader_loop(self):
        buf = b""
        while self._running:
            try:
                data = self._sock.recv(4096)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        msg = json.loads(line.decode("utf-8"))
                        self._handle_response(msg)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
            except OSError:
                break

        if self._running:
            self.say("Mavguard connection lost")
            self._connected = False

    def _handle_response(self, msg):
        op = msg.get("op", "")

        if op == "ack":
            ref = msg.get("ref", "?")
            result = msg.get("result", "?")
            role = msg.get("role", "")
            extra = f" role={role}" if role else ""
            owner = msg.get("owner")
            if owner:
                extra += f" owner={owner}"
            self.say(f"mavguard {ref}: {result}{extra}")

        elif op == "notify":
            event = msg.get("event", "unknown")
            if event == "claimed":
                self.say(f">> MAVGUARD: {msg.get('owner')} claimed control")
            elif event == "released":
                self.say(f">> MAVGUARD: {msg.get('prev_owner')} released control")
            elif event == "force_claimed":
                self.say(f">> MAVGUARD: {msg.get('owner')} FORCE claimed (pri={msg.get('priority')})")
            elif event == "transfer_request":
                self.say(f">> MAVGUARD: {msg.get('requester')} requesting control — 'mavguard approve' or 'mavguard deny'")
            elif event == "transferred":
                self.say(f">> MAVGUARD: control transferred to {msg.get('owner')}")
            elif event == "owner_disconnecting":
                self.say(f">> MAVGUARD: owner disconnecting ({msg.get('timeout')}s timeout)")
            elif event == "denied":
                self.say(f">> MAVGUARD: denied — {msg.get('reason', '?')}")
            else:
                self.say(f">> MAVGUARD: {event}")

        elif op == "status":
            status = msg.get("status", "?")
            owner = msg.get("owner", "none")
            clients = msg.get("clients", {})
            stats = msg.get("stats", {})
            self.say(f"Status: {status} | Owner: {owner}")
            for cid, info in clients.items():
                if isinstance(info, dict):
                    self.say(f"  {cid}: role={info.get('role','?')} name={info.get('name','?')}")
                else:
                    self.say(f"  {cid}")
            self.say(f"  Forwarded: {stats.get('commands_forwarded',0)} | Denied: {stats.get('commands_denied',0)}")

    def say(self, text):
        self.console.writeln(text)

    def unload(self):
        self._do_disconnect()


def init(mpstate):
    return MavguardModule(mpstate)
