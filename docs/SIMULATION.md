# Simulating a vehicle

Mavguard ships two simulators because they answer different questions.

| | Built-in sim | ArduPilot SITL |
|---|---|---|
| **Answers** | Does the authority model work with many operators? | Does mavguard break real autopilot protocols? |
| Startup | instant | ~60 s first boot |
| Footprint | in-process, no deps | Docker image, ~1 GB |
| Telemetry | scripted patterns | real flight dynamics + EKF |
| Missions / params | ✗ | ✓ |
| Prearm / failsafe / RTL | arm gating only | ✓ |
| MAVLink v2 signing | ✗ | ✓ |

Use the built-in sim for the daily loop — demos, the web UI, multi-device
ownership testing. Use SITL before you fly anything real: it's the only one
that can catch a proxy bug that silently eats a `MISSION_ITEM_INT` or drops a
`PARAM_VALUE`, and those bugs don't show up until the vehicle is airborne.

---

## Built-in simulator

The broker hosts a fake flight controller in-process and dials it over
loopback. No vehicle, no SITL, no hardware.

```bash
mavguard --config mavguard.sim.toml
open http://localhost:5780/
```

Everything is live-controllable from the **Simulator** panel in the web UI's
right-hand column: start/stop, arm/disarm, flight pattern, speed, orbit size,
and battery level. The panel only appears when the broker actually has a
simulator, so production deployments never show it.

### Patterns

| Pattern | Shape | What it's good for |
|---|---|---|
| `hover` | station-keep with GPS drift | steady state; reading telemetry cards |
| `circle` | orbit home, banking into the turn | map trail, attitude indicator |
| `survey` | boustrophedon lawnmower | long runs, heading flips, mission-like motion |
| `figure8` | lemniscate | heading wrap through all four quadrants |

### Configuration

```toml
[sim]
enabled = true
auto_start = true            # bring it up with the broker
allow_remote_control = true  # let pilots drive it from the web UI
bind = "127.0.0.1"           # loopback only — see the warning below
port = 5762
lat = 33.9425
lon = -118.4081
alt = 50.0
pattern = "circle"
speed = 5.0
radius = 100.0
```

> **Keep `bind` on loopback.** The simulator has no authentication — it is
> mavguard's private flight controller, not a service. Binding it to
> `0.0.0.0` publishes an unauthenticated vehicle to your whole LAN, which
> any GCS on the network can arm. If you genuinely need a shared sim across
> hosts, run it standalone on a trusted segment (below) rather than opening
> the embedded one.

Setting `allow_remote_control = false` keeps the sim running but makes the
UI panel read-only — useful for a demo you don't want visitors reconfiguring.
Sim control is gated on the **pilot** role either way; observers and payload
operators can see the panel but not touch it.

### Standalone

The simulator also runs on its own, as a fake FC on a TCP port:

```bash
mavguard-sim --port 5762 --pattern survey --speed 8 --bind 0.0.0.0
# or: python -m mavguard.sim.fake_fc --pattern figure8 --armed
```

Then point any mavguard at it:

```toml
[fc]
transport = "tcp"
host = "192.0.2.50"
port = 5762
```

---

## Multi-device simulation

The interesting mavguard scenarios need more than one operator, and the
transports are all network transports, so the pieces can live anywhere that
can route to each other.

```
     ┌──────────────────────────────────────────────┐
     │  Host A — companion computer (or any Linux)  │
     │                                              │
     │   simulator :5762 ──► mavguard               │
     │   (in-process, loopback)  │                  │
     └───────────────────────────┼──────────────────┘
                                 │
              ┌──────────────────┼──────────────────┐
              │                  │                  │
        TCP :5760          UDP :14550         WS :5780
              │                  │                  │
     ┌────────▼───────┐ ┌────────▼───────┐ ┌────────▼────────┐
     │ Laptop         │ │ Tablet         │ │ Phone / browser │
     │ QGroundControl │ │ Mission Planner│ │ mavguard web UI │
     │ role: pilot    │ │ role: payload  │ │ role: observer  │
     └────────────────┘ └────────────────┘ └─────────────────┘
```

### 1. Pick the broker host

Any machine on the network — a Raspberry Pi, a spare VM, your laptop. It runs
the simulator *and* the broker. Bind the client transports to `0.0.0.0` so
other devices can reach them, but leave the sim on loopback:

```toml
[clients]
transports = ["tcp", "udp", "websocket"]

[clients.tcp]
bind = "0.0.0.0"
port = 5760

[clients.udp]
bind = "0.0.0.0"
port = 14550

[clients.websocket]
bind = "0.0.0.0"
port = 5780

[control]
bind = "0.0.0.0"
port = 5790

[sim]
enabled = true
auto_start = true
bind = "127.0.0.1"   # not 0.0.0.0
```

```bash
mavguard --config mavguard.sim.toml
```

### 2. Give each device a role

The whole point of the exercise is watching the two gates fire, so don't make
everyone a pilot. Under `minimal` security, roles come from the config:

