# Platform support: native vs. Docker

`deploy.sh` (native install) is the preferred path for a companion computer — no container runtime, simpler serial access, less overhead. It needs Python 3.10+ on the target. Not every board has that, and the gap isn't a version-pin inconvenience: it's a hard platform ceiling on some hardware. This doc covers when native works, when it doesn't, and how to run mavguard in Docker on the boards where it doesn't — validated end-to-end on a Jetson TX2.

## Why some boards can't just upgrade Python

Embedded Linux boards ship whatever Python version their vendor's last OS image included, and that OS image is often frozen permanently once the vendor stops updating it for that specific chip. Two boards that look similar can be years apart:

| Board | OS / L4T release | System Python | mavguard native? |
|---|---|---|---|
| Jetson Nano, TX1, TX2, Xavier NX/AGX (JetPack 4.x) | Ubuntu 18.04 (L4T R32.x) | **3.6.9** | **No** — hard ceiling, see below |
| Jetson Orin (JetPack 5.x) | Ubuntu 20.04 (L4T R35.x) | 3.8 | Yes |
| Jetson Orin (JetPack 6.x) | Ubuntu 22.04 (L4T R36.x) | 3.10 | Yes |
| Raspberry Pi OS Bullseye | Debian 11 | 3.9 | No |
| Raspberry Pi OS Bookworm | Debian 12 | 3.11 | Yes |

**The TX2 row is why this doc exists.** NVIDIA never released a JetPack 5 or 6 image for TX1/TX2/Nano/original Xavier — those SoCs are permanently capped at JetPack 4.x, which means permanently capped at Ubuntu 18.04, which means permanently capped at Python 3.6.9. This isn't a config choice on the device; it's the last OS that chip will ever officially run. `apt install python3.10` doesn't exist on that OS at all — Ubuntu 18.04's own archive only ships 3.6 as `python3`.

