# Mavguard

**MAVLink authority broker — who commands the drone when multiple ground stations are connected.**

Normally every GCS on a MAVLink link can arm, fly, and reconfigure the aircraft. There is no built-in notion of authority. Mavguard sits between the flight controller and the ground stations and enforces one.

## How it works

Two gates on every inbound command:

1. **Role** (static) — pilot, payload-op, or observer. Derived from OIDC group membership or hub policy. Observers can never command; payload operators can only touch gimbal/camera.
2. **Ownership** (dynamic) — the vehicle starts unowned. A pilot claims it; after that, only the owner's commands reach the FC. Others may request a transfer, a safety pilot may force-claim at higher priority, and an owner who drops off the link auto-releases after a timeout.

Denied commands get a real `COMMAND_ACK(DENIED)` so an unmodified GCS shows a proper error. Telemetry always flows to everyone.

```
           Browser / GCS
                │
        ┌───────▼────────┐
        │  mavguard-hub  │   roster, logging, video signalling
        └───┬────┬────┬──┘
            │    │    │
      ┌─────▼┐ ┌▼────▼┐
      │broker│ │broker │     per-vehicle authority enforcement
      └──┬───┘ └──┬───┘
         │        │
      ┌──▼──┐  ┌──▼──┐
      │ FC  │  │ FC  │      flight controllers
      └─────┘  └─────┘
```

## Features

- **Two deployment modes** — direct (laptop → one aircraft, zero config) and hub (one URL → many aircraft, persistent sessions)
- **Web GCS** — telemetry, map, attitude indicator, flight deck (mode select, hold-to-arm, takeoff/land), mission upload/download, parameter editing, video (WebRTC/WHEP)
- **Steam Deck UI** (`/deck`) — full-screen landscape layout with Gamepad API: stick pan, D-pad zoom, button shortcuts, dual-trigger arm safety
- **Flight review** (`/flights`) — post-flight track viewer with channel-colored paths, timeline scrubber, synced readouts
- **OIDC auth** — authorization code + PKCE against any OpenID provider. Groups map to roles; the broker verifies JWT signatures itself
- **Hub policy push** — per-device default role, allowed pilots/payload-ops, managed from the web panel and pushed live to connected aircraft
- **Video** — multiple cameras per aircraft, companion-side encoding, MediaMTX sidecar for WebRTC. Hub proxies only the WHEP handshake
- **Flight logging** — JSONL append-only logs on both aircraft (router) and server (hub), plus optional InfluxDB write for Grafana dashboards
- **Built-in simulator** — fake FC with scripted telemetry patterns (hover/circle/survey/figure8), controllable from the UI. No hardware needed
- **ArduPilot SITL support** — full integration testing with real autopilot firmware
- **Deployable router** — `deploy.sh --router` installs on a companion computer (systemd, serial access, offline logging)
- **GCS integrations** — Mission Planner plugin (C#) and QGroundControl overlay (QML) for the ownership sideband

## Quick start

```bash
# Install
pip install -e '.[all,dev]'

# Run with the built-in simulator
python -m mavguard --config mavguard.sim.toml

# Open the UI
open http://localhost:5780

# Run tests
python -m pytest tests/ -q    # 543 tests
```

## Architecture

| Component | What it does | Entry point |
|-----------|-------------|-------------|
| **Broker** | Per-vehicle authority enforcement. Gates commands, relays telemetry. | `mavguard --config` |
| **Hub** | Multi-vehicle aggregator. Roster, logging, tile cache, video signalling. | `mavguard-hub --config` |
| **Router** | On-aircraft agent. Reads serial/UDP/TCP, connects outbound to hub. | `mavguard-router --config` |
| **Simulator** | In-process fake FC. Scripted telemetry, no deps. | Started from UI or `mavguard-sim` |

### Key paths

```
mavguard/
├── broker.py          # authority engine (two-gate model)
├── ownership.py       # claim/release/transfer/force/timeout state machine
├── filtering.py       # MAVLink → command group classifier
├── security/oidc.py   # JWT verification against any OIDC provider
├── hub/server.py      # aiohttp hub server + WebSocket relay
├── hub/registry.py    # device roster with policy fields
├── hub/telemetry.py   # MAVLink → structured telemetry decoder
├── router/router.py   # on-aircraft hub client + local broker
├── sim/fake_fc.py     # built-in simulator
├── ui/index.html      # main web GCS (vanilla JS, self-contained)
├── ui/deck.html       # Steam Deck optimized UI
├── ui/flights.html    # flight review / track viewer
└── video.py           # encoding contract + camera config
```

## Deployment

**Server (Docker):**
```bash
docker compose up -d --build    # hub + broker
```

**Companion computer (systemd):**
```bash
./deploy.sh user@companion --router --broker-config deploy/router-broker.toml
```

Needs Python 3.10+ on the target. Older Jetsons (Nano/TX1/TX2/Xavier on JetPack 4.x) are capped at Python 3.6 and can't run this natively — no workaround, it's the last OS NVIDIA ever shipped for those chips. For those, run the broker in Docker instead: `mavguard-docker.service` + `deploy/mavguard-companion.toml`, same auto-start/restart behavior, unaffected by the host's Python version. See [`docs/PLATFORMS.md`](docs/PLATFORMS.md) for the decision tree, setup steps, and a multi-arch build method for fleets spanning both cases. Validated end-to-end on a Jetson TX2.

**Configuration:** see `mavguard.toml` (broker), `hub.toml` (hub), `deploy/router.toml` (router), `deploy/mavguard-companion.toml` (broker via Docker, real serial FC). All are annotated.

## Gamepad controls (Steam Deck / XInput)

| Input | Action |
|-------|--------|
| Left stick | Pan map |
| D-pad ↕ | Zoom |
| D-pad ↔ | Cycle devices |
| A | Claim / release |
| B | Recenter on vehicle |
| X | Cycle flight mode |
| Y | RTL |
| LB / RB | Land / Takeoff |
| LT + RT (hold) | Arm / disarm |

## Docs

- [`docs/CONNECTIONS.md`](docs/CONNECTIONS.md) — direct vs hub mode, connection lifecycle
- [`docs/VIDEO.md`](docs/VIDEO.md) — video architecture, encoding contract, camera config
- [`docs/SIMULATION.md`](docs/SIMULATION.md) — built-in sim and ArduPilot SITL guide
- [`docs/PLATFORMS.md`](docs/PLATFORMS.md) — native vs. Docker deployment, the Python-version platform ceiling on older Jetsons, multi-arch build for fleets
- [`ARDUPILOT_INTEGRATION.md`](ARDUPILOT_INTEGRATION.md) — stream requests, dialect handling

## License 

MIT
