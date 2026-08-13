"""Hub-side video: the metadata endpoint and the WHEP proxy.

The proxy is the piece that has to be right for the browser to see anything
at all, and its failure modes are all "returns 200 with something useless"
rather than an exception.
"""

from __future__ import annotations

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web

from mavguard.hub.logstore import LogConfig
from mavguard.hub.server import Hub, HubConfig, VideoConfig
from mavguard.hub.video_proxy import _SKIP_REQUEST_HEADERS, VideoProxy, _rewrite_location


@pytest.fixture
def video_hub_config(tmp_path, unused_tcp_port_factory):
    return HubConfig(
        bind="127.0.0.1",
        port=unused_tcp_port_factory(),
        registry_file=str(tmp_path / "devices.json"),
        status_interval_s=0.2,
        log=LogConfig(directory=str(tmp_path / "logs")),
        video=VideoConfig(enabled=True,
                          mediamtx_url="http://127.0.0.1:1",
                          publish_url="rtsp://ground:8554"),
    )


def base(cfg: HubConfig) -> str:
    return f"http://127.0.0.1:{cfg.port}"


@pytest_asyncio.fixture
async def fake_mediamtx(unused_tcp_port_factory):
    """A stand-in MediaMTX that answers WHEP the way the real one does."""
    seen: dict = {}

    async def whep(request):
        seen["method"] = request.method
        seen["path"] = request.path
        seen["body"] = await request.read()
        seen["headers"] = dict(request.headers)
        return web.Response(
            status=201, body=b"v=0\r\no=- answer\r\n",
            headers={"Content-Type": "application/sdp",
                     "Location": "http://mediamtx:8889/q/a/whep/session/abc"})

    app = web.Application()
    app.router.add_route("*", "/{path:.+}/whep", whep)
    port = unused_tcp_port_factory()
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        yield {"port": port, "seen": seen}
    finally:
        await runner.cleanup()


# ── the metadata endpoint ────────────────────────────────────────


