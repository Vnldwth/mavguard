"""Video: what leaves the aircraft, and the shape it has to be in.

mavguard does not encode video and does not carry it. The companion computer
encodes; a MediaMTX sidecar on the ground carries it; the browser plays it.
What this module owns is the *contract* between those three — because every
painful failure in this path is an encoding decision made at the camera that
only shows up as a black rectangle in a browser two hops later.

Why the contract is this strict:

**H.264, no transcode.** WebRTC can forward H.264 to a browser byte-for-byte.
Anything else — H.265, VP9, 4:2:2 chroma — forces the ground box to decode and
re-encode every frame of every camera. That is CPU mavguard does not have and
latency a pilot cannot use. So H.264 is not a preference, it is the whole
reason the ground path is cheap.

**Short closed GOP.** A viewer cannot render anything until it receives an IDR
frame. On a clean network nobody notices a 10-second GOP; on a Silvus mesh
that drops a burst, every loss costs the viewer the remainder of the GOP as a
frozen or black frame. 1–2s keyframes are the difference between "flickers"
and "unusable".

**No B-frames.** They buy compression by reordering, and reordering is latency.
They also break the naive depacketizers in several WebRTC stacks.

**Constrained bitrate.** A Silvus link has a fixed budget shared with MAVLink.
VBR spikes on a scene change are precisely how you starve telemetry at the
worst moment — see `dscp` below, and `fc.stream_rate_hz` on the broker side.

Everything here is pure data and string-building: no I/O, so the router can
validate a camera before it ever opens a socket, and the tests can assert on
exact command lines.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass, field

# ── the contract ─────────────────────────────────────────────────

CODEC = "h264"
# Baseline is the widest-compatibility profile and costs little at the
# bitrates a drone link can afford. Main is accepted; High is not, because
# 8x8 transform support is uneven in hardware decoders on the viewing end.
ALLOWED_PROFILES = ("baseline", "constrained-baseline", "main")
MAX_LEVEL = 41                       # 4.1 — 1080p30 headroom, decodes anywhere
PIXEL_FORMAT = "yuv420p"             # WebRTC will not take 4:2:2 or 4:4:4
MAX_KEYFRAME_INTERVAL_S = 2.0
PACKETIZATION_MODE = 1               # non-interleaved, what browsers expect
# RTP payload ceiling. Below the 1440 MediaMTX enforces, with room for the
# tunnel/VPN overhead a field link usually has somewhere in it.
RTP_PAYLOAD_SIZE = 1200

# DSCP for video. AF31 sits below the class MAVLink uses, so a congested
# Silvus link sheds video before it sheds control. This is deliberate and
# should not be "optimised" upward.
VIDEO_DSCP = 26                      # AF31
MAVLINK_DSCP = 46                    # EF — for reference; set by the link, not here

# Sane bounds. Below the floor the picture is not worth the bandwidth; above
# the ceiling a single camera can eat a whole mesh link.
MIN_BITRATE_KBPS = 200
MAX_BITRATE_KBPS = 8000
DEFAULT_BITRATE_KBPS = 2000

_NAME_RE = re.compile(r"[^a-z0-9]+")


def slug(name: str) -> str:
    s = _NAME_RE.sub("-", name.strip().lower()).strip("-")
    return s or "cam"


class VideoConfigError(ValueError):
    """A camera that would produce an unplayable or link-hostile stream."""


@dataclass
class CameraSpec:
    """One camera on one aircraft.

    `source` is whatever the companion can capture from — a V4L2 node, a CSI
    sensor, an RTSP URL from a smart camera that encodes on its own. `encode`
    says whether the companion re-encodes it or passes it through untouched;
    a camera that already emits conformant H.264 should be passed through,
    since re-encoding it only adds latency and artifacts.
    """

    name: str
    source: str
    id: str = ""
    encode: bool = True
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS
    width: int = 1280
    height: int = 720
    fps: int = 30
    profile: str = "baseline"
    # Hardware encoder to prefer, if the companion has one. "auto" probes;
    # an explicit value fails loudly rather than silently falling back to
    # software, which on a Pi means 4 fps and a hot SoC.
    encoder: str = "auto"
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.id:
            self.id = slug(self.name)

    @property
    def keyframe_interval(self) -> int:
        """GOP length in frames, from the contract's time bound."""
        return max(1, int(self.fps * MAX_KEYFRAME_INTERVAL_S))

    def validate(self) -> None:
        if not self.name.strip():
            raise VideoConfigError("camera name is required")
        if not self.source.strip():
            raise VideoConfigError(f"camera {self.name!r}: source is required")
        if self.profile not in ALLOWED_PROFILES:
            raise VideoConfigError(
                f"camera {self.name!r}: profile {self.profile!r} is not one of "
                f"{', '.join(ALLOWED_PROFILES)} — High profile decodes unevenly "
                "in hardware on the viewing end")
        if not (MIN_BITRATE_KBPS <= self.bitrate_kbps <= MAX_BITRATE_KBPS):
            raise VideoConfigError(
                f"camera {self.name!r}: bitrate {self.bitrate_kbps} kbps is outside "
                f"{MIN_BITRATE_KBPS}-{MAX_BITRATE_KBPS} — one camera should not be "
                "able to consume the whole link")
        if not (1 <= self.fps <= 60):
            raise VideoConfigError(f"camera {self.name!r}: fps must be 1-60")
        if self.width <= 0 or self.height <= 0:
            raise VideoConfigError(f"camera {self.name!r}: bad frame size")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "CameraSpec":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class VideoPlan:
    """The cameras one vehicle publishes, and where they land on the ground.

    `path_prefix` namespaces a vehicle's cameras inside the shared MediaMTX
    so two aircraft can both have a camera called "nose" without colliding.
    """

    device_id: str
    cameras: list[CameraSpec] = field(default_factory=list)
    path_prefix: str = ""

    def __post_init__(self) -> None:
        if not self.path_prefix:
            self.path_prefix = slug(self.device_id)

    def path_for(self, cam: CameraSpec) -> str:
        return f"{self.path_prefix}/{cam.id}"

    def validate(self) -> None:
        seen: set[str] = set()
        for cam in self.cameras:
            cam.validate()
            if cam.id in seen:
                raise VideoConfigError(
                    f"duplicate camera id {cam.id!r} on {self.device_id} — "
                    "two cameras would publish to the same path and fight")
            seen.add(cam.id)
        total = sum(c.bitrate_kbps for c in self.cameras if c.enabled)
        if total > MAX_BITRATE_KBPS:
            raise VideoConfigError(
                f"{self.device_id}: enabled cameras total {total} kbps, over the "
                f"{MAX_BITRATE_KBPS} kbps ceiling. Disable one or lower bitrates — "
                "the link is shared with MAVLink and MAVLink loses first.")

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "path_prefix": self.path_prefix,
            "cameras": [c.to_dict() for c in self.cameras],
        }


