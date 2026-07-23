# ArduPilot Integration — Future Work

Mavguard is currently a transparent proxy — ArduPilot has no awareness of it. These are integration points to revisit once the core broker is proven in the field.

## System ID rewriting

ArduPilot uses `SYSID_MYGCS` to identify "the" GCS for failsafe purposes. When ownership transfers between clients with different MAVLink system IDs, the FC sees a new sender and may not associate it with the failsafe GCS.

**Fix**: Mavguard could rewrite the source system ID on forwarded command packets to a consistent value (e.g. always present as sysid 255 to the FC, regardless of which client is the actual owner). This keeps ArduPilot's GCS failsafe working correctly across ownership transfers.

**Risk**: Breaks MAVLink signing if the FC has signing enabled (signature includes system ID). Only do this if signing is off, or re-sign after rewriting.

## GCS failsafe coordination

`FS_GCS_ENABLE` triggers RTL/land if the FC stops receiving GCS heartbeats. Currently mavguard forwards client heartbeats verbatim — if all clients disconnect, the FC correctly sees no heartbeats and triggers failsafe. This is the right behavior.

**Enhancement**: Mavguard could optionally send its own GCS-style heartbeat to the FC as a keepalive, decoupling "drone has connectivity to the broker" from "a human operator is connected." This would let the drone stay in mission while GCS clients reconnect. Only appropriate for autonomous missions, not manual flight.

**Config**: `[ardupilot] heartbeat_proxy = false` — when true, mavguard sends its own heartbeat to FC even when no clients are connected.

## Parameter awareness

Mavguard currently classifies messages by ID alone. It could read ArduPilot parameters to make smarter decisions:

- `SYSID_MYGCS` — know which sysid the FC expects for failsafe
- `SERIAL2_BAUD` — auto-detect baud rate for the companion computer serial port
- `FS_GCS_ENABLE` / `FS_GCS_TIMEOUT` — understand failsafe behavior to inform disconnect timeout defaults

**How**: On startup, send `PARAM_REQUEST_READ` for these params and cache the values. No writes.

## MAVLink signing

ArduPilot supports MAVLink v2 signing (shared secret, per-link). If signing is enabled on the FC↔companion-computer link, mavguard needs the signing key to:
1. Validate inbound frames from the FC
2. Sign outbound frames (forwarded commands, mavguard's own heartbeat)

**Config**: `[ardupilot] signing_key = "..."` — 32-byte hex key matching ArduPilot's `SIGNING_KEY`.

## Priority: what to build first

1. **System ID rewriting** — most impactful, prevents failsafe confusion during ownership transfer
2. **Heartbeat proxy** — enables autonomous mission continuity
3. **Parameter awareness** — convenience, not critical
4. **Signing support** — only needed if signing is enabled on the link
