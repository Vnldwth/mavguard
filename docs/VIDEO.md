# Video

Multiple cameras per aircraft, encoded on the companion computer, carried over
mesh radio, watched in the same browser tab as the telemetry.

## Shape

```
camera ─┐
camera ─┼→ companion (ffmpeg, one per camera) ─→ mesh radio ─→ MediaMTX ─→ browser
camera ─┘         mavguard-router                   RTSP/TCP    (sidecar)    WebRTC
                        │                                          ▲
                        └──── MAVLink ────→ mavguard-hub ──────────┘
                                             (WHEP signalling only)
```

Three decisions carry most of the weight:

**The hub never touches a frame.** It relays MAVLink and holds authority state;
adding multi-megabit video to that event loop would add jitter to the one path
that must not jitter. MediaMTX is a Go server built for this. The hub carries
only the WHEP handshake — a couple of KB of SDP per viewer, once.

**The aircraft pushes; the browser pulls.** Both are outbound from the side
behind NAT, which is the only arrangement that survives a field network or a
mesh with no inbound route. It also means one firewall story for video and
MAVLink instead of two.

**Signalling goes through the hub anyway.** The page is HTTPS behind a reverse proxy;
a `fetch` to a plain-HTTP MediaMTX on the LAN is mixed content and the browser
refuses it. Proxying also puts video behind the existing IdP gate rather
than inventing a second one. Media itself still flows peer-to-peer.

**Viewing is not gated on ownership.** Video follows telemetry's rule — everyone
connected can watch. Ownership governs what reaches the aircraft. Only
*commanding* a camera or gimbal would gate on the payload-op role.

## The encoding contract

Everything in `mavguard/video.py`, enforced at config time. It is strict because
every violation is silent: the stream publishes cleanly, MediaMTX reports it
healthy, and the browser shows a black rectangle.

| Requirement | Why |
|---|---|
| **H.264**, baseline or main | WebRTC forwards H.264 untouched. H.265/VP9 force a decode+re-encode of every frame of every camera on the ground box. High profile decodes unevenly in hardware. |
| **yuv420p** | WebRTC will not take 4:2:2 or 4:4:4. |
| **Keyframe ≤ 2s**, closed GOP | A viewer renders nothing until the next IDR. Every packet loss costs the remainder of the GOP. |
| **No B-frames** | Reordering is latency, and several WebRTC depacketizers mishandle them. |
| **Constrained bitrate** (`maxrate` = `b:v`) | A VBR spike on a scene change is how you starve MAVLink at the worst moment. |
| **RTP payload ≤ 1200 B** | MediaMTX re-packetises anything over 1440. An oversized packet that fragments costs the whole frame if either half is lost. |
| **No audio** | Bandwidth nobody uses. |
| **DSCP AF31 (26)** | Below MAVLink's EF, so a congested link sheds video before it sheds control. |

Total enabled bitrate across a vehicle's cameras is capped at 8 Mbps. That cap
is on the *total*, not per camera, because the cameras share the link with
MAVLink and MAVLink loses first.

`ffmpeg_publish_command()` builds the command line from a `CameraSpec`, so what
runs is what the tests assert on. `contract_summary()` returns the whole thing
as JSON — the hub serves it at `/api/devices/{id}/video`.

## Running it

### Ground

MediaMTX is a compose sidecar. `deploy/hub.toml`:

```toml
[video]
enabled = true
mediamtx_url = "http://mediamtx:8889"     # service name — inside a container,
                                          # 127.0.0.1 is the container's own
publish_url = "rtsp://10.0.0.1:8554"      # what the aircraft pushes to
```

`8554` (ingest) and `8189/udp` (WebRTC media) are published. **8889 deliberately
is not** — browsers reach WebRTC through the hub, and publishing it would be a
second, ungated way in.

```bash
docker compose up -d --build
```

### Aircraft

The companion declares its own cameras — it can see what is plugged into it and
the hub cannot. One `--camera` per camera:

```bash
mavguard-router \
  --hub wss://mavguard.example.com \
  --name "Field quad" \
  --source serial:/dev/ttyUSB0@57600 \
  --camera name=Nose,source=/dev/video0,bitrate=2500,size=1280x720,fps=30 \
  --camera name=Thermal,source=/dev/video1,bitrate=800,size=640x480,fps=9 \
  --camera name=Gimbal,source=rtsp://10.0.1.50:554/stream,copy
```

`copy` is passthrough — no re-encode, lowest latency. Only valid if that camera
already meets the contract; nothing downstream can fix it if it doesn't.

`encoder=` picks the hardware encoder: `auto` (libx264), `v4l2m2m` (Pi),
`nvmpi` (Jetson). An unknown value fails loudly rather than silently falling
back to software, which on a Pi means 4 fps and a hot SoC.

The router does **not** need `--video-publish-url`: it asks the hub at
registration, so moving the sidecar doesn't mean reflashing every companion.

Encoders start only after the router attaches — a companion that can't reach the
ground shouldn't burn CPU encoding frames nobody can watch. Each is supervised
with the same backoff ladder as the MAVLink source, and its stderr is drained,
because an undrained 64 KB pipe buffer is a hang with no error at all.

### Mesh radio notes

- The radio doesn't encode. It's IP transport; the companion is the encoder.
- Set video DSCP below MAVLink's so QoS sheds the right thing first.
- Budget honestly. Three cameras at 2.5 Mbps on a link that also carries
  telemetry is how you discover the cap the hard way.
- `fc.stream_rate_hz` on the broker trims MAVLink's own rate if the link is
  genuinely tight — 4 Hz is the default and fits alongside video.

## Verified

Against the live deployment on the server, with a contract-compliant
publisher standing in for a companion:

- MediaMTX accepted the stream — `stream is available and online, 1 track (H264)`
- WHEP through the hub returned **201 with a 1055-byte SDP answer** carrying
  `H264/90000` and ICE candidates
- The session `Location` came back rewritten same-origin
  (`/video/monitor-sim/nose/whep/<uuid>`), so the browser's teardown `DELETE`
  routes back through the hub rather than at a MediaMTX it cannot reach
- A camera that isn't publishing returns a clean 404 with a readable reason,
  not a hang
- Cookies and `Authorization` are stripped before forwarding — MediaMTX has no
  use for the IdP session and should never see it

## Not done

- **The hub still has no authentication of its own** and `allow_device_edit =
  true`. Video inherits that: anyone past the reverse proxy gate can watch any camera.
- **`[agents] tokens` is still empty** — any router that reaches the hub can
  register a vehicle, and now also publish video paths under its name.
- No recording. Flight logs are the hub's job; video retention is a separate
  decision nobody has made.
- DSCP is documented and defaulted but not *set* by the encoder command — it
  needs marking at the companion's network stack or the radio's QoS config.