```toml
[protocol]
default_role = "observer"

[roles]
pilots = ["tcp-192.0.2.30:*", "webui-alice"]
payload_ops = ["tcp-192.0.2.31:*"]
```

Under `oidc` security, roles come from Authentik group membership instead and
this block is ignored — which is what the deployed instance at
`mavguard.example.com` uses.

### 3. Connect the clients

| Client | How |
|---|---|
| QGroundControl | Application Settings → Comm Links → Add → TCP, host = broker IP, port 5760 |
| Mission Planner | connection dropdown → TCP → broker IP → 5760 |
| MAVProxy | `mavproxy.py --master=tcp:<broker>:5760` |
| Web UI | `http://<broker>:5780/` — host/port prefill from the URL |
| `mavlink-router` | `[UdpEndpoint] Address=<broker>` `Port=14550` |

Anything that isn't the web UI is *anonymous* until it also opens the JSON
control channel on `:5790` — it gets telemetry and can command only while the
vehicle is UNOWNED. That's deliberate: an unmodified GCS keeps working, it
just can't hold authority.

### 4. Watch the model work

With the sim armed and flying, the sequence worth reproducing:

1. **Everyone can command.** Vehicle is UNOWNED — any pilot's mode change
   reaches the sim. Confirm the mode actually changes on all screens.
2. **Alice claims.** Her Claim Control lands; the others see `OWNED` and a
   `MAVGUARD: Alice claimed control` STATUSTEXT in their GCS message pane.
3. **Bob is denied.** Bob sends a mode change; it never reaches the sim and
   QGC surfaces `COMMAND_ACK: DENIED`. The mode on Alice's screen doesn't move.
4. **Payload still flows.** The payload operator's gimbal commands work
   throughout — `payload_bypass_ownership = true` means payload never waits
   on ownership.
5. **Bob requests, Alice approves.** Control transfers; the badges swap.
6. **Alice's link drops.** Kill her client. After
   `ownership.disconnect_timeout_s` the vehicle auto-releases to UNOWNED,
   with a STATUSTEXT warning during the countdown.
7. **Safety pilot force-claims.** Force Claim at a higher priority takes
   control from a live owner — the escape hatch for when the person holding
   authority has stopped responding.

Each of those is a real failure mode from multi-operator flying, which is why
they're the acceptance test rather than "telemetry appears."

### Devices on different networks

Nothing above requires a flat LAN. On this homelab the broker sits behind
Pangolin, so remote devices reach the web UI at `mavguard.example.com`
through the Authentik SSO gate, and roles come from group membership rather
than IP. For raw TCP/UDP clients across networks, either use Tailscale (the
`192.0.2.0/24` subnet route makes broker IPs work unchanged) or add a
Pangolin raw-TCP resource per port.

---

## ArduPilot SITL

```bash
docker compose -f docker-compose.sitl.yml up -d
# wait for the healthcheck — first boot builds params and converges the EKF
docker compose -f docker-compose.sitl.yml logs -f sitl
```

SITL serves MAVLink on TCP 5760. Point a broker at it:

```toml
[fc]
transport = "tcp"
host = "localhost"   # or "sitl" from inside the compose network
port = 5760

[sim]
enabled = false      # SITL *is* the FC; two vehicles would collide on sysid 1
```

Or bring up both together:

```bash
docker compose -f docker-compose.sitl.yml --profile broker up -d
```

### The pre-flight checklist SITL exists for

These are the checks the built-in sim structurally cannot perform. Run them
against SITL before trusting mavguard with a real airframe:

- [ ] **Full param download** completes in QGC without stalling — proves the
      proxy doesn't drop frames under the sustained burst of ~1400
      `PARAM_VALUE` messages.
- [ ] **Param write** round-trips: set a value, reboot SITL, confirm it stuck.
- [ ] **Mission upload** of a 20+ waypoint plan succeeds, and **mission
      download** returns an identical plan.
- [ ] **Mission executes** — `AUTO` mode flies the uploaded waypoints.
- [ ] **Prearm failures surface.** Force a prearm failure and confirm the
      STATUSTEXT reaches the GCS rather than being swallowed.
- [ ] **RTL and geofence** trigger and complete.
- [ ] **A denied command still ACKs.** A non-owner's arm attempt gets
      `MAV_RESULT_DENIED` promptly — no silent drop, no GCS timeout spinner.
- [ ] **Ownership under load.** Claim and release while a mission upload is
      in flight; neither should corrupt the other.
- [ ] **MAVLink v2 signing** passes end-to-end if you enable it — mavguard
      forwards raw bytes precisely so signatures survive, and this is the
      test that proves it.

---

## Testing without either simulator

The unit suite covers the ownership state machine, command classification,
and the simulator itself with no I/O at all:

```bash
python -m pytest tests/ -q
```

For a virtual serial link (exercising `SerialFcTransport` rather than TCP):

```bash
socat -d -d pty,raw,echo=0 pty,raw,echo=0
# point [fc] at one pty, mavguard-sim or SITL at the other
```
