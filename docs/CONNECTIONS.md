# Connecting to vehicles

The same web UI works two ways, and it figures out which on its own by asking
the server it was loaded from (`GET /api/mode`).

| | Direct mode | Hub mode |
|---|---|---|
| Served by | a plain `mavguard` broker | `mavguard-hub` |
| Talks to | just that broker | any number of brokers |
| Needs infrastructure | none | a host to run the hub |
| Connections survive closing the tab | no | **yes** |
| Flight logging | no | **yes** |
| Works fully offline | yes | yes |

Direct mode is the field case: a laptop plugged into one aircraft, no network,
no hub, nothing to configure. Hub mode is the office case: several rigs on the
bench, switched between from one page.

---

## Direct mode

Nothing to set up. A broker with the WebSocket transport enabled serves the UI:

```toml
[clients]
transports = ["websocket"]

[clients.websocket]
bind = "0.0.0.0"
port = 5780
```

```bash
mavguard --config mavguard.toml
open http://localhost:5780/
```

The page connects to whoever served it, automatically. The host and port boxes
are the override, not the default — leave the port blank to use the protocol's
standard port, which is what you want behind a reverse proxy.

> **Why the port box can be blank.** On `https://example.com/` the port is 443
> and the browser reports `location.port` as an empty string. Treating that
> empty string as "unknown" is a real bug that shipped here once: the page fell
> back to `localhost:5780` and silently failed to connect on the deployed site.
> Empty means *default*, not *missing*.

---

## Hub mode

### The problem it solves

A browser cannot connect a secure page to an insecure address. A page loaded
from `https://mavguard.example.com` is forbidden from opening
`ws://192.0.2.61:5780` to a drone on the LAN — the browser blocks it
outright, no prompt, no override. Same rule that stops a bank page from
loading something unencrypted.

So "one URL, many drones" can't work by having the browser dial each drone.
Something has to sit in the middle:

```
                    you, on any device
                            │
                    https://mavguard.example.com
                            │  (one secure connection, always)
                    ┌───────▼────────┐
                    │  mavguard-hub  │  ← device roster
                    │                │  ← holds the links
                    │                │  ← writes the logs
                    └───┬────┬────┬──┘
            plain LAN   │    │    │
              ┌─────────┘    │    └─────────┐
        ┌─────▼─────┐  ┌─────▼─────┐  ┌─────▼─────┐
        │ Bench A   │  │ Bench B   │  │ New drone │
        │ mavguard  │  │ mavguard  │  │ mavguard  │
        └───────────┘  └───────────┘  └───────────┘
```

Your browser only ever talks to the hub. The hub does the dialing, on the LAN,
where plain TCP is fine. Adding a drone means typing its address into the
roster — no DNS entry, no subdomain, no reverse-proxy rule per aircraft.

### Running it

```bash
mavguard-hub --config hub.toml
open http://localhost:5800/
```

Devices are managed from the UI (**+ Add**). Each entry needs the host and the
two ports on that device's mavguard: its TCP client port (default 5760) and
its control channel (default 5790).

The roster shows, per device, link state, uptime, reconnect count, how many
browsers are watching, and live vehicle state (armed, mode, battery, sats).
Click one to watch it; the map, attitude indicator, telemetry, and ownership
controls all switch to that vehicle.

**Pause** stops the hub dialing a device without forgetting it — for a bench
rig that's powered down. **Log** downloads its flight log.

### Sessions outlive browsers

This is the part that matters for long-running tests. The hub holds each link
itself, so:

- Closing the tab, sleeping the laptop, or going home changes nothing.
- A device that drops is retried with backoff (1s, 2s, 5s, 10s, 20s, 30s, then
  every 60s), and the reconnect is logged with the size of the gap.
- Telemetry is decoded and logged whether or not anyone is watching.

A session with zero subscribers is still a live session. That's deliberate.

### Ownership still lives on the aircraft

The hub relays the control channel; it doesn't implement it. Claiming control
through the hub is byte-for-byte the same as claiming it directly on the
vehicle, and the vehicle's broker is what decides. The hub can't grant
authority it doesn't have, and a hub outage doesn't strand ownership.

---

## Attaching a vehicle the hub can't reach

Everything above assumes the hub can dial the device. That quietly assumes
every vehicle has an address the hub can route to — and a field kit doesn't.
A laptop holding a telemetry radio is on someone else's network, a hotspot,
or behind NAT. Nothing the hub does will reach it.

`mavguard-router` runs beside the vehicle and connects **outbound**, which is
the only direction available from an arbitrary network:

```
   RFD900x / SiK radio            someone else's wifi
   or USB to the FC                        │
          │                                │
   ┌──────▼───────────┐            ┌───────▼────────┐
   │ mavguard-router  │───────────►│  mavguard-hub  │
   │ (field laptop)   │  outbound  │                │
   └──────────────────┘    wss     └────────────────┘
```

```bash
pip install 'mavguard[router]'

mavguard-router --hub wss://mavguard.example.net \
                --name "Field quad" \
                --source serial:/dev/ttyUSB0@57600
```

Sources:

