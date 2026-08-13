"""The encoding contract, and the plumbing that carries it.

These tests exist because every failure in the video path is silent. A wrong
profile, a long GOP, a B-frame — none of them raise. They produce a stream
that publishes cleanly, reports healthy, and renders as a black rectangle in
a browser two hops away. So the contract gets asserted on directly.
"""

from __future__ import annotations

import pytest

from mavguard.video import (
    ALLOWED_PROFILES,
    CameraSpec,
    MAX_BITRATE_KBPS,
    MAX_KEYFRAME_INTERVAL_S,
    PIXEL_FORMAT,
    VideoConfigError,
    VideoPlan,
    contract_summary,
    ffmpeg_publish_command,
    ffmpeg_publish_shell,
    slug,
    video_plan_for,
)


def cam(**kw) -> CameraSpec:
    base = {"name": "Nose", "source": "/dev/video0"}
    base.update(kw)
    return CameraSpec(**base)


# ── the contract itself ──────────────────────────────────────────

def test_gop_is_bounded_by_time_not_frames():
    """A viewer sees nothing until the next IDR. At 60fps a frame-count GOP
    would double the wait; the bound has to be in seconds."""
    assert cam(fps=30).keyframe_interval == 60
    assert cam(fps=60).keyframe_interval == 120
    for fps in (1, 15, 24, 30, 50, 60):
        gop = cam(fps=fps).keyframe_interval
        assert gop / fps <= MAX_KEYFRAME_INTERVAL_S


def test_software_encoder_emits_no_b_frames():
    args = ffmpeg_publish_command(cam(), "rtsp://g/x/nose")
    assert "-bf" in args and args[args.index("-bf") + 1] == "0"
    assert "zerolatency" in args


def test_software_encoder_pins_gop_and_closes_it():
    args = ffmpeg_publish_command(cam(fps=30), "rtsp://g/x/nose")
    assert args[args.index("-g") + 1] == "60"
    assert args[args.index("-keyint_min") + 1] == "60"
    # Without this, a scene change inserts an unscheduled keyframe and the
    # bitrate spikes at exactly the wrong moment on a shared link.
    assert args[args.index("-sc_threshold") + 1] == "0"


def test_bitrate_is_constrained_not_merely_targeted():
    args = ffmpeg_publish_command(cam(bitrate_kbps=2000), "rtsp://g/x/n")
    assert args[args.index("-b:v") + 1] == "2000k"
    assert args[args.index("-maxrate") + 1] == "2000k"


def test_pixel_format_is_always_yuv420p():
    for enc in ("auto", "v4l2m2m", "nvmpi"):
        args = ffmpeg_publish_command(cam(encoder=enc), "rtsp://g/x/n")
        assert args[args.index("-pix_fmt") + 1] == PIXEL_FORMAT


def test_audio_is_always_stripped():
    assert "-an" in ffmpeg_publish_command(cam(), "rtsp://g/x/n")


def test_high_profile_is_refused():
    with pytest.raises(VideoConfigError, match="High profile|not one of"):
        cam(profile="high").validate()
    for p in ALLOWED_PROFILES:
        cam(profile=p).validate()


def test_contract_summary_matches_the_code():
    c = contract_summary()
    assert c["codec"] == "h264"
    assert c["b_frames"] is False
    assert c["audio"] is False
    assert c["pixel_format"] == PIXEL_FORMAT


# ── sources ──────────────────────────────────────────────────────

def test_rtsp_source_is_pulled_over_udp():
    """The camera hop may cross the lossy link. Dropped frames beat
    head-of-line blocking."""
    args = ffmpeg_publish_command(
        cam(source="rtsp://10.0.0.9:554/h264"), "rtsp://g/x/n")
    assert args[args.index("-rtsp_transport") + 1] == "udp"


def test_v4l2_source_gets_capture_geometry():
    args = ffmpeg_publish_command(cam(width=1920, height=1080, fps=25),
                                  "rtsp://g/x/n")
    assert args[args.index("-f") + 1] == "v4l2"
    assert args[args.index("-video_size") + 1] == "1920x1080"
    assert args[args.index("-framerate") + 1] == "25"


def test_passthrough_skips_the_encoder_entirely():
    args = ffmpeg_publish_command(
        cam(source="rtsp://10.0.0.9:554/h264", encode=False), "rtsp://g/x/n")
    assert args[args.index("-c:v") + 1] == "copy"
    assert "libx264" not in args