Building a newer Python from source alongside the system one is possible but a bad trade in practice: 30–60+ minutes to compile CPython on a weak Cortex-A57, and then every native-extension dependency (`cryptography`, `aiohttp`, `pymavlink`'s Cython bits) needs rebuilding against that custom interpreter too, since prebuilt wheels won't target a nonstandard local build. It also risks the system Python that `apt` and other OS tooling hardcode against. Confirmed directly on a TX2: even after brute-forcing an install past pip's own version gate, `mavguard/cli.py` fails on line 3 with `SyntaxError: future feature annotations is not defined` — `from __future__ import annotations` needs Python 3.7+, and that's likely just the first of several 3.10+ constructs in the codebase, not the only one.

## Decision tree

```
Is the target's `python3 --version` >= 3.10?
├── Yes → use deploy.sh (native). See main README "Deployment".
└── No  → use Docker. Rest of this doc.
```

Check with `ssh target 'python3 --version'` before assuming either way — don't guess from the board name alone; the same physical Jetson Xavier NX, for instance, could be running JetPack 4 or JetPack 5 depending on which image was flashed.

## Why Docker sidesteps this cleanly

The `Dockerfile` in this repo is built on `python:3.12-slim` — a base image published multi-arch (linux/amd64 and linux/arm64 both, from the same tag) by the upstream Python project. That completely decouples mavguard's Python version from whatever the host OS is frozen at: a TX2 stuck on system Python 3.6 runs a container with a genuine, unmodified Python 3.12 inside it, no host changes, no compiling. Confirmed by building this exact Dockerfile natively on a TX2 (aarch64, Docker 20.10.21) — it built clean, no changes needed, every dependency resolved as a real prebuilt arm64 wheel (`pymavlink`, `aiohttp`, `cryptography`, `pyjwt` — no source builds, unlike what native Python 3.6 install requires for some of these).

Because it's the same image regardless of target, one build serves every arm64 board in a mixed fleet — Jetsons on any JetPack version, Raspberry Pi 4/5, whatever else shows up later. Build once, run everywhere that's arm64; the monitor/server side already runs the identical image on amd64.

## Deploying the broker via Docker on a companion computer

1. **Get the source onto the target and build.** Building natively on-device (rather than cross-compiling via `buildx`+QEMU from another host) is simplest and avoids emulation overhead — a TX2 builds this image in well under two minutes:
   ```bash
   # from a checkout of this repo, on the target itself:
   docker build -t mavguard:latest .
   ```
   For a fleet, push the image to a registry instead of rebuilding per-device — see "Multi-arch registry build" below.

2. **Write the broker config.** Copy `deploy/mavguard-companion.toml` to `/etc/mavguard/mavguard.toml` on the target and edit `[fc]` for the real device path and baud rate (`/dev/ttyTHS2`, `/dev/ttyUSB0`, `/dev/ttyACM0` — whatever the FC link enumerates as) and `[security.oidc]` for your actual identity provider.

3. **Find the device's group GID.** `--device` in the next step grants the container cgroup-level access to the serial port, but not Unix permission to `open()` it — the container process still needs group membership matching the host file's owning group (typically `dialout`, serial ports are usually `root:dialout` mode `660`):
   ```bash
   getent group dialout   # note the numeric gid — commonly 20, not guaranteed
   ```

4. **Install and enable the systemd unit.** `mavguard-docker.service` wraps `docker run` with the same auto-start/restart-on-failure behavior as the native `mavguard.service`:
   ```bash
   sudo mkdir -p /etc/mavguard
   sudo cp deploy/mavguard-companion.toml /etc/mavguard/mavguard.toml   # then edit [fc], [security.oidc]
   sudo cp mavguard-docker.service /etc/systemd/system/mavguard.service
   # if dialout's gid isn't 20 on this host, edit the --group-add line first
   sudo systemctl daemon-reload
   sudo systemctl enable --now mavguard
   ```

5. **Register the device with the hub**, if you're running one. A standalone broker (as opposed to `mavguard-router`, which connects outbound) needs a roster entry so the hub knows to dial it — the hub's device CRUD lives on its `WS /hub` endpoint, not a plain REST route, so the simplest path is editing the registry file directly and restarting the hub to load it:
   ```bash
   docker exec mavguard-hub python3 -c "
   import json, time
   p = '/var/lib/mavguard-hub/devices.json'
   data = json.load(open(p))
   now = time.time()
   data['devices'].append({
       'id': 'my-device', 'name': 'My Device',
       'host': '<companion-ip>', 'port': 5760, 'control_port': 5790, 'ws_port': 5780,
       'transport': 'tcp', 'attach': 'dial', 'source': '', 'agent_id': '',
       'enabled': True, 'notes': '', 'cameras': [],
       'created_at': now, 'updated_at': now,
   })
   json.dump(data, open(p, 'w'), indent=2)
   "
   docker restart mavguard-hub
   ```
   Confirm it actually connected — check both ends, not just that the hub *accepted* the config:
   ```bash
   docker logs mavguard-hub | grep 'Session <id> connected'
   docker logs mavguard-broker | grep 'Client registered'
   ```

## Multi-arch registry build (for a fleet)

Building on every device works for one board; for several, build once via `buildx` and push a multi-arch manifest so each device just pulls:

```bash
docker buildx create --use   # once, if you don't already have a builder
docker buildx build --platform linux/amd64,linux/arm64 \
  -t <registry>/mavguard:latest --push .
```

On each companion computer, point `mavguard-docker.service`'s image name at `<registry>/mavguard:latest` and `docker pull` instead of building locally. `buildx` cross-compiles the arm64 layer via QEMU emulation from an amd64 host — considerably slower per-layer than a native arm64 build, but it only has to happen once centrally rather than once per device.

## Real gotchas hit standing this up (Jetson TX2, JetPack 4.6.4)

None of these are Docker- or mavguard-specific in the abstract, but all of them showed up in practice getting the broker running and are worth knowing about before they cost you an evening each:

- **`systemd-resolved` disabled ≠ no DNS ever.** It had been stopped and disabled on the target (cause unrelated to any of this — worth checking `systemctl is-active systemd-resolved` early if `pip`/`apt`/`docker` all report name-resolution failures with no obvious cause). Re-enabling it (`systemctl enable --now systemd-resolved`) fixed host-level resolution immediately.
- **Docker's own DNS is a separate problem from the host's.** Even with the host resolving names fine, a container's network namespace can't reach `127.0.0.53` — that address means the *container's own* loopback, not the host's stub resolver. If `docker build`/`docker run` report name resolution failures while the host itself resolves fine, the daemon needs explicit DNS servers in `/etc/docker/daemon.json`:
  ```json
  { "dns": ["<a real, reachable resolver on your network>"] }
  ```
  then `systemctl restart docker`.
- **Don't assume 8.8.8.8/1.1.1.1 are safe defaults on every network.** They failed a real TCP handshake test here — not a DNS quirk, a router-level policy forcing all DNS through a local filtering resolver and blocking DoH/DoT egress to well-known public resolvers specifically. A `curl`/raw-socket test to a *non-DNS-provider* IP (e.g. any ordinary CDN address) succeeding while `1.1.1.1`/`8.8.8.8` time out is the signature of this — point Docker at the network's actual working resolver instead of guessing a public one.
- **`--device` grants kernel access, not Unix permission.** A container's unprivileged user still needs group membership matching the host device file's owning group to actually open it — `--group-add <numeric-gid>`, not the group *name* (a name resolves against the container's own `/etc/group`, which won't have a matching entry).
- **Check what state directory the code actually expects, not just what the Dockerfile happens to create.** The image only created `/var/lib/mavguard-hub`; the broker (not the hub) separately wants `/var/lib/mavguard` for its audit log, matching the native `mavguard.service` unit's `StateDirectory=mavguard`. Missing it doesn't crash the broker, just silently drops audit logging (`Permission denied` warning, easy to miss in a wall of startup logs).

## See also

- [`../README.md`](../README.md) — "Deployment" for the native `deploy.sh` path
- [`CONNECTIONS.md`](CONNECTIONS.md) — direct vs. hub mode, `dial` vs. `agent` attach, device registry format
- [`../Dockerfile`](../Dockerfile), [`../mavguard-docker.service`](../mavguard-docker.service), [`../deploy/mavguard-companion.toml`](../deploy/mavguard-companion.toml) — the actual artifacts this doc describes
