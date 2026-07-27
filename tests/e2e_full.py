"""Full end-to-end exercise of a live mavguard deployment.

Drives a hub exactly the way the browser does — two sockets per device
(/mavlink?client_id=… and /control), identify with a token, then the whole
feature surface — across both device kinds:

  dial  — the hub opens the connection (a broker somewhere reachable)
  agent — a mavguard-router opened it (a vehicle the hub cannot reach)

Run inside the hub container:
    python3 e2e_full.py [--token-file /tmp/tok.txt] [--hub http://hub:5800]

Exits non-zero if anything fails, and prints a table of every check.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import struct
import sys

import aiohttp

# ── MAVLink ──────────────────────────────────────────────────────────

CRC = {0: 50, 1: 124, 11: 89, 20: 214, 21: 159, 22: 220, 23: 168, 24: 24,
       30: 39, 33: 104, 43: 132, 44: 221, 45: 232, 47: 153, 51: 196, 73: 38,
       74: 20, 76: 152, 77: 143, 253: 83}
_seq = [0]


def crc16(d: bytes) -> int:
    c = 0xFFFF
    for b in d:
        t = b ^ (c & 0xFF)
        t = (t ^ (t << 4)) & 0xFF
        c = ((c >> 8) ^ (t << 8) ^ (t << 3) ^ (t >> 4)) & 0xFFFF
    return c


def frame(mid: int, payload: bytes) -> bytes:
    h = struct.pack("<BBBBBBBBBB", 0xFD, len(payload), 0, 0, _seq[0], 255, 190,
                    mid & 0xFF, (mid >> 8) & 0xFF, (mid >> 16) & 0xFF)
    _seq[0] = (_seq[0] + 1) & 0xFF
    return h + payload + struct.pack("<H", crc16(h[1:] + payload
                                                 + bytes([CRC.get(mid, 0)])))


def parse(buf: bytes):
    i = 0
    while i < len(buf):
        if buf[i] != 0xFD:
            i += 1
            continue
        if i + 12 > len(buf):
            break
        n = buf[i + 1]
        if i + 12 + n > len(buf):
            break
        mid = buf[i + 7] | (buf[i + 8] << 8) | (buf[i + 9] << 16)
        yield mid, buf[i + 10:i + 10 + n]
        i += 12 + n


def command_long(cmd: int, *params) -> bytes:
    p = list(params) + [0.0] * (7 - len(params))
    return frame(76, struct.pack("<7f", *p) + struct.pack("<HBBB", cmd, 1, 1, 0))


# ── Result tracking ──────────────────────────────────────────────────

RESULTS: list[tuple[str, str, bool, str]] = []


def check(group: str, name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((group, name, bool(ok), detail))
    return bool(ok)


async def until(pred, timeout=8.0, interval=0.1):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if pred():
            return True
        await asyncio.sleep(interval)
    return False


async def read_json(ws, want_op=None, want_ref=None, timeout=10.0, tries=15):
    """The control channel interleaves acks with broadcast notifications, so
    read until the message we actually asked about turns up."""
    for _ in range(tries):
        m = await asyncio.wait_for(ws.receive_json(), timeout=timeout)
        if want_ref and m.get("ref") == want_ref:
            return m
        if want_op and m.get("op") == want_op and not want_ref:
            return m
        if not want_op and not want_ref:
            return m
    return None


class Vehicle:
    """One device, connected the way the browser connects."""

    def __init__(self, http, base, device_id, client_id, token=None):
        self.http = http
        self.base = f"{base}/device/{device_id}"
        self.device_id = device_id
        self.client_id = client_id
        self.token = token
        self.mav = None
        self.ctl = None
        self.rx = bytearray()
        self.state = {}
        self._pump = None

    async def open(self):
        self.mav = await self.http.ws_connect(
            f"{self.base}/mavlink?client_id={self.client_id}")
        self.ctl = await self.http.ws_connect(f"{self.base}/control")
        self._pump = asyncio.create_task(self._read_mav())

    async def close(self):
        if self._pump:
            self._pump.cancel()
        for w in (self.mav, self.ctl):
            if w and not w.closed:
                await w.close()

    async def _read_mav(self):
        try:
            async for msg in self.mav:
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue
                for mid, pl in parse(msg.data):
                    self._decode(mid, pl)
        except (asyncio.CancelledError, Exception):
            return

    def _decode(self, mid, pl):
        s = self.state
        if mid == 0 and len(pl) >= 9:
            s["armed"] = bool(pl[6] & 0x80)
            s["mode"] = struct.unpack_from("<I", pl, 0)[0]
            s["heartbeats"] = s.get("heartbeats", 0) + 1
        elif mid == 33 and len(pl) >= 28:
            s["lat"] = struct.unpack_from("<i", pl, 4)[0] / 1e7
            s["lon"] = struct.unpack_from("<i", pl, 8)[0] / 1e7
            s["alt"] = struct.unpack_from("<i", pl, 16)[0] / 1000
        elif mid == 77 and len(pl) >= 3:
            s.setdefault("acks", []).append(
                (struct.unpack_from("<H", pl, 0)[0], pl[2]))
        elif mid == 22 and len(pl) >= 25:
            s.setdefault("params", {})[
                pl[8:24].split(b"\x00")[0].decode()] = \
                struct.unpack_from("<f", pl, 0)[0]
        elif mid == 44 and len(pl) >= 2:
            s["mission_count"] = struct.unpack_from("<H", pl, 0)[0]
        elif mid == 51 and len(pl) >= 2:
            s.setdefault("mission_requests", []).append(
                struct.unpack_from("<H", pl, 0)[0])
        elif mid == 73 and len(pl) >= 37:
            s.setdefault("mission_items", []).append({
                "seq": struct.unpack_from("<H", pl, 28)[0],
                "cmd": struct.unpack_from("<H", pl, 30)[0],
                "lat": struct.unpack_from("<i", pl, 16)[0] / 1e7,
                "alt": struct.unpack_from("<f", pl, 24)[0]})
        elif mid == 47 and len(pl) >= 3:
            s["mission_ack"] = pl[2]

    async def ctl_send(self, op, **kw):
        await self.ctl.send_json({"op": op, **kw})

    async def identify(self, name="E2E"):
        msg = {"op": "identify", "client_id": self.client_id, "name": name}
        if self.token:
            msg["token"] = self.token
        await self.ctl.send_json(msg)
        return await read_json(self.ctl, want_ref="identify")

    async def last_ack(self, cmd, timeout=8.0):
        ok = await until(lambda: any(a[0] == cmd for a in
                                     self.state.get("acks", [])), timeout)
        if not ok:
            return None
        return [a for a in self.state["acks"] if a[0] == cmd][-1]


# ── The suite ────────────────────────────────────────────────────────


async def exercise(http, hub, dev, token, label):
    print(f"\n{'='*66}\n  {label}  ({dev})\n{'='*66}")
    g = label

    v = Vehicle(http, hub, dev, f"e2e-{dev}", token)
    await v.open()

    # 1. Telemetry
    got_hb = await until(lambda: v.state.get("heartbeats", 0) > 0, 12)
    check(g, "telemetry: heartbeats arrive", got_hb)
    check(g, "telemetry: position arrives",
          await until(lambda: "lat" in v.state, 12),
          f"lat={v.state.get('lat')}")

    # 2. Identity
    ack = await v.identify("E2E Operator")
    ok = bool(ack and ack.get("result") == "ok")
    role = (ack or {}).get("role")
    check(g, "identify accepted", ok, str(ack))
    check(g, "role is pilot", role == "pilot", f"role={role}")
    if not ok:
        await v.close()
        return v

    # 3. Ownership
    await v.ctl_send("claim")
    a = await read_json(v.ctl, want_ref="claim")
    claimed = bool(a and a.get("result") == "ok")
    check(g, "claim succeeds", claimed, str(a))
    check(g, "claim reports us as owner",
          bool(a and a.get("owner") == v.client_id),
          f"owner={(a or {}).get('owner')} expected={v.client_id}")

    await v.ctl_send("status")
    st = await read_json(v.ctl, want_op="status")
    check(g, "status reflects ownership",
          bool(st and st.get("owner") == v.client_id),
          f"status.owner={(st or {}).get('owner')}")
    check(g, "status lists us as a client",
          bool(st and v.client_id in (st.get("clients") or {})),
          f"clients={list((st or {}).get('clients') or {})}")

    # 4. Commands as owner
    v.state.pop("acks", None)
    await v.mav.send_bytes(command_long(400, 1))          # ARM
    ack400 = await v.last_ack(400, 10)
    check(g, "ARM acknowledged", ack400 is not None, str(ack400))
    check(g, "ARM accepted", bool(ack400 and ack400[1] == 0), str(ack400))
    check(g, "vehicle reports armed",
          await until(lambda: v.state.get("armed") is True, 10),
          f"armed={v.state.get('armed')}")

    v.state.pop("acks", None)
    await v.mav.send_bytes(command_long(176, 1, 5))       # DO_SET_MODE LOITER
    ack176 = await v.last_ack(176, 10)
    check(g, "mode change acknowledged", ack176 is not None, str(ack176))
    check(g, "vehicle in LOITER",
          await until(lambda: v.state.get("mode") == 5, 10),
          f"mode={v.state.get('mode')}")

    v.state.pop("acks", None)
    await v.mav.send_bytes(command_long(22, 0, 0, 0, 0, 0, 0, 40))  # TAKEOFF
    ack22 = await v.last_ack(22, 10)
    check(g, "TAKEOFF acknowledged", ack22 is not None, str(ack22))
    check(g, "TAKEOFF accepted", bool(ack22 and ack22[1] == 0), str(ack22))
    check(g, "vehicle climbs",
          await until(lambda: (v.state.get("alt") or 0) > 5, 25),
          f"alt={v.state.get('alt')}")

    # 5. A second client with no authority
    other = Vehicle(http, hub, dev, f"e2e-intruder-{dev}")   # no token
    await other.open()
    oack = await other.identify("Intruder")
    check(g, "unauthenticated identify refused",
          not (oack and oack.get("result") == "ok"), str(oack))

    await other.ctl_send("claim")
    oc = await read_json(other.ctl, want_ref="claim")
    check(g, "non-owner claim refused",
          not (oc and oc.get("result") == "ok"), str(oc))

    armed_before = v.state.get("armed")
    await other.mav.send_bytes(command_long(400, 0))          # try DISARM
    await asyncio.sleep(3)
    check(g, "non-owner command does not reach the vehicle",
          v.state.get("armed") == armed_before,
          f"armed {armed_before} -> {v.state.get('armed')}")
    await other.close()

    # 6. Missions
    v.state.pop("mission_requests", None)
    v.state.pop("mission_ack", None)
    PLAN = [(22, 334445000, -1175843000, 30.0),
            (16, 334455000, -1175833000, 50.0),
            (21, 334445000, -1175843000, 0.0)]
    await v.mav.send_bytes(frame(44, struct.pack("<HBBB", len(PLAN), 1, 1, 0)))
    sent = 0
    for _ in range(30):
        if not await until(lambda: len(v.state.get("mission_requests", [])) > sent, 3):
            break
        seq = v.state["mission_requests"][-1]
        if seq >= len(PLAN):
            break
        cmd, x, y, z = PLAN[seq]
        await v.mav.send_bytes(frame(73, struct.pack(
            "<ffffiifHHBBBBB", 0, 0, 0, 0, x, y, z, seq, cmd, 1, 1, 3,
            1 if seq == 0 else 0, 1)))
        sent += 1
        if v.state.get("mission_ack") is not None:
            break
    check(g, "mission upload requested every item", sent == len(PLAN),
          f"sent={sent}/{len(PLAN)}")
    check(g, "mission accepted",
          await until(lambda: v.state.get("mission_ack") == 0, 8),
          f"ack={v.state.get('mission_ack')}")

    v.state.pop("mission_items", None)
    v.state.pop("mission_count", None)
    await v.mav.send_bytes(frame(43, bytes([1, 1, 0])))
    check(g, "mission download reports the count",
          await until(lambda: v.state.get("mission_count") == len(PLAN), 8),
          f"count={v.state.get('mission_count')}")
    for seq in range(len(PLAN)):
        await v.mav.send_bytes(frame(51, struct.pack("<HBBB", seq, 1, 1, 0)))
    got_items = await until(
        lambda: len(v.state.get("mission_items", [])) >= len(PLAN), 8)
    check(g, "mission download returns every item", got_items,
          f"items={len(v.state.get('mission_items', []))}")
    if got_items:
        items = sorted(v.state["mission_items"], key=lambda i: i["seq"])
        check(g, "mission round-trips unchanged",
              [i["cmd"] for i in items] == [p[0] for p in PLAN],
              f"{[i['cmd'] for i in items]} vs {[p[0] for p in PLAN]}")

    # 7. Parameters
    v.state.pop("params", None)
    await v.mav.send_bytes(frame(21, bytes([1, 1])))
    check(g, "parameters download",
          await until(lambda: len(v.state.get("params", {})) >= 15, 12),
          f"got={len(v.state.get('params', {}))}")
    if v.state.get("params"):
        name = "RTL_ALT" if "RTL_ALT" in v.state["params"] else \
            next(iter(v.state["params"]))
        target = 1234.0
        payload = struct.pack("<fBB16sB", target, 1, 1, name.encode()[:16], 9)
        await v.mav.send_bytes(frame(23, payload))
        check(g, "parameter write echoes the stored value",
              await until(lambda: abs(v.state["params"].get(name, 0) - target)
                          < 0.01, 8),
              f"{name}={v.state['params'].get(name)}")

    # 8. Release
    await v.ctl_send("release")
    r = await read_json(v.ctl, want_ref="release")
    check(g, "release succeeds", bool(r and r.get("result") == "ok"), str(r))

    await v.ctl_send("status")
    st2 = await read_json(v.ctl, want_op="status")
    check(g, "status shows unowned after release",
          bool(st2 and st2.get("status") == "unowned"),
          f"status={(st2 or {}).get('status')}")

    await v.close()
    return v


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", default="http://hub:5800")
    ap.add_argument("--token-file", default="/tmp/tok.txt")
    args = ap.parse_args()

    try:
        token = open(args.token_file).read().strip()
    except OSError:
        token = None

    async with aiohttp.ClientSession() as http:
        async with http.get(f"{args.hub}/api/mode") as r:
            mode = await r.json()
        check("hub", "/api/mode reports hub", mode.get("mode") == "hub", str(mode))
        check("hub", "auth advertised",
              bool(mode.get("auth", {}).get("required")), str(mode.get("auth")))

        async with http.ws_connect(f"{args.hub}/hub") as ws:
            roster = await asyncio.wait_for(ws.receive_json(), timeout=10)
        devices = {d["id"]: d for d in roster["devices"]}
        check("hub", "roster has devices", bool(devices), str(list(devices)))
        for did, d in devices.items():
            check("hub", f"{did}: connected",
                  d["session"]["state"] == "connected", d["session"]["state"])
            check("hub", f"{did}: command relay allowed",
                  d["session"].get("command_relay") is True,
                  str(d["session"].get("command_relay")))

        async with http.get(f"{args.hub}/api/tiles/satellite/16/11362/26301") as r:
            body = await r.read()
        check("hub", "map tile served", r.status == 200 and len(body) > 1000,
              f"{r.status}, {len(body)}B, {r.headers.get('Content-Type')}")

        for did, d in devices.items():
            if d["session"]["state"] != "connected":
                continue
            label = f"{d['name']} [{d['attach']}]"
            try:
                await exercise(http, args.hub, did, token, label)
            except Exception as e:      # noqa: BLE001
                check(label, "suite completed", False,
                      f"{type(e).__name__}: {e}")

    # ── Report ───────────────────────────────────────────────────
    print(f"\n{'='*66}\n  RESULTS\n{'='*66}")
    groups: dict[str, list] = {}
    for grp, name, ok, detail in RESULTS:
        groups.setdefault(grp, []).append((name, ok, detail))

    failed = 0
    for grp, rows in groups.items():
        bad = sum(1 for _, ok, _ in rows if not ok)
        failed += bad
        print(f"\n{grp}  ({len(rows) - bad}/{len(rows)})")
        for name, ok, detail in rows:
            mark = "  ok  " if ok else " FAIL "
            line = f"  [{mark}] {name}"
            if not ok and detail:
                line += f"\n            → {detail[:150]}"
            print(line)

    total = len(RESULTS)
    print(f"\n{'='*66}")
    print(f"  {total - failed}/{total} passed"
          + (f", {failed} FAILED" if failed else ""))
    print("="*66)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