| Spec | For |
|---|---|
| `serial:/dev/ttyUSB0@57600` | a SiK/RFD900x radio, or USB to the flight controller |
| `udp:0.0.0.0:14550` (or just `udp`) | a radio or autopilot already emitting UDP |
| `tcp:host:5760` | SITL, or a `mavlink-router` already running |

The vehicle appears in the roster like any other device, and everything
downstream is identical — subscribers, telemetry decoding, flight log,
ownership, role gating. The router is a pipe: it never parses, so MAVLink v2
signatures survive it.

### What the registration path refuses

- **An agent can't take over a dialled device's entry** by registering a
  matching name. Otherwise anyone who could reach the hub could repoint
  "Bench A" at themselves.
- **A returning kit reclaims its own entry** via `--agent-id` (defaults to
  hostname + source), rather than accumulating `field-quad-2`,
  `field-quad-3` every time it reconnects.

### Authentication

`[agents] tokens` in `hub.toml` is a list of shared secrets a router must
present. **An empty list means any router that can reach the hub may register
a vehicle** — acceptable on a trusted LAN, not on anything exposed.

```toml
[agents]
tokens = ["a-long-random-string"]
remember = true      # keep the roster entry when the kit disconnects
```

### While the hub is away

The router keeps reading the vehicle and retries the hub with backoff. Its
outbound queue drops oldest-first: telemetry is only useful live, so a
stalled hub must not back up into the vehicle read path, nor flood the hub
with a stale backlog the moment the link returns.

---

## Flight logs

One JSONL file per device per UTC day, under
`<log.directory>/<device-id>/YYYY-MM-DD.jsonl`.

**Events** are written as they happen — the things you scroll to:

| kind | when |
|---|---|
| `link_up` / `link_down` / `link_error` | connection changes, with the reason |
| `armed` / `disarmed` | arm state changes |
| `mode_change` | with `from` and `to` |
| `gps_fix` | e.g. `3D` → `NO_FIX` |
| `battery` | each 10% step down |
| `statustext` | autopilot messages, deduplicated |

**Snapshots** sample position, altitude, and battery every
`log.snapshot_interval_s` (default 10s) — dense enough to plot a night, sparse
enough not to fill a disk.

```bash
# What happened overnight?
jq -r 'select(.kind != "snapshot") | "\(.t|todate) \(.kind) \(.text // .to // "")"' \
  /var/lib/mavguard-hub/logs/bench-a/2026-07-27.jsonl

# Battery curve
jq -r 'select(.kind=="snapshot") | [.t, .battery_pct] | @csv' \
  /var/lib/mavguard-hub/logs/bench-a/2026-07-27.jsonl
```

Or from the API:

```
GET /api/devices/{id}/log                      # today, as JSON
GET /api/devices/{id}/log?day=2026-07-26
GET /api/devices/{id}/log?kinds=armed,mode_change
GET /api/devices/{id}/log?format=jsonl         # raw file download
```

Logs older than `log.retention_days` (default 30) are pruned hourly.

---

## Offline and air-gapped use

Neither mode needs the internet. The UI has no external assets — no CDN fonts,
no map tiles, no analytics. The map is drawn on a canvas from telemetry alone.

For a field laptop:

```bash
mavguard-hub --bind 127.0.0.1 \
             --registry ~/.mavguard/devices.json \
             --log-dir  ~/.mavguard/logs
```

or skip the hub and use direct mode against the aircraft's own broker.

> **The hub does not authorize.** It relays; each vehicle's broker decides.
> With the broker on `security.tier = "oidc"`, a browser signs in against the
> identity provider and presents its token to the *vehicle*, which verifies
> the signature itself — so the hub cannot assert a role it wasn't given, and
> a compromised hub cannot grant authority. What the hub *can* do is add and
> remove devices, so put it behind an auth gate anyway and set
> `allow_device_edit = false` for a shared read-only view.

### Identity through the relay

A browser that names itself (`/device/<id>/mavlink?client_id=…`) gets a
dedicated connection to the device's WebSocket endpoint carrying that name.
That is what makes per-user roles work through the hub.

It matters because the alternative is silent: without it, every browser
arrives at the device on the hub's one shared socket, indistinguishable, and
the device attaches the default role to all of them. Under OIDC that denies
everyone — safe, but it looks like a broken product rather than a policy.

Devices therefore carry a `ws_port` (default 5780) alongside their TCP port.
Raw TCP can't do this: it gives a client no way to name itself. A browser
that doesn't name itself still shares the session, which is correct for a
read-only view and is logged as carrying no identity.

---

## Security notes

- **The hub relays, it doesn't authorize.** Role and ownership decisions
  happen on each vehicle's broker. Putting a hub in front does not weaken the
  two gates — but it also doesn't add a gate, so the hub itself must be
  protected.
- **Device CRUD is unauthenticated** when `allow_device_edit = true`. That
  means "add a device" is available to anyone who reaches the hub.
- **The registry is plaintext JSON.** It holds hostnames and ports, no
  credentials. Keep it that way — if a device ever needs a token, it belongs
  in a secret store, not the roster.