# ── command generation ───────────────────────────────────────────

def _encoder_args(cam: CameraSpec) -> list[str]:
    """ffmpeg args for the chosen encoder, honouring the contract.

    Hardware encoders each spell the same three concepts differently, and
    getting one wrong yields a stream that looks fine locally and stutters
    over the air.
    """
    gop = str(cam.keyframe_interval)
    br = f"{cam.bitrate_kbps}k"

    if cam.encoder in ("auto", "software", "x264"):
        return [
            "-c:v", "libx264",
            "-profile:v", cam.profile.replace("constrained-baseline", "baseline"),
            "-preset", "ultrafast",
            "-tune", "zerolatency",     # implies no B-frames, no lookahead
            "-bf", "0",
            "-g", gop, "-keyint_min", gop,
            "-sc_threshold", "0",       # keep the GOP closed and predictable
            "-b:v", br, "-maxrate", br, "-bufsize", f"{cam.bitrate_kbps // 2}k",
            "-pix_fmt", PIXEL_FORMAT,
        ]
    if cam.encoder in ("v4l2m2m", "rpi", "pi"):
        # Raspberry Pi / generic V4L2 stateful encoder.
        return [
            "-c:v", "h264_v4l2m2m",
            "-b:v", br, "-maxrate", br, "-bufsize", f"{cam.bitrate_kbps // 2}k",
            "-g", gop,
            "-pix_fmt", PIXEL_FORMAT,
        ]
    if cam.encoder in ("nvmpi", "jetson", "nvenc"):
        return [
            "-c:v", "h264_nvenc",
            "-profile:v", cam.profile.replace("constrained-baseline", "baseline"),
            "-preset", "llhq",          # low-latency high-quality
            "-zerolatency", "1",
            "-bf", "0",
            "-g", gop,
            "-rc", "cbr",
            "-b:v", br, "-maxrate", br, "-bufsize", f"{cam.bitrate_kbps // 2}k",
            "-pix_fmt", PIXEL_FORMAT,
        ]
    raise VideoConfigError(
        f"camera {cam.name!r}: unknown encoder {cam.encoder!r} — use auto, "
        "v4l2m2m, or nvmpi")