def test_unknown_encoder_fails_loudly():
    """Rather than silently falling back to software, which on a Pi means
    4fps and a hot SoC."""
    with pytest.raises(VideoConfigError, match="unknown encoder"):
        ffmpeg_publish_command(cam(encoder="magic"), "rtsp://g/x/n")


# ── validation ───────────────────────────────────────────────────

@pytest.mark.parametrize("kw", [
    {"name": ""},
    {"source": ""},
    {"bitrate_kbps": 50},
    {"bitrate_kbps": MAX_BITRATE_KBPS + 1},
    {"fps": 0},
    {"fps": 120},
    {"width": 0},
])
def test_bad_camera_is_rejected(kw):
    with pytest.raises(VideoConfigError):
        cam(**kw).validate()


def test_plan_rejects_duplicate_camera_ids():
    plan = VideoPlan("quad", [cam(name="Nose"), cam(name="nose")])
    with pytest.raises(VideoConfigError, match="duplicate camera id"):
        plan.validate()


def test_plan_rejects_oversubscribing_the_link():
    """MAVLink shares this link and loses first, so the ceiling is on the
    total, not per camera."""
    plan = VideoPlan("quad", [
        cam(name="A", bitrate_kbps=5000),
        cam(name="B", bitrate_kbps=5000),
    ])
    with pytest.raises(VideoConfigError, match="ceiling"):
        plan.validate()


def test_disabled_cameras_do_not_count_against_the_budget():
    plan = VideoPlan("quad", [
        cam(name="A", bitrate_kbps=5000),
        cam(name="B", bitrate_kbps=5000, enabled=False),
    ])
    plan.validate()


def test_paths_are_namespaced_per_vehicle():
    """Two aircraft may both have a camera called 'nose'."""
    a = VideoPlan("field-quad", [cam(name="Nose")])
    b = VideoPlan("bench-hex", [cam(name="Nose")])
    assert a.path_for(a.cameras[0]) == "field-quad/nose"
    assert b.path_for(b.cameras[0]) == "bench-hex/nose"
    assert a.path_for(a.cameras[0]) != b.path_for(b.cameras[0])


def test_slug_survives_awkward_names():
    assert slug("Nose Cam #2") == "nose-cam-2"
    assert slug("!!!") == "cam"


def test_video_plan_for_duck_types_on_device():
    class FakeDevice:
        id = "field-quad"
        cameras = [{"name": "Nose", "source": "/dev/video0"}]

    plan = video_plan_for(FakeDevice())
    assert plan.device_id == "field-quad"
    assert plan.cameras[0].id == "nose"
    plan.validate()


def test_shell_form_is_quoted():
    line = ffmpeg_publish_shell(cam(name="Nose"), "rtsp://g/x/n")
    assert line.startswith("ffmpeg ")
    assert "rtsp://g/x/n" in line


# ── registry integration ─────────────────────────────────────────

def test_device_rejects_a_camera_set_that_would_not_play(tmp_path):
    from mavguard.hub.registry import Device

    dev = Device(id="q", name="Q", host="", attach="agent",
                 cameras=[{"name": "Nose", "source": "/dev/video0",
                           "profile": "high"}])
    with pytest.raises(ValueError, match="High profile|not one of"):
        dev.validate()


def test_device_with_no_cameras_is_fine():
    from mavguard.hub.registry import Device

    Device(id="q", name="Q", host="", attach="agent").validate()


def test_rtp_payload_stays_under_the_remux_threshold():
    """MediaMTX re-packetises anything over 1440 bytes — observed live as
    'RTP packets are too big (1460 > 1440), remuxing them into smaller ones',
    which is per-frame CPU on every camera. On a mesh link an oversized packet
    that fragments also costs the whole frame if either half is lost."""
    from mavguard.video import RTP_PAYLOAD_SIZE

    assert RTP_PAYLOAD_SIZE < 1440
    args = ffmpeg_publish_command(cam(), "rtsp://g/x/n")
    assert args[args.index("-pkt_size") + 1] == str(RTP_PAYLOAD_SIZE)


def test_passthrough_also_gets_a_bounded_packet_size():
    args = ffmpeg_publish_command(
        cam(source="rtsp://x/y", encode=False), "rtsp://g/x/n")
    assert "-pkt_size" in args
