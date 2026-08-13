"""Companion-side video: the encoder supervisor and camera declaration.

The supervisor's whole job is to fail safely. An encoder that dies, wedges,
or floods its stderr must not be able to touch the MAVLink path — that is
what keeps the aircraft controllable.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from mavguard.router.cli import parse_camera
from mavguard.router.video import ENCODER_BACKOFF, EncoderSupervisor, VideoManager
from mavguard.video import CameraSpec


# ── --camera parsing ─────────────────────────────────────────────


class TestParseCamera:
    def test_minimal(self):
        assert parse_camera("name=Nose,source=/dev/video0") == {
            "name": "Nose", "source": "/dev/video0"}

    def test_full(self):
        got = parse_camera(
            "name=Nose,source=/dev/video0,bitrate=2500,size=1920x1080,"
            "fps=25,encoder=nvmpi,profile=main")
        assert got == {"name": "Nose", "source": "/dev/video0",
                       "bitrate_kbps": 2500, "width": 1920, "height": 1080,
                       "fps": 25, "encoder": "nvmpi", "profile": "main"}

    def test_copy_flag_means_passthrough(self):
        got = parse_camera("name=Thermal,source=rtsp://x/y,copy")
        assert got["encode"] is False

    @pytest.mark.parametrize("spec,msg", [
        ("source=/dev/video0", "name="),
        ("name=Nose", "source="),
        ("name=Nose,source=/dev/video0,size=1080", "size must be WxH"),
        ("name=Nose,source=/dev/video0,wat=1", "unknown key"),
        ("name=Nose,source=/dev/video0,bogus", "expected key=value"),
    ])
    def test_bad_spec_is_rejected(self, spec, msg):
        with pytest.raises(SystemExit, match=msg):
            parse_camera(spec)


# ── publish destinations ─────────────────────────────────────────


class TestVideoManager:
    def test_destination_is_namespaced_per_device(self):
        cams = [CameraSpec(name="Nose", source="/dev/video0")]
        mgr = VideoManager(cams, "rtsp://ground:8554/", "field-quad")
        assert mgr.dest_for(cams[0]) == "rtsp://ground:8554/field-quad/nose"

    @pytest.mark.asyncio
    async def test_disabled_cameras_are_never_started(self):
        cams = [CameraSpec(name="A", source="/dev/video0", enabled=False)]
        mgr = VideoManager(cams, "rtsp://g:8554", "q")
        await mgr.start()
        try:
            assert mgr.status() == []
        finally:
            await mgr.stop()


# ── the supervisor ───────────────────────────────────────────────


def fake_cam(**kw) -> CameraSpec:
    base = {"name": "Nose", "source": "/dev/video0"}
    base.update(kw)
    return CameraSpec(**base)


class TestEncoderSupervisor:
    @pytest.mark.asyncio
    async def test_config_error_does_not_retry_forever(self, monkeypatch):
        """A bad encoder name will never start working. Retrying it is a
        busy-loop that burns CPU the aircraft needs elsewhere."""
        sup = EncoderSupervisor(fake_cam(encoder="magic"), "rtsp://g/q/n")
        await sup.start()
        await asyncio.sleep(0.2)
        assert "unknown encoder" in sup.status()["last_error"]
        assert sup.status()["restarts"] == 0
        await sup.stop()

    @pytest.mark.asyncio
    async def test_stop_is_prompt_and_leaves_no_process(self, monkeypatch):
        # A trivial long-running process stands in for ffmpeg.
        cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        monkeypatch.setattr("mavguard.router.video.ffmpeg_publish_command",
                            lambda cam, dest: cmd)
        sup = EncoderSupervisor(fake_cam(), "rtsp://g/q/n")
        await sup.start()
        await asyncio.sleep(0.3)
        assert sup.status()["publishing"] is True

        await asyncio.wait_for(sup.stop(), timeout=10)
        assert sup.status()["publishing"] is False

    @pytest.mark.asyncio
    async def test_a_dying_encoder_is_restarted(self, monkeypatch):
        cmd = [sys.executable, "-c", "raise SystemExit(1)"]
        monkeypatch.setattr("mavguard.router.video.ffmpeg_publish_command",
                            lambda cam, dest: cmd)
        monkeypatch.setattr("mavguard.router.video.ENCODER_BACKOFF", (0.05,))
        sup = EncoderSupervisor(fake_cam(), "rtsp://g/q/n")
        await sup.start()
        await asyncio.sleep(0.6)
        await sup.stop()
        assert sup.status()["restarts"] >= 2

    @pytest.mark.asyncio
    async def test_stderr_is_drained_so_a_chatty_encoder_cannot_hang(
            self, monkeypatch):
        """ffmpeg logs steadily; an undrained 64KB pipe buffer blocks the
        process forever with no error at all."""
        noisy = [sys.executable, "-c",
                 "import sys\n"
                 "for i in range(4000): sys.stderr.write('x' * 100 + '\\n')\n"
                 "sys.stderr.flush()\n"]
        monkeypatch.setattr("mavguard.router.video.ffmpeg_publish_command",
                            lambda cam, dest: noisy)
        sup = EncoderSupervisor(fake_cam(), "rtsp://g/q/n")
        await sup.start()
        # If stderr weren't drained this would still be blocked at 64KB.
        await asyncio.sleep(1.5)
        await sup.stop()
        assert sup.status()["restarts"] >= 1

    def test_backoff_ladder_is_bounded(self):
        assert ENCODER_BACKOFF[0] <= 2
        assert ENCODER_BACKOFF[-1] <= 60
        assert list(ENCODER_BACKOFF) == sorted(ENCODER_BACKOFF)


# ── router config ────────────────────────────────────────────────


class TestRouterCameraConfig:
    def test_bad_camera_stops_the_router_starting(self):
        from mavguard.router.router import Router, RouterConfig
        from mavguard.video import VideoConfigError

        cfg = RouterConfig(hub_url="ws://x", name="Q",
                           cameras=[{"name": "Nose", "source": "/dev/video0",
                                     "profile": "high"}])
        with pytest.raises(VideoConfigError):
            Router(cfg)

    def test_no_cameras_is_the_normal_case(self):
        from mavguard.router.router import Router, RouterConfig

        r = Router(RouterConfig(hub_url="ws://x", name="Q"))
        assert r._cameras == []