def ffmpeg_publish_command(cam: CameraSpec, dest_url: str) -> list[str]:
    """Build the companion-side publish command for one camera.

    Push, not pull: the companion dials out to the ground, the same direction
    mavguard-router already takes for MAVLink and for the same reason — a
    field network behind NAT or CGNAT accepts no inbound connections. It also
    means one firewall story for both streams instead of two.
    """
    cam.validate()
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin"]

    src = cam.source
    if src.startswith(("rtsp://", "rtsps://")):
        # A camera that already encodes. Pull it over UDP: on a lossy mesh we
        # want dropped frames, not head-of-line blocking.
        cmd += ["-rtsp_transport", "udp", "-i", src]
    elif src.startswith(("http://", "https://", "udp://", "rtp://", "srt://")):
        cmd += ["-i", src]
    else:
        cmd += ["-f", "v4l2", "-framerate", str(cam.fps),
                "-video_size", f"{cam.width}x{cam.height}", "-i", src]

    if cam.encode:
        cmd += _encoder_args(cam)
    else:
        # Passthrough. Cheapest and lowest-latency path, and the right one for
        # a camera whose own encoder already meets the contract — but nothing
        # downstream can fix it if it doesn't, so this is a claim about the
        # camera, not a shortcut.
        cmd += ["-c:v", "copy"]

    cmd += ["-an"]                       # no audio: it is bandwidth nobody uses
    # Keep RTP payloads under the path MTU. Left alone, ffmpeg emits 1460-byte
    # packets and MediaMTX logs "RTP packets are too big (1460 > 1440),
    # remuxing them into smaller ones" — it re-packetises every frame of every
    # camera. Worse over a Silvus mesh, where an oversized packet that does
    # fragment costs the whole frame if either fragment is lost.
    cmd += ["-pkt_size", str(RTP_PAYLOAD_SIZE)]
    cmd += ["-f", "rtsp", "-rtsp_transport", "tcp", dest_url]
    return cmd


def ffmpeg_publish_shell(cam: CameraSpec, dest_url: str) -> str:
    """The same command as a copy-pasteable shell string."""
    return " ".join(shlex.quote(a) for a in ffmpeg_publish_command(cam, dest_url))


def video_plan_for(device) -> VideoPlan:
    """Build a VideoPlan from anything carrying `.id` and `.cameras`.

    Duck-typed on purpose: the hub's Device and the router's own config both
    satisfy it, and neither needs to import the other.
    """
    return VideoPlan(
        device_id=getattr(device, "id", "") or "device",
        cameras=[CameraSpec.from_dict(c) if isinstance(c, dict) else c
                 for c in getattr(device, "cameras", []) or []],
    )


def contract_summary() -> dict:
    """Machine-readable form of the contract, for the UI and for docs."""
    return {
        "codec": CODEC,
        "profiles": list(ALLOWED_PROFILES),
        "max_level": MAX_LEVEL / 10,
        "pixel_format": PIXEL_FORMAT,
        "max_keyframe_interval_s": MAX_KEYFRAME_INTERVAL_S,
        "b_frames": False,
        "rate_control": "constrained (CBR-like)",
        "packetization_mode": PACKETIZATION_MODE,
        "rtp_payload_size": RTP_PAYLOAD_SIZE,
        "dscp": VIDEO_DSCP,
        "audio": False,
        "bitrate_kbps": {"min": MIN_BITRATE_KBPS, "max": MAX_BITRATE_KBPS,
                         "default": DEFAULT_BITRATE_KBPS},
    }
