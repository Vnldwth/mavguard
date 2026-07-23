"""CLI entry point for mavguard."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from mavguard import __version__
from mavguard.broker import Broker
from mavguard.config import MavguardConfig, load_config


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mavguard",
        description="MAVLink authority broker for companion computers",
    )
    parser.add_argument(
        "-c", "--config",
        type=Path,
        default=Path("mavguard.toml"),
        help="Path to config file (default: mavguard.toml)",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"mavguard {__version__}",
    )
    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.config.exists():
        config = load_config(args.config)
        logging.getLogger("mavguard").info("Loaded config from %s", args.config)
    else:
        config = MavguardConfig()
        logging.getLogger("mavguard").warning(
            "Config %s not found, using defaults", args.config
        )

    asyncio.run(_run(config))


async def _run(config: MavguardConfig) -> None:
    broker = Broker(config)

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _shutdown(signame: str) -> None:
        logging.getLogger("mavguard").info("Received %s, shutting down", signame)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _shutdown, sig.name)

    await broker.start()

    await stop_event.wait()
    await broker.stop()
