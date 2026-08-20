"""`mavguard-hub` entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from mavguard.hub.influxdb import InfluxConfig
from mavguard.hub.logstore import LogConfig
from mavguard.hub.server import AuthInfo, Hub, HubConfig, VideoConfig
from mavguard.hub.tiles import TileConfig

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

log = logging.getLogger("mavguard-hub")


def load_hub_config(path: Path) -> HubConfig:
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    hub_raw = raw.get("hub", {})
    log_raw = raw.get("log", {})
    auth_raw = raw.get("auth", {})
    tiles_raw = raw.get("tiles", {})
    agents_raw = raw.get("agents", {})
    video_raw = raw.get("video", {})
    influx_raw = raw.get("influxdb", {})

    known = set(HubConfig.__dataclass_fields__) - {
        "log", "auth", "tiles", "video", "influxdb"}
    cfg = HubConfig(**{k: v for k, v in hub_raw.items() if k in known})
    if log_raw:
        log_known = set(LogConfig.__dataclass_fields__)
        cfg.log = LogConfig(**{k: v for k, v in log_raw.items() if k in log_known})
    if auth_raw:
        auth_known = set(AuthInfo.__dataclass_fields__)
        cfg.auth = AuthInfo(**{k: v for k, v in auth_raw.items() if k in auth_known})
    if tiles_raw:
        tile_known = set(TileConfig.__dataclass_fields__)
        cfg.tiles = TileConfig(**{k: v for k, v in tiles_raw.items()
                                  if k in tile_known})
    if video_raw:
        video_known = set(VideoConfig.__dataclass_fields__)
        cfg.video = VideoConfig(**{k: v for k, v in video_raw.items()
                                   if k in video_known})
    if influx_raw:
        influx_known = set(InfluxConfig.__dataclass_fields__)
        cfg.influxdb = InfluxConfig(**{k: v for k, v in influx_raw.items()
                                       if k in influx_known})
        if not cfg.influxdb.token:
            cfg.influxdb.token = os.environ.get("INFLUXDB_TOKEN", "")
    if agents_raw:
        if "tokens" in agents_raw:
            cfg.agent_tokens = list(agents_raw["tokens"])
        if "remember" in agents_raw:
            cfg.remember_agents = bool(agents_raw["remember"])
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mavguard-hub",
        description="Connection hub for multiple mavguard brokers")
    parser.add_argument("--config", default="/etc/mavguard/hub.toml",
                        help="TOML config file")
    parser.add_argument("--bind", help="override bind address")
    parser.add_argument("--port", type=int, help="override listen port")
    parser.add_argument("--registry", help="override device registry file")
    parser.add_argument("--log-dir", help="override log directory")
    parser.add_argument("--no-logging", action="store_true",
                        help="disable flight logging entirely")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S")

    config_path = Path(args.config)
    if config_path.is_file():
        config = load_hub_config(config_path)
        log.info("Loaded config from %s", config_path)
    else:
        config = HubConfig()
        log.warning("Config %s not found, using defaults", config_path)

    if args.bind:
        config.bind = args.bind
    if args.port:
        config.port = args.port
    if args.registry:
        config.registry_file = args.registry
    if args.log_dir:
        config.log.directory = args.log_dir
    if args.no_logging:
        config.log.enabled = False

    asyncio.run(_run(config))


async def _run(config: HubConfig) -> None:
    hub = Hub(config)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _shutdown(name: str) -> None:
        log.info("Received %s, shutting down", name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _shutdown, sig.name)
        except NotImplementedError:  # Windows
            pass

    await hub.start()
    try:
        await stop_event.wait()
    finally:
        await hub.stop()


if __name__ == "__main__":
    main()
