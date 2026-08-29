# ArduPilot Integration — Future Work

Mavguard is currently a transparent proxy — ArduPilot has no awareness of it. These are integration points to revisit once the core broker is proven in the field.

## Field findings: companion serial links (verified on Cube Orange + ArduCopter 4.6.3)

Hard-won facts from bringing up a real broker↔FC serial link (Jetson TX2 ↔ Cube Orange SERIAL4/GPS2 via a MAX3232 RS-232 level shifter):

- **`SERIALn_BAUD` changes only take effect on a full power cycle of the FC** — not on a MAVLink-commanded reboot (`MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN`). The param reads back changed while the wire keeps running at the old rate, which is maximally misleading. Cut power completely and reapply.
- **USB keeps the FC alive through "power cycles."** A Cube on bench USB never actually loses power when the vehicle supply is pulled — uptime carries straight through, and pending baud changes silently don't apply. Unplug USB too.
- **RS-232 level shifters cap the usable baud.** MAX3232-class parts are rated 120–250 kbps. At 921600 the link *looks* alive — bytes flow, framing is mostly clean — but ~96% of packets fail CRC from mid-byte bit errors. 57600 and 115200 measured 0.00% frame errors on the same wiring. If a companion link is corrupt with good wiring, check the transceiver's rated speed before anything else.
- **Diagnose with a raw parser, not `cat`.** `timeout N cat /dev/tty… | wc -c` prints nothing on SIGTERM and reads at a stale termios rate — it reports dead links that are alive. Open the port at an explicit baud with pyserial and count CRC-valid MAVLink messages; kernel per-UART frame-error counters (`/proc/tty/driver/…`) split "wrong baud" from "bad signal."
- **One serial port, one process.** A leftover MAVProxy (or getty) holding the FC port steals bytes from the broker and drags the termios rate around — symptoms look like RF-grade corruption. Check `fuser /dev/tty…` before debugging anything electrical.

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
