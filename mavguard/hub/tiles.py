"""Caching tile proxy.

Best-effort imagery for the map. Two reasons the hub does this rather than
letting each browser fetch directly:

  - The tile provider sees the hub, not every operator's browser. Tile
    requests reveal roughly where an aircraft is, and a drone authority
    system should not scatter that across the internet more than it must.
  - Tiles fetched once stay on disk, so a site that was online at some point
    still has imagery when the link is gone. If it was never online and
    there's no cached tile, the map falls back to a grid — imagery is a
    convenience, not a dependency.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

# Only these layers may be proxied. Without a whitelist the endpoint is an
# open forward proxy that anyone who can reach the hub could point anywhere.
LAYERS: dict[str, str] = {
    "satellite": ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                  "World_Imagery/MapServer/tile/{z}/{y}/{x}"),
    "street": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
}

MAX_ZOOM = 22
USER_AGENT = "mavguard-hub/0.1 (+https://github.com/mavguard)"
_SAFE_LAYER = re.compile(r"^[a-z0-9_-]{1,32}$")


@dataclass
class TileConfig:
    enabled: bool = True
    cache_dir: str = "/var/lib/mavguard-hub/tiles"
    cache_max_mb: int = 512
    timeout_s: float = 10.0
    layers: dict[str, str] = field(default_factory=lambda: dict(LAYERS))


class TileCache:
    """Disk-backed tile store with a crude size cap."""

    def __init__(self, config: TileConfig):
        self._config = config
        self._root = Path(config.cache_dir)
        self._inflight: dict[str, asyncio.Future] = {}

    def path_for(self, layer: str, z: int, x: int, y: int) -> Path:
        return self._root / layer / str(z) / str(x) / f"{y}.png"

    def read(self, layer: str, z: int, x: int, y: int) -> bytes | None:
        path = self.path_for(layer, z, x, y)
        try:
            return path.read_bytes() if path.is_file() else None
        except OSError:
            return None

    def write(self, layer: str, z: int, x: int, y: int, data: bytes) -> None:
        path = self.path_for(layer, z, x, y)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError as e:
            log.debug("Tile cache write failed for %s: %s", path, e)

    def size_mb(self) -> float:
        if not self._root.exists():
            return 0.0
        total = sum(f.stat().st_size for f in self._root.rglob("*.png")
                    if f.is_file())
        return total / (1024 * 1024)

    def prune(self) -> int:
        """Drop the least-recently-used tiles once over the cap."""
        cap = self._config.cache_max_mb
        if cap <= 0 or not self._root.exists():
            return 0
        files = [(f.stat().st_atime, f.stat().st_size, f)
                 for f in self._root.rglob("*.png") if f.is_file()]
        total = sum(s for _, s, _ in files)
        limit = cap * 1024 * 1024
        if total <= limit:
            return 0

        removed = 0
        for _atime, size, f in sorted(files):
            try:
                f.unlink()
                total -= size
                removed += 1
            except OSError:
                continue
            if total <= limit * 0.9:      # trim below the cap, not just to it
                break
        log.info("Tile cache pruned %d tiles (now %.0f MB)", removed,
                 total / (1024 * 1024))
        return removed


def validate(layer: str, z: int, x: int, y: int,
             layers: dict[str, str]) -> str | None:
    """Return an error string, or None when the request is acceptable."""
    if not _SAFE_LAYER.match(layer) or layer not in layers:
        return "unknown layer"
    if not (0 <= z <= MAX_ZOOM):
        return "zoom out of range"
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        return "tile out of range"
    return None
