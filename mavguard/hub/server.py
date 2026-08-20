"""The hub: one address, many drones.

A browser loads the UI from here over a single (optionally TLS) connection and
never dials a drone directly — which it couldn't anyway, since browsers forbid
a secure page from opening an insecure WebSocket to a LAN address. The hub
does the dialing, on the LAN, where plain TCP is fine.

Endpoints:
    GET  /                        the web UI
    GET  /api/mode                what am I? (lets the UI pick hub vs direct)
    WS   /hub                     roster + live session status + device CRUD
    WS   /device/{id}/mavlink     raw MAVLink relay for one device
    WS   /device/{id}/control     JSON control relay for one device
    GET  /api/devices/{id}/log    log read-back (?day=YYYY-MM-DD&format=jsonl)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from dataclasses import dataclass, field
from pathlib import Path

from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

from mavguard.hub.flights import FlightStore
from mavguard.hub.influxdb import InfluxConfig, InfluxWriter
from mavguard.hub.logstore import LogConfig, LogStore
from mavguard.hub.registry import DeviceRegistry, slugify
from mavguard.hub.session import AgentSession, DeviceSession, LinkState
from mavguard.hub.video_proxy import VideoProxy
from mavguard.video import contract_summary, video_plan_for
from mavguard.hub.tiles import (
    USER_AGENT, TileCache, TileConfig, content_type_of,
    validate as validate_tile)

log = logging.getLogger(__name__)

UI_DIR = Path(__file__).resolve().parent.parent / "ui"

_DEVICE_FIELDS = (
    "name", "host", "port", "control_port", "transport", "enabled", "notes",
    "default_role", "claim_priority", "allowed_pilots", "allowed_payload_ops",
)


@dataclass
class AuthInfo:
    """What the UI needs to start a login against the identity provider.

    Nothing here is secret. The flow is PKCE with a public client, so there is
    no client secret to hold — which is the only shape that works in a browser.
    Leave `required` false for offline/field deployments that can't reach an
    identity provider at all.
    """

    required: bool = False
    issuer: str = ""
    client_id: str = ""
    scopes: list[str] = field(
        default_factory=lambda: ["openid", "profile", "email", "groups"])

    def to_dict(self) -> dict:
        if not self.required:
            return {"required": False}
        return {"required": True, "tier": "oidc", "issuer": self.issuer,
                "client_id": self.client_id, "scopes": self.scopes}


@dataclass
class VideoConfig:
    """Where the MediaMTX sidecar lives, and what the companions publish to.

    `publish_url` is handed to routers at registration so a companion does not
    need the ground topology baked into its own config — it asks the hub where
    to push and pushes there.
    """

    enabled: bool = False
    # Reachable from the hub process (compose service name, not localhost —
    # inside a container 127.0.0.1 is the container's own loopback).
    mediamtx_url: str = "http://mediamtx:8889"
    # Reachable from the aircraft's companion computer over the radio link.
    publish_url: str = "rtsp://mediamtx:8554"

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "publish_url": self.publish_url}


@dataclass
class HubConfig:
    bind: str = "0.0.0.0"
    port: int = 5800
    registry_file: str = "/var/lib/mavguard-hub/devices.json"
    status_interval_s: float = 2.0
    prune_interval_s: float = 3600.0
    # Off by default: the hub has no auth of its own and expects to sit behind
    # the reverse proxy / IdP gate. Turning this on exposes device CRUD to
    # anyone who can reach it.
    allow_device_edit: bool = True
    log: LogConfig = field(default_factory=LogConfig)
    auth: AuthInfo = field(default_factory=AuthInfo)
    tiles: TileConfig = field(default_factory=TileConfig)
    video: VideoConfig = field(default_factory=VideoConfig)
    influxdb: InfluxConfig = field(default_factory=InfluxConfig)
    # Shared secrets a mavguard-router must present to attach. Empty means
    # any router that can reach the hub may register a vehicle — acceptable
    # on a trusted LAN, not on anything exposed.
    agent_tokens: list[str] = field(default_factory=list)
    # Whether an agent's device entry survives it disconnecting. Keeping it
    # means the roster remembers a field kit between outings.
    remember_agents: bool = True


class Hub:
    def __init__(self, config: HubConfig):
        self._config = config
        self._registry = DeviceRegistry(config.registry_file)
        self._logs = LogStore(config.log)
        self._tiles = TileCache(config.tiles)
        self._influx = InfluxWriter(config.influxdb)
        self._flights = FlightStore(config.log.directory)
        self._http: ClientSession | None = None
        self._video = VideoProxy(config.video.mediamtx_url,
                                 lambda: self._ensure_http())
        self._sessions: dict[str, DeviceSession] = {}

        self._app = web.Application()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

        self._hub_clients: dict[str, web.WebSocketResponse] = {}
        self._counter = 0
        self._status_task: asyncio.Task | None = None
        self._prune_task: asyncio.Task | None = None

        self._setup_routes()

    def _setup_routes(self) -> None:
        self._app.router.add_get("/", self._serve_ui)
        self._app.router.add_get("/flights", self._serve_flights)
        self._app.router.add_get("/deck", self._serve_deck)
        self._app.router.add_get("/api/mode", self._api_mode)
        self._app.router.add_get("/auth/callback", self._serve_ui)
        self._app.router.add_post("/api/auth/token", self._api_auth_token)
        self._app.router.add_get("/api/devices/{device_id}/log", self._api_log)
        self._app.router.add_get("/api/flights", self._api_flights)
        self._app.router.add_get("/api/flights/{flight_id}", self._api_flight)
        self._app.router.add_get("/api/flights/{flight_id}/track", self._api_flight_track)
        self._app.router.add_get("/api/tiles/{layer}/{z}/{x}/{y}", self._api_tile)
        self._app.router.add_get("/api/devices/{device_id}/video", self._api_video)
        # WHEP is POST for the offer and DELETE to tear the session down.
        self._app.router.add_route("*", "/video/{path:.+}/whep", self._whep)
        self._app.router.add_get("/hub", self._ws_hub)
        self._app.router.add_get("/agent", self._ws_agent)
        self._app.router.add_get("/device/{device_id}/mavlink", self._ws_mavlink)
        self._app.router.add_get("/device/{device_id}/control", self._ws_control)
        if UI_DIR.is_dir():
            self._app.router.add_static("/ui", UI_DIR)

    # ── lifecycle ────────────────────────────────────────────────

    async def start(self) -> None:
        await self._influx.start()

        for device in self._registry.enabled():
            await self._ensure_session(device.id)

        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._config.bind,
                                 self._config.port)
        await self._site.start()

        self._status_task = asyncio.create_task(self._status_loop())
        self._prune_task = asyncio.create_task(self._prune_loop())
        log.info("Hub listening on http://%s:%d — %d device(s), %d session(s)",
                 self._config.bind, self._config.port,
                 len(self._registry), len(self._sessions))

    async def stop(self) -> None:
        for task in (self._status_task, self._prune_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._status_task = self._prune_task = None

        await asyncio.gather(*(s.stop() for s in self._sessions.values()),
                             return_exceptions=True)
        self._sessions.clear()

        for ws in list(self._hub_clients.values()):
            with contextlib.suppress(Exception):
                await ws.close()
        self._hub_clients.clear()

        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._http and not self._http.closed:
            await self._http.close()
        self._http = None
        await self._influx.stop()
        self._logs.close()
        log.info("Hub stopped")

    # ── sessions ─────────────────────────────────────────────────

    def _on_telemetry(self, device_id: str, kind: str, data: dict,
                      state: dict, now: float) -> None:
        """Called by every session on each decoded event and snapshot.
        Writes to InfluxDB and tracks flight sessions."""
        tracker = self._flights.for_device(device_id)
        flight_id = tracker.current_flight_id
        session = self._sessions.get(device_id)
        is_sim = session.sim if session else False

        if kind == "snapshot":
            tracker.on_snapshot(state, now)
            self._influx.write_telemetry(device_id, flight_id, state, now,
                                         sim=is_sim)
        else:
            completed = tracker.on_event(kind, data, state, now)
            self._influx.write_event(device_id, flight_id, kind, data, now,
                                     sim=is_sim)
            if kind == "armed":
                flight_id = tracker.current_flight_id
            if completed:
                self._influx.write_event(
                    device_id, completed.id, "flight_complete",
                    completed.to_dict(), now, sim=is_sim)

    async def _ensure_session(self, device_id: str) -> DeviceSession | None:
        device = self._registry.get(device_id)
        if device is None:
            return None
        if device.attach == "agent":
            # Nothing to dial: the agent brings its own connection, or the
            # device is simply offline until it comes back.
            return self._sessions.get(device_id)

        session = self._sessions.get(device_id)
        if session is None:
            session = DeviceSession(device, self._logs.for_device(device_id),
                                    on_change=self._broadcast_status_for,
                                    on_telemetry=self._on_telemetry)
            self._sessions[device_id] = session
        session.device = device
        if device.enabled and not session.running:
            await session.start()
        elif not device.enabled and session.running:
            await session.stop()
        return session

    async def _drop_session(self, device_id: str) -> None:
        session = self._sessions.pop(device_id, None)
        if session:
            await session.stop()
        self._logs.drop(device_id)

    # ── HTTP ─────────────────────────────────────────────────────

    async def _serve_ui(self, request: web.Request) -> web.StreamResponse:
        index = UI_DIR / "index.html"
        if not index.is_file():
            return web.Response(text="UI not found", status=404)
        resp = web.FileResponse(index)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def _serve_flights(self, request: web.Request) -> web.StreamResponse:
        page = UI_DIR / "flights.html"
        if not page.is_file():
            return web.Response(text="Flight review UI not found", status=404)
        resp = web.FileResponse(page)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def _serve_deck(self, request: web.Request) -> web.StreamResponse:
        page = UI_DIR / "deck.html"
        if not page.is_file():
            return web.Response(text="Deck UI not found", status=404)
        resp = web.FileResponse(page)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def _api_mode(self, request: web.Request) -> web.Response:
        """The UI hits this on load to decide whether to show the roster."""
        return web.json_response({
            "mode": "hub",
            "device_count": len(self._registry),
            "allow_device_edit": self._config.allow_device_edit,
            "auth": self._config.auth.to_dict(),
        })

    async def _api_auth_token(self, request: web.Request) -> web.Response:
        """Server-side OIDC token exchange — avoids browser CORS issues."""
        auth = self._config.auth
        if not auth.required or not auth.issuer:
            return web.json_response({"error": "auth not configured"}, status=400)

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid request"}, status=400)

        code = body.get("code", "")
        code_verifier = body.get("code_verifier", "")
        redirect_uri = body.get("redirect_uri", "")
        if not code or not code_verifier or not redirect_uri:
            return web.json_response({"error": "missing fields"}, status=400)

        http = self._ensure_http()
        issuer = auth.issuer.rstrip("/")
        try:
            disc_url = f"{issuer}/.well-known/openid-configuration"
            async with http.get(disc_url) as dr:
                if dr.status != 200:
                    return web.json_response(
                        {"error": f"discovery failed: {dr.status}"}, status=502)
                disc = await dr.json()

            token_url = disc["token_endpoint"]
            async with http.post(token_url, data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": auth.client_id,
                "code_verifier": code_verifier,
            }) as tr:
                result = await tr.json()
                if tr.status != 200:
                    log.warning("Token exchange failed: %s %s",
                                tr.status, result)
                    return web.json_response(result, status=tr.status)
                return web.json_response(result)

        except Exception as exc:
            log.exception("Token exchange error")
            return web.json_response(
                {"error": str(exc)}, status=502)

    async def _api_log(self, request: web.Request) -> web.StreamResponse:
        device_id = request.match_info["device_id"]
        if device_id not in self._registry:
            return web.json_response({"error": "unknown device"}, status=404)

        device_log = self._logs.for_device(device_id)
        day = request.query.get("day")
        fmt = request.query.get("format", "json")

        if fmt == "jsonl":
            path = device_log.raw_path(day)
            if not path.is_file():
                return web.json_response({"error": "no log for that day"},
                                         status=404)
            return web.FileResponse(path, headers={
                "Content-Disposition":
                    f'attachment; filename="{device_id}-{path.stem}.jsonl"'})

        kinds = request.query.get("kinds")
        records = device_log.read(
            day=day,
            kinds=set(kinds.split(",")) if kinds else None,
            limit=int(request.query.get("limit", 0)) or None,
        )
        return web.json_response({
            "device_id": device_id,
            "day": day,
            "days": device_log.days(),
            "records": records,
        })

    async def _api_flights(self, request: web.Request) -> web.Response:
        """List flights across all devices, newest first."""
        device_id = request.query.get("device")
        limit = int(request.query.get("limit", 50))
        if device_id:
            tracker = self._flights.for_device(device_id)
            flights = tracker.list_flights(limit=limit)
        else:
            flights = self._flights.all_flights(limit=limit)
        return web.json_response({"flights": flights})

    async def _api_flight(self, request: web.Request) -> web.Response:
        """Get metadata for one flight."""
        flight_id = request.match_info["flight_id"]
        for device in self._registry.all():
            tracker = self._flights.for_device(device.id)
            flight = tracker.get_flight(flight_id)
            if flight:
                return web.json_response({"flight": flight.to_dict()})
        return web.json_response({"error": "flight not found"}, status=404)

    async def _api_flight_track(self, request: web.Request) -> web.Response:
        """Get the GPS track for a flight from the JSONL log.

        Returns an array of {t, lat, lon, alt_agl, alt_msl, heading,
        groundspeed, roll, pitch, battery_pct, mode} points — the full
        snapshot stream for that flight's time window.
        """
        flight_id = request.match_info["flight_id"]
        flight = None
        for device in self._registry.all():
            tracker = self._flights.for_device(device.id)
            flight = tracker.get_flight(flight_id)
            if flight:
                break
        if not flight:
            return web.json_response({"error": "flight not found"}, status=404)

        device_log = self._logs.for_device(flight.device_id)
        records = device_log.read(day=flight.log_day,
                                  kinds={"snapshot"},
                                  limit=self._config.log.max_read_lines)

        track = []
        for rec in records:
            t = rec.get("t", 0)
            if t < flight.start_ts:
                continue
            if flight.end_ts and t > flight.end_ts:
                break
            if rec.get("lat") is None:
                continue
            track.append({
                "t": t,
                "lat": rec.get("lat"),
                "lon": rec.get("lon"),
                "alt_agl": rec.get("alt_agl"),
                "alt_msl": rec.get("alt_msl"),
                "heading": rec.get("heading"),
                "groundspeed": rec.get("groundspeed"),
                "climb": rec.get("climb"),
                "roll": rec.get("roll"),
                "pitch": rec.get("pitch"),
                "battery_pct": rec.get("battery_pct"),
                "mode": rec.get("mode"),
            })
        return web.json_response({
            "flight": flight.to_dict(),
            "track": track,
        })

    def _ensure_http(self) -> ClientSession:
        """One shared client session, created lazily inside the running loop.

        Built here rather than in __init__ because aiohttp binds a session to
        the loop that created it, and the hub is constructed before its loop
        is running.
        """
        if self._http is None or self._http.closed:
            self._http = ClientSession()
        return self._http

    async def _api_video(self, request: web.Request) -> web.StreamResponse:
        """What cameras a device has, and where the browser should fetch them.

        Viewing is deliberately not gated on ownership. Video follows the same
        rule as telemetry — everyone connected sees it — because the entire
        point of the authority model is to control what reaches the aircraft,
        not what the crew is allowed to look at. Only *commanding* a camera or
        gimbal would gate on the payload-op role.
        """
        device = self._registry.get(request.match_info["device_id"])
        if device is None:
            return web.json_response({"error": "unknown device"}, status=404)

        cfg = self._config.video
        if not cfg.enabled:
            return web.json_response({"enabled": False, "cameras": []})

        plan = video_plan_for(device)
        cameras = []
        for cam in plan.cameras:
            if not cam.enabled:
                continue
            path = plan.path_for(cam)
            cameras.append({
                "id": cam.id,
                "name": cam.name,
                "path": path,
                # Same-origin: the browser never learns the sidecar exists.
                "whep": f"/video/{path}/whep",
                "bitrate_kbps": cam.bitrate_kbps,
                "width": cam.width,
                "height": cam.height,
                "fps": cam.fps,
            })
        return web.json_response({
            "enabled": True,
            "device_id": device.id,
            "cameras": cameras,
            "contract": contract_summary(),
        })

    async def _whep(self, request: web.Request) -> web.StreamResponse:
        if not self._config.video.enabled:
            return web.json_response({"error": "video disabled"}, status=404)
        return await self._video.handle(request, request.match_info["path"])

    async def _api_tile(self, request: web.Request) -> web.StreamResponse:
        """Serve a map tile from cache, fetching it upstream if we can.

        Imagery is a convenience. A miss with no network is a 404 and the map
        draws a grid — it must never delay or break the telemetry view.
        """
        cfg = self._config.tiles
        if not cfg.enabled:
            return web.Response(status=404, text="tiles disabled")

        layer = request.match_info["layer"]
        try:
            z = int(request.match_info["z"])
            x = int(request.match_info["x"])
            y = int(request.match_info["y"])
        except ValueError:
            return web.Response(status=400, text="bad tile coordinates")

        # The whitelist is what stops this being an open forward proxy.
        err = validate_tile(layer, z, x, y, cfg.layers)
        if err:
            return web.Response(status=400, text=err)

        headers = {"Cache-Control": "public, max-age=604800"}

        cached = self._tiles.read(layer, z, x, y)
        if cached is not None:
            return web.Response(body=cached,
                                content_type=content_type_of(cached),
                                headers={**headers, "X-Tile-Cache": "hit"})

        url = cfg.layers[layer].format(z=z, x=x, y=y)
        try:
            async with ClientSession(
                    timeout=ClientTimeout(total=cfg.timeout_s)) as http:
                async with http.get(url, headers={"User-Agent": USER_AGENT}) as resp:
                    if resp.status != 200:
                        return web.Response(status=404, text="tile unavailable")
                    data = await resp.read()
        except (ClientError, OSError, asyncio.TimeoutError) as e:
            log.debug("Tile fetch failed %s: %s", url, e)
            return web.Response(status=404, text="tile unreachable")

        self._tiles.write(layer, z, x, y, data)
        return web.Response(body=data, content_type=content_type_of(data),
                            headers={**headers, "X-Tile-Cache": "miss"})

    # ── hub control channel ──────────────────────────────────────

    async def _ws_hub(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)

        self._counter += 1
        client_id = f"hub-{self._counter}"
        self._hub_clients[client_id] = ws
        log.info("Hub client connected: %s", client_id)

        await self._send(ws, self._roster_message())

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    request_msg = json.loads(msg.data)
                except json.JSONDecodeError:
                    await self._send(ws, {"op": "error",
                                          "reason": "malformed json"})
                    continue
                reply = await self._handle_hub_op(request_msg)
                if reply is not None:
                    await self._send(ws, reply)
        finally:
            self._hub_clients.pop(client_id, None)
            log.info("Hub client disconnected: %s", client_id)
        return ws

    async def _handle_hub_op(self, msg: dict) -> dict | None:
        op = msg.get("op")

        if op == "roster":
            return self._roster_message()

        if op == "add_device":
            if not self._config.allow_device_edit:
                return self._ack(op, "denied", "device editing is disabled")
            try:
                device = self._registry.add(**{
                    k: msg[k] for k in
                    _DEVICE_FIELDS if k in msg})
            except (ValueError, TypeError) as e:
                return self._ack(op, "error", str(e))
            await self._ensure_session(device.id)
            await self._broadcast_roster()
            return self._ack(op, "ok", device_id=device.id)

        if op == "update_device":
            if not self._config.allow_device_edit:
                return self._ack(op, "denied", "device editing is disabled")
            device_id = msg.get("device_id", "")
            try:
                old_device = self._registry.get(device_id)
                old_policy = old_device.policy() if old_device else {}
                self._registry.update(device_id, **{
                    k: msg[k] for k in
                    _DEVICE_FIELDS if k in msg})
            except KeyError:
                return self._ack(op, "error", "unknown device")
            except (ValueError, TypeError) as e:
                return self._ack(op, "error", str(e))
            # Push policy changes to connected agents live.
            device = self._registry.get(device_id)
            new_policy = device.policy() if device else {}
            if new_policy != old_policy:
                await self._push_policy(device_id, new_policy)
            # Reconnect so host/port edits take effect immediately.
            await self._drop_session(device_id)
            await self._ensure_session(device_id)
            await self._broadcast_roster()
            return self._ack(op, "ok", device_id=device_id)

        if op == "remove_device":
            if not self._config.allow_device_edit:
                return self._ack(op, "denied", "device editing is disabled")
            device_id = msg.get("device_id", "")
            try:
                self._registry.remove(device_id)
            except KeyError:
                return self._ack(op, "error", "unknown device")
            await self._drop_session(device_id)
            await self._broadcast_roster()
            return self._ack(op, "ok", device_id=device_id)

        if op in ("connect_device", "disconnect_device"):
            device_id = msg.get("device_id", "")
            if device_id not in self._registry:
                return self._ack(op, "error", "unknown device")
            self._registry.update(device_id, enabled=(op == "connect_device"))
            await self._ensure_session(device_id)
            await self._broadcast_roster()
            return self._ack(op, "ok", device_id=device_id)

        if op == "device_log":
            device_id = msg.get("device_id", "")
            if device_id not in self._registry:
                return self._ack(op, "error", "unknown device")
            device_log = self._logs.for_device(device_id)
            return {
                "op": "device_log",
                "device_id": device_id,
                "days": device_log.days(),
                "records": device_log.read(day=msg.get("day"),
                                           limit=msg.get("limit", 500)),
            }

        return self._ack(op or "?", "error", f"unknown op: {op}")

    async def _push_policy(self, device_id: str, policy: dict) -> None:
        """Push updated policy to a connected agent session."""
        session = self._sessions.get(device_id)
        if session is None or not hasattr(session, "send_text"):
            return
        await session.send_text({
            "op": "config_update", "policy": policy,
        })
        log.info("Pushed policy update to agent %s", device_id)

    @staticmethod
    def _ack(ref: str, result: str, reason: str = "", **extra) -> dict:
        out = {"op": "ack", "ref": ref, "result": result, **extra}
        if reason:
            out["reason"] = reason
        return out

    def _roster_message(self) -> dict:
        devices = []
        for device in self._registry.all():
            session = self._sessions.get(device.id)
            entry = {**device.to_dict()}
            if session is not None:
                entry["session"] = {**session.status(),
                                    "command_relay": self._may_command(session)}
            else:
                entry["session"] = {
                    "device_id": device.id,
                    "state": LinkState.IDLE.value,
                    "uptime_s": 0,
                    "subscribers": 0,
                    "vehicle": {},
                    "command_relay": False,
                }
            devices.append(entry)
        return {"op": "roster", "devices": devices,
                "allow_device_edit": self._config.allow_device_edit}

    async def _broadcast_roster(self) -> None:
        message = self._roster_message()
        await asyncio.gather(
            *(self._send(ws, message) for ws in list(self._hub_clients.values())),
            return_exceptions=True)

    async def _broadcast_status_for(self, device_id: str) -> None:
        await self._broadcast_roster()

    async def _status_loop(self) -> None:
        """Push the roster on a timer so uptime, battery, and staleness tick
        without every browser polling."""
        try:
            while True:
                await asyncio.sleep(self._config.status_interval_s)
                if self._hub_clients:
                    await self._broadcast_roster()
        except asyncio.CancelledError:
            pass

    async def _prune_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._config.prune_interval_s)
                self._logs.prune_all()
                if self._config.tiles.enabled:
                    self._tiles.prune()
        except asyncio.CancelledError:
            pass

    @staticmethod
    async def _send(ws: web.WebSocketResponse, msg: dict) -> None:
        if ws.closed:
            return
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await ws.send_json(msg)

    # ── agent attachment ─────────────────────────────────────────

    async def _ws_agent(self, request: web.Request) -> web.WebSocketResponse:
        """A mavguard-router attaching a vehicle it can see and we can't.

        The hub dials devices that have a reachable address. A laptop holding
        a radio at a field site has none — it is behind whatever network it is
        on — so the router connects outbound and hands us the stream. From
        here on the device behaves like any other in the roster.
        """
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        peer = request.remote or "unknown"

        try:
            first = await asyncio.wait_for(ws.receive(), timeout=15)
        except asyncio.TimeoutError:
            await ws.close(code=4008, message=b"no registration")
            return ws
        if first.type != WSMsgType.TEXT:
            await ws.close(code=4008, message=b"expected registration")
            return ws

        try:
            reg = json.loads(first.data)
        except json.JSONDecodeError:
            await ws.close(code=4008, message=b"malformed registration")
            return ws

        if self._config.agent_tokens and \
                reg.get("token") not in self._config.agent_tokens:
            log.warning("Agent from %s refused: bad token", peer)
            await self._send(ws, {"op": "error", "reason": "bad token"})
            await ws.close(code=4003, message=b"unauthorized")
            return ws

        name = (reg.get("name") or "").strip()
        if not name:
            await self._send(ws, {"op": "error", "reason": "name is required"})
            await ws.close(code=4008, message=b"name required")
            return ws

        # An agent that cannot enforce the gates gets a telemetry-only link.
        # The authority model lives in the broker, and there is no broker
        # behind a raw radio feed — relaying commands to one would hand every
        # viewer full control of the aircraft.
        caps = set(reg.get("capabilities") or [])
        has_authority = "authority" in caps

        device = self._register_agent_device(reg, name, peer)
        if device is None:
            await self._send(ws, {"op": "error", "reason": "device id in use"})
            await ws.close(code=4009, message=b"id in use")
            return ws

        async def send_upstream(data: bytes) -> bool:
            if ws.closed:
                return False
            with contextlib.suppress(ConnectionResetError, RuntimeError):
                await ws.send_bytes(data)
                return True
            return False

        async def send_text(msg: dict) -> bool:
            if ws.closed:
                return False
            with contextlib.suppress(ConnectionResetError, RuntimeError):
                await ws.send_json(msg)
                return True
            return False

        session = AgentSession(device, self._logs.for_device(device.id),
                               send=send_upstream, send_text=send_text,
                               on_change=self._broadcast_status_for,
                               on_telemetry=self._on_telemetry)
        session.has_authority = has_authority
        session.sim = bool(reg.get("sim", False))
        self._sessions[device.id] = session
        await session.start()
        if not has_authority:
            log.warning("Agent %s advertises no authority — link is "
                        "telemetry-only; commands will not be relayed",
                        device.id)
        reply = {"op": "registered", "device_id": device.id,
                 "command_relay": has_authority}
        policy = device.policy()
        if policy:
            reply["policy"] = policy
        if self._config.video.enabled:
            # The aircraft asks the ground where to publish rather than
            # carrying ground topology in its own config — so moving the
            # sidecar doesn't mean reflashing every companion computer.
            reply["video_publish_url"] = self._config.video.publish_url
        await self._send(ws, reply)
        await self._broadcast_roster()
        log.info("Agent %s attached from %s as %s", name, peer, device.id)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    if has_authority:
                        target, data = session.feed_framed(msg.data)
                        if target is not None:
                            await self._send_bytes_to_client(session, target, data)
                    else:
                        session.feed(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await self._on_agent_text(session, msg.data)
        except (ConnectionResetError, OSError):
            pass
        finally:
            await session.stop()
            self._sessions.pop(device.id, None)
            if not self._config.remember_agents:
                with contextlib.suppress(KeyError):
                    self._registry.remove(device.id)
                self._logs.drop(device.id)
            await self._broadcast_roster()
            log.info("Agent %s detached", device.id)
        return ws

    @staticmethod
    async def _send_bytes_to_client(session, client_id: str, data: bytes) -> None:
        ws = session.mav_clients.get(client_id)
        if ws is not None and not ws.closed:
            with contextlib.suppress(ConnectionResetError, RuntimeError):
                await ws.send_bytes(data)

    async def _on_agent_text(self, session, raw: str) -> None:
        """Control-protocol replies and notifications from the agent broker."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        if msg.get("op") != "control":
            return

        payload = msg.get("msg") or {}
        ctrl_id = msg.get("ctrl_id")
        if ctrl_id is None:
            # A notification for everyone watching this device.
            targets = list(session.control_clients.values())
        else:
            one = session.control_clients.get(ctrl_id)
            targets = [one] if one is not None else []

        for ws in targets:
            await self._send(ws, payload)

    def _register_agent_device(self, reg: dict, name: str, peer: str):
        """Create or reuse the roster entry for an attaching agent."""
        agent_id = (reg.get("agent_id") or "").strip()
        source = (reg.get("source") or "").strip() or f"agent@{peer}"
        # The companion is authoritative about its own cameras — it can see
        # what is plugged into it and the hub cannot. A camera set that fails
        # the encoding contract is dropped rather than refused: video is not
        # worth losing a vehicle's telemetry over.
        cameras = reg.get("cameras") or []
        if cameras:
            try:
                from mavguard.video import CameraSpec, VideoPlan
                VideoPlan(device_id=slugify(name),
                          cameras=[CameraSpec.from_dict(c) for c in cameras]).validate()
            except Exception as exc:
                log.warning("Agent %s sent unusable camera config, ignoring: %s",
                            name, exc)
                cameras = []

        # A returning field kit should reclaim its own entry, not accumulate
        # "field-quad-2", "field-quad-3" every time it reconnects.
        if agent_id:
            for dev in self._registry.all():
                if dev.agent_id == agent_id:
                    return self._registry.update(
                        dev.id, name=name, source=source, attach="agent",
                        cameras=cameras, enabled=True)

        existing = self._registry.get(slugify(name))
        if existing is not None:
            if existing.attach != "agent":
                return None            # don't hijack a dialled device's entry
            return self._registry.update(existing.id, name=name, source=source,
                                         agent_id=agent_id, cameras=cameras,
                                         enabled=True)

        return self._registry.add(name=name, host="", attach="agent",
                                  source=source, agent_id=agent_id,
                                  cameras=cameras,
                                  notes=reg.get("notes", ""))

    # ── per-device relays ────────────────────────────────────────

    async def _ws_mavlink(self, request: web.Request) -> web.WebSocketResponse:
        """Relay one browser's MAVLink stream to a device.

        When the browser names itself, give it a *dedicated* connection to the
        device's WebSocket endpoint carrying that name. Otherwise every
        browser would arrive at the device as the hub's single shared socket,
        indistinguishable from each other — so the device could not attach a
        per-user role and, under OIDC, would deny everyone's commands.

        Without a client_id we fall back to the shared session, which is fine
        for a read-only view.
        """
        device_id = request.match_info["device_id"]
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)

        device = self._registry.get(device_id)
        session = self._sessions.get(device_id)
        if device is None or session is None:
            await ws.close(code=4004, message=b"unknown device")
            return ws

        client_id = (request.query.get("client_id") or "").strip()

        if device.attach == "agent":
            await self._relay_via_agent(ws, session, client_id)
            return ws

        if client_id:
            if await self._relay_as_client(ws, device, client_id):
                return ws
            log.warning("Per-client relay to %s failed; falling back to the "
                        "shared session — commands will not carry identity",
                        device_id)

        await self._relay_shared(ws, device_id, session)
        return ws

    async def _relay_via_agent(self, ws, session, client_id: str) -> None:
        """Browser ↔ agent. Commands are tagged with the client so the
        router's broker can judge them; without a client id they cannot be
        judged, so the link is watch-only."""
        self._counter += 1
        sub_id = client_id or f"anon-{self._counter}"

        def forward(data: bytes) -> None:
            if not ws.closed:
                asyncio.create_task(self._safe_send_bytes(ws, data))

        session.subscribe(sub_id, forward)
        if client_id:
            session.mav_clients[client_id] = ws
            await session.send_text({"op": "client_open",
                                     "client_id": client_id})
        await self._broadcast_roster()

        try:
            async for msg in ws:
                if msg.type != WSMsgType.BINARY:
                    continue
                if not self._may_command(session) or not client_id:
                    continue
                await session.send_to_client(client_id, msg.data)
        finally:
            session.unsubscribe(sub_id)
            if client_id:
                session.mav_clients.pop(client_id, None)
                await session.send_text({"op": "client_close",
                                         "client_id": client_id})
            await self._broadcast_roster()

    @staticmethod
    def _may_command(session) -> bool:
        """Whether commands may be relayed to this device at all.

        A dialled device has a broker behind it that enforces the two gates.
        An agent only does if it says so — otherwise the far end is a bare
        radio feed with nothing to refuse a command.
        """
        return getattr(session, "has_authority", True)

    async def _relay_as_client(self, ws: web.WebSocketResponse, device,
                               client_id: str) -> bool:
        """Pipe the browser to its own connection on the device. Returns False
        if the device's WebSocket endpoint isn't reachable."""
        url = (f"http://{device.host}:{device.ws_port}/mavlink"
               f"?client_id={quote(client_id, safe='')}")
        http = ClientSession()
        try:
            upstream = await http.ws_connect(url, heartbeat=30)
        except (ClientError, OSError, asyncio.TimeoutError) as e:
            log.info("Device %s has no reachable WebSocket at :%d (%s)",
                     device.id, device.ws_port, e)
            await http.close()
            return False

        log.info("Client %s attached to %s as itself", client_id, device.id)
        await self._broadcast_roster()

        async def downstream() -> None:
            try:
                async for msg in upstream:
                    if msg.type == WSMsgType.BINARY and not ws.closed:
                        await ws.send_bytes(msg.data)
            except (ConnectionResetError, asyncio.CancelledError):
                pass

        pump = asyncio.create_task(downstream())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY and not upstream.closed:
                    await upstream.send_bytes(msg.data)
        except (ConnectionResetError, OSError):
            pass
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
            with contextlib.suppress(Exception):
                await upstream.close()
            await http.close()
            log.info("Client %s detached from %s", client_id, device.id)
            await self._broadcast_roster()
        return True

    async def _relay_shared(self, ws: web.WebSocketResponse, device_id: str,
                            session: DeviceSession) -> None:
        """Anonymous view: fan the shared session's stream out to this browser."""
        self._counter += 1
        sub_id = f"sub-{self._counter}"

        # The session calls this synchronously from inside the event loop, so
        # scheduling a task is safe and keeps the relay non-blocking.
        def forward(data: bytes) -> None:
            if not ws.closed:
                asyncio.create_task(self._safe_send_bytes(ws, data))

        session.subscribe(sub_id, forward)
        log.info("Subscriber %s attached to %s (shared, no identity)",
                 sub_id, device_id)
        await self._broadcast_roster()

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    if not self._may_command(session):
                        continue        # telemetry-only link
                    await session.send(msg.data)
        finally:
            session.unsubscribe(sub_id)
            log.info("Subscriber %s detached from %s", sub_id, device_id)
            await self._broadcast_roster()

    @staticmethod
    async def _safe_send_bytes(ws: web.WebSocketResponse, data: bytes) -> None:
        if ws.closed:
            return
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await ws.send_bytes(data)

    async def _control_via_agent(self, ws, device_id: str) -> None:
        """Ownership for an agent device is decided by the router's broker,
        out beside the aircraft. The hub carries the conversation; it does not
        take part in it."""
        session = self._sessions.get(device_id)
        if session is None or not getattr(session, "has_authority", False):
            await self._send(ws, {
                "op": "error",
                "reason": "this device has no authority broker — "
                          "the link is telemetry-only"})
            await ws.close(code=4005, message=b"no authority")
            return

        self._counter += 1
        ctrl_id = f"hubctl-{self._counter}"
        session.control_clients[ctrl_id] = ws
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(msg.data)
                except json.JSONDecodeError:
                    await self._send(ws, {"op": "error",
                                          "reason": "malformed json"})
                    continue
                await session.send_text({"op": "control", "ctrl_id": ctrl_id,
                                         "msg": payload})
        except (ConnectionResetError, OSError):
            pass
        finally:
            session.control_clients.pop(ctrl_id, None)

    async def _ws_control(self, request: web.Request) -> web.WebSocketResponse:
        """Relay the JSON control channel to the device's mavguard.

        Ownership lives on the device's broker, not here — the hub is a pipe
        so that claiming control through the hub is identical to claiming it
        directly.
        """
        device_id = request.match_info["device_id"]
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)

        device = self._registry.get(device_id)
        if device is None:
            await ws.close(code=4004, message=b"unknown device")
            return ws

        if device.attach == "agent":
            await self._control_via_agent(ws, device_id)
            return ws

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(device.host, device.control_port),
                timeout=10.0)
        except (OSError, asyncio.TimeoutError) as e:
            await self._send(ws, {"op": "error",
                                  "reason": f"control channel unreachable: {e}"})
            await ws.close(code=4005, message=b"control unreachable")
            return ws

        async def pump_device_to_browser() -> None:
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    with contextlib.suppress(json.JSONDecodeError):
                        await self._send(ws, json.loads(line))
            except (asyncio.CancelledError, ConnectionResetError):
                return

        pump = asyncio.create_task(pump_device_to_browser())
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                writer.write(msg.data.encode() + b"\n")
                await writer.drain()
        except (ConnectionResetError, OSError):
            pass
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        return ws
