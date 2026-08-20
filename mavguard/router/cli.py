"""`mavguard-router` entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import socket
import sys
from pathlib import Path

from mavguard.router.router import Router, RouterConfig

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

log = logging.getLogger("mavguard-router")


def load_config(path: Path) -> RouterConfig:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    section = raw.get("router", raw)
    known = set(RouterConfig.__dataclass_fields__)
    return RouterConfig(**{k: v for k, v in section.items() if k in known})


def parse_camera(spec: str) -> dict:
    """Parse one --camera SPEC into a CameraSpec dict.

    Comma-separated key=value, because a camera has half a dozen knobs and
    six separate flags per camera on a field laptop is worse than one string.
    """
    out: dict = {}
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "copy":
            out["encode"] = False
            continue
        if "=" not in part:
            raise SystemExit(f"--camera: expected key=value, got {part!r}")
        key, _, value = part.partition("=")
        key, value = key.strip().lower(), value.strip()
        if key == "name":
            out["name"] = value
        elif key == "source":
            out["source"] = value
        elif key == "bitrate":
            out["bitrate_kbps"] = int(value)
        elif key == "fps":
            out["fps"] = int(value)
        elif key == "encoder":
            out["encoder"] = value
        elif key == "profile":
            out["profile"] = value
        elif key == "id":
            out["id"] = value
        elif key == "size":
            if "x" not in value:
                raise SystemExit(f"--camera size must be WxH, got {value!r}")
            w, _, h = value.partition("x")
            out["width"], out["height"] = int(w), int(h)
        else:
            raise SystemExit(f"--camera: unknown key {key!r}")
    if "name" not in out:
        raise SystemExit("--camera: name= is required")
    if "source" not in out:
        raise SystemExit("--camera: source= is required")
    return out


def main() -> None:
    p = argparse.ArgumentParser(
        prog="mavguard-router",
        description="Attach a locally-connected vehicle to a mavguard hub",
        epilog="Examples:\n"
               "  mavguard-router --hub wss://mavguard.example.net "
               "--name 'Field quad' --source serial:/dev/ttyUSB0@57600\n"
               "  mavguard-router --hub ws://10.0.0.1:5800 "
               "--name Bench --source udp:0.0.0.0:14550",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="TOML config file")
    p.add_argument("--hub", help="hub base URL, e.g. wss://mavguard.example.net")
    p.add_argument("--name", help="how this vehicle appears in the roster")
    p.add_argument("--source",
                   help="serial:/dev/ttyUSB0@57600 | udp:0.0.0.0:14550 | tcp:host:5760")
    p.add_argument("--token", help="shared secret, if the hub requires one")
    p.add_argument("--agent-id",
                   help="stable id so this kit reclaims its roster entry "
                        "(default: this machine's hostname)")
    p.add_argument("--notes", help="free text shown in the roster")
    p.add_argument("--camera", action="append", default=[], metavar="SPEC",
                   help="publish a camera, repeatable. "
                        "SPEC is name=<label>,source=<dev|url>[,bitrate=2000]"
                        "[,size=1280x720][,fps=30][,encoder=auto|v4l2m2m|nvmpi]"
                        "[,copy]  — 'copy' passes the camera's own H.264 "
                        "through untouched (lowest latency; only valid if the "
                        "camera already meets the encoding contract). "
                        "e.g. --camera name=Nose,source=/dev/video0,bitrate=2500")
    p.add_argument("--video-publish-url", dest="video_publish_url",
                   help="override where cameras publish (default: ask the hub)")
    p.add_argument("--broker-config", dest="broker_config",
                   help="mavguard config for the broker this router runs; "
                        "without it (or --trust-local) the link is "
                        "telemetry-only")
    p.add_argument("--trust-local", dest="trust_local", action="store_true",
                   help="treat anyone who reaches this router as a pilot. "
                        "For offline field use where physical proximity IS "
                        "the authorisation — wrong anywhere a network can "
                        "reach it")
    p.add_argument("--sim", action="store_true",
                   help="mark this vehicle as a simulator (SITL, bench, HITL)")
    p.add_argument("--insecure", action="store_true",
                   help="skip TLS verification (self-signed hub)")
    p.add_argument("--log-dir",
                   help="directory for on-aircraft JSONL flight logs "
                        "(default: /var/lib/mavguard-router/logs)")
    p.add_argument("--no-logging", dest="no_logging", action="store_true",
                   help="disable on-aircraft flight logging")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S")

    config = load_config(Path(args.config)) if args.config else RouterConfig()
    if args.hub:
        config.hub_url = args.hub
    if args.name:
        config.name = args.name
    if args.source:
        config.source = args.source
    if args.token:
        config.token = args.token
    if args.agent_id:
        config.agent_id = args.agent_id
    if args.notes:
        config.notes = args.notes
    if args.camera:
        config.cameras = [parse_camera(spec) for spec in args.camera]
    if args.video_publish_url:
        config.video_publish_url = args.video_publish_url
    if args.broker_config:
        config.broker_config = args.broker_config
    if args.trust_local:
        config.trust_local = True
    if args.sim:
        config.sim = True
    if args.insecure:
        config.verify_tls = False
    if args.log_dir:
        config.log_dir = args.log_dir
    if args.no_logging:
        config.log_enabled = False

    if not config.broker_config and not config.trust_local:
        log.warning("No --broker-config and no --trust-local: this router "
                    "enforces nothing, so the hub will keep the link "
                    "telemetry-only and no one will be able to command.")

    # A stable identity means a returning kit reclaims its own roster entry
    # instead of accumulating "field-quad-2", "field-quad-3", ...
    if not config.agent_id:
        config.agent_id = f"{socket.gethostname()}:{config.source}"
    if not config.name:
        config.name = socket.gethostname()

    asyncio.run(_run(config))


async def _run(config: RouterConfig) -> None:
    router = Router(config)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def _shutdown(name: str) -> None:
        log.info("Received %s, shutting down", name)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _shutdown, sig.name)
        except NotImplementedError:
            pass

    task = asyncio.create_task(router.run())
    await stop.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await router.stop()
    log.info("Stopped — %s", router.stats)


if __name__ == "__main__":
    main()