class TestVideoEndpoint:
    @pytest.mark.asyncio
    async def test_lists_cameras(self, video_hub_config):
        hub = Hub(video_hub_config)
        hub._registry.add(name="Field quad", host="", attach="agent",
                          cameras=[{"name": "Nose", "source": "/dev/video0"},
                                   {"name": "Thermal", "source": "/dev/video1"}])
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                url = f"{base(video_hub_config)}/api/devices/field-quad/video"
                async with http.get(url) as resp:
                    assert resp.status == 200
                    body = await resp.json()
        finally:
            await hub.stop()

        assert body["enabled"] is True
        assert [c["id"] for c in body["cameras"]] == ["nose", "thermal"]
        assert body["contract"]["codec"] == "h264"

    @pytest.mark.asyncio
    async def test_whep_urls_are_same_origin(self, video_hub_config):
        """The browser must never learn the sidecar exists — an absolute URL
        to a plain-HTTP LAN box is mixed content and the browser refuses it."""
        hub = Hub(video_hub_config)
        hub._registry.add(name="Field quad", host="", attach="agent",
                          cameras=[{"name": "Nose", "source": "/dev/video0"}])
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                url = f"{base(video_hub_config)}/api/devices/field-quad/video"
                async with http.get(url) as resp:
                    body = await resp.json()
        finally:
            await hub.stop()

        whep = body["cameras"][0]["whep"]
        assert whep == "/video/field-quad/nose/whep"
        assert "mediamtx" not in whep and not whep.startswith("http")

    @pytest.mark.asyncio
    async def test_disabled_cameras_are_not_offered(self, video_hub_config):
        hub = Hub(video_hub_config)
        hub._registry.add(name="Q", host="", attach="agent",
                          cameras=[{"name": "A", "source": "/dev/video0"},
                                   {"name": "B", "source": "/dev/video1",
                                    "enabled": False}])
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(f"{base(video_hub_config)}"
                                    "/api/devices/q/video") as resp:
                    body = await resp.json()
        finally:
            await hub.stop()
        assert [c["id"] for c in body["cameras"]] == ["a"]

    @pytest.mark.asyncio
    async def test_unknown_device_is_404(self, video_hub_config):
        hub = Hub(video_hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(f"{base(video_hub_config)}"
                                    "/api/devices/nope/video") as resp:
                    assert resp.status == 404
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_video_off_reports_nothing_and_closes_the_proxy(
            self, video_hub_config):
        video_hub_config.video.enabled = False
        hub = Hub(video_hub_config)
        hub._registry.add(name="Q", host="", attach="agent",
                          cameras=[{"name": "A", "source": "/dev/video0"}])
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(f"{base(video_hub_config)}"
                                    "/api/devices/q/video") as resp:
                    assert await resp.json() == {"enabled": False, "cameras": []}
                # Video off must not leave the proxy open as a hole.
                async with http.post(f"{base(video_hub_config)}"
                                     "/video/q/a/whep", data=b"x") as resp:
                    assert resp.status == 404
        finally:
            await hub.stop()


# ── the WHEP proxy ───────────────────────────────────────────────


class TestWhepProxy:
    @pytest.mark.asyncio
    async def test_forwards_offer_and_returns_answer(
            self, video_hub_config, fake_mediamtx):
        video_hub_config.video.mediamtx_url = \
            f"http://127.0.0.1:{fake_mediamtx['port']}"
        hub = Hub(video_hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(
                        f"{base(video_hub_config)}/video/q/a/whep",
                        data=b"v=0\r\no=- offer\r\n",
                        headers={"Content-Type": "application/sdp"}) as resp:
                    assert resp.status == 201
                    assert b"answer" in await resp.read()
        finally:
            await hub.stop()

        assert fake_mediamtx["seen"]["body"] == b"v=0\r\no=- offer\r\n"
        assert fake_mediamtx["seen"]["path"] == "/q/a/whep"

    @pytest.mark.asyncio
    async def test_rewrites_the_session_location(
            self, video_hub_config, fake_mediamtx):
        """The browser's teardown DELETE has to come back through the hub —
        it cannot reach MediaMTX directly, which is the point of the proxy."""
        video_hub_config.video.mediamtx_url = \
            f"http://127.0.0.1:{fake_mediamtx['port']}"
        hub = Hub(video_hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(f"{base(video_hub_config)}/video/q/a/whep",
                                     data=b"offer") as resp:
                    loc = resp.headers["Location"]
        finally:
            await hub.stop()

        assert loc == "/video/q/a/whep/session/abc"
        assert "mediamtx" not in loc

    @pytest.mark.asyncio
    async def test_does_not_forward_the_hub_session_cookie(
            self, video_hub_config, fake_mediamtx):
        """MediaMTX has no use for the Authentik session and should never see
        it — proxying is not a reason to widen a credential's blast radius."""
        video_hub_config.video.mediamtx_url = \
            f"http://127.0.0.1:{fake_mediamtx['port']}"
        hub = Hub(video_hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                await http.post(f"{base(video_hub_config)}/video/q/a/whep",
                                data=b"offer",
                                headers={"Cookie": "session=secret",
                                         "Authorization": "Bearer secret"})
        finally:
            await hub.stop()

        lowered = {k.lower() for k in fake_mediamtx["seen"]["headers"]}
        assert "cookie" not in lowered
        assert "authorization" not in lowered

    @pytest.mark.asyncio
    async def test_dead_upstream_is_502_not_a_hang(self, video_hub_config):
        # mediamtx_url points at port 1, which refuses immediately.
        hub = Hub(video_hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(f"{base(video_hub_config)}/video/q/a/whep",
                                     data=b"offer") as resp:
                    assert resp.status == 502
        finally:
            await hub.stop()

    def test_skips_hop_by_hop_and_auth_headers(self):
        for h in ("cookie", "authorization", "host", "connection",
                  "content-length"):
            assert h in _SKIP_REQUEST_HEADERS

    def test_location_rewrite_handles_a_bare_url(self):
        assert _rewrite_location("http://x/y/whep", "q/a") == "/video/q/a/whep"

    def test_whep_url_construction(self):
        p = VideoProxy("http://mediamtx:8889/", lambda: None)
        assert p.whep_url("q/a") == "http://mediamtx:8889/q/a/whep"
        assert p.whep_url("/q/a/") == "http://mediamtx:8889/q/a/whep"


# ── router registration carries cameras ──────────────────────────


class TestAgentCameraRegistration:
    def test_drops_an_unusable_camera_set(self, video_hub_config):
        """Video must never cost a vehicle its telemetry, so a bad camera
        config is ignored rather than refusing the registration."""
        hub = Hub(video_hub_config)
        device = hub._register_agent_device(
            {"cameras": [{"name": "Nose", "source": "/dev/video0",
                          "profile": "high"}]},
            "Field quad", "10.0.0.5")
        assert device is not None
        assert device.cameras == []

    def test_keeps_a_good_camera_set(self, video_hub_config):
        hub = Hub(video_hub_config)
        device = hub._register_agent_device(
            {"cameras": [{"name": "Nose", "source": "/dev/video0"}]},
            "Field quad", "10.0.0.5")
        assert [c["name"] for c in device.cameras] == ["Nose"]

    def test_a_returning_agent_updates_its_cameras(self, video_hub_config):
        """A field kit that gains a camera between outings should not need
        the roster edited by hand."""
        hub = Hub(video_hub_config)
        hub._register_agent_device(
            {"agent_id": "kit-1",
             "cameras": [{"name": "Nose", "source": "/dev/video0"}]},
            "Field quad", "10.0.0.5")
        device = hub._register_agent_device(
            {"agent_id": "kit-1",
             "cameras": [{"name": "Nose", "source": "/dev/video0"},
                         {"name": "Thermal", "source": "/dev/video1"}]},
            "Field quad", "10.0.0.5")
        assert [c["name"] for c in device.cameras] == ["Nose", "Thermal"]
