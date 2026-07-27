"""Map tile proxy and cache.

Imagery is a convenience, never a dependency: a tile that can't be fetched
must produce a clean 404 and a grid, not a stalled map. And the endpoint is
whitelisted, because a proxy that forwards arbitrary URLs is an open relay
for anyone who can reach the hub.
"""

from __future__ import annotations

import pytest

from mavguard.hub.tiles import (
    LAYERS, MAX_ZOOM, TileCache, TileConfig, content_type_of, validate)

aiohttp = pytest.importorskip("aiohttp")


@pytest.fixture
def config(tmp_path):
    return TileConfig(cache_dir=str(tmp_path / "tiles"), cache_max_mb=1)


@pytest.fixture
def cache(config):
    return TileCache(config)


class TestValidation:
    def test_accepts_a_sane_request(self):
        assert validate("satellite", 10, 100, 200, LAYERS) is None

    def test_rejects_unknown_layer(self):
        assert validate("nope", 10, 1, 1, LAYERS) == "unknown layer"

    @pytest.mark.parametrize("layer", [
        "../../etc/passwd", "a/b", "sat;rm -rf", "", "A" * 40, "http://evil",
    ])
    def test_rejects_layer_injection(self, layer):
        """Without this the endpoint forwards wherever a caller points it."""
        assert validate(layer, 10, 1, 1, LAYERS) is not None

    @pytest.mark.parametrize("z", [-1, MAX_ZOOM + 1, 999])
    def test_rejects_bad_zoom(self, z):
        assert validate("satellite", z, 0, 0, LAYERS) == "zoom out of range"

    def test_rejects_tile_outside_the_grid(self):
        # At z=1 the grid is 2x2, so 5 is off the map.
        assert validate("satellite", 1, 5, 0, LAYERS) == "tile out of range"
        assert validate("satellite", 1, 0, 5, LAYERS) == "tile out of range"

    def test_accepts_grid_corners(self):
        assert validate("satellite", 2, 0, 0, LAYERS) is None
        assert validate("satellite", 2, 3, 3, LAYERS) is None

    def test_zero_zoom_has_exactly_one_tile(self):
        assert validate("satellite", 0, 0, 0, LAYERS) is None
        assert validate("satellite", 0, 1, 0, LAYERS) is not None


class TestCache:
    def test_miss_returns_none(self, cache):
        assert cache.read("satellite", 10, 1, 1) is None

    def test_write_then_read(self, cache):
        cache.write("satellite", 10, 1, 1, b"\x89PNG-ish")
        assert cache.read("satellite", 10, 1, 1) == b"\x89PNG-ish"

    def test_layers_do_not_collide(self, cache):
        cache.write("satellite", 10, 1, 1, b"sat")
        cache.write("street", 10, 1, 1, b"street")
        assert cache.read("satellite", 10, 1, 1) == b"sat"
        assert cache.read("street", 10, 1, 1) == b"street"

    def test_path_layout_is_predictable(self, cache):
        """Hand-inspectable and rsync-able, so a field kit can be pre-seeded."""
        p = cache.path_for("satellite", 12, 345, 678)
        assert p.parts[-4:] == ("satellite", "12", "345", "678.tile")

    def test_write_leaves_no_temp_files(self, cache, config):
        cache.write("satellite", 10, 1, 1, b"x")
        from pathlib import Path
        assert list(Path(config.cache_dir).rglob("*.tmp")) == []

    def test_size_reported_in_mb(self, cache):
        assert cache.size_mb() == 0.0
        cache.write("satellite", 10, 1, 1, b"x" * 1024)
        assert cache.size_mb() > 0

    def test_prune_noop_under_the_cap(self, cache):
        cache.write("satellite", 10, 1, 1, b"x" * 100)
        assert cache.prune() == 0
        assert cache.read("satellite", 10, 1, 1) is not None

    def test_prune_evicts_when_over_the_cap(self, tmp_path):
        cfg = TileConfig(cache_dir=str(tmp_path / "t"), cache_max_mb=1)
        cache = TileCache(cfg)
        blob = b"x" * (200 * 1024)          # 200 KB each
        for i in range(10):                 # ~2 MB, over a 1 MB cap
            cache.write("satellite", 10, i, 0, blob)
        assert cache.size_mb() > 1
        assert cache.prune() > 0
        assert cache.size_mb() <= 1

    def test_prune_disabled_when_cap_is_zero(self, tmp_path):
        cfg = TileConfig(cache_dir=str(tmp_path / "t"), cache_max_mb=0)
        cache = TileCache(cfg)
        cache.write("satellite", 10, 1, 1, b"x" * 5000)
        assert cache.prune() == 0

    def test_unreadable_cache_dir_is_not_fatal(self, tmp_path):
        cache = TileCache(TileConfig(cache_dir=str(tmp_path / "nope")))
        assert cache.read("satellite", 1, 0, 0) is None
        assert cache.size_mb() == 0.0
        assert cache.prune() == 0


class TestTileEndpoint:
    @pytest.fixture
    def hub_config(self, tmp_path, unused_tcp_port_factory):
        from mavguard.hub.logstore import LogConfig
        from mavguard.hub.server import HubConfig

        return HubConfig(
            bind="127.0.0.1", port=unused_tcp_port_factory(),
            registry_file=str(tmp_path / "devices.json"),
            status_interval_s=5.0,
            log=LogConfig(directory=str(tmp_path / "logs")),
            tiles=TileConfig(cache_dir=str(tmp_path / "tiles")),
        )

    @pytest.mark.asyncio
    async def test_cached_tile_is_served_without_network(self, hub_config):
        """The offline path: a tile fetched once is available later."""
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        hub._tiles.write("satellite", 10, 163, 395, b"\x89PNG cached")
        await hub.start()
        try:
            url = (f"http://127.0.0.1:{hub_config.port}"
                   f"/api/tiles/satellite/10/163/395")
            async with aiohttp.ClientSession() as http:
                async with http.get(url) as r:
                    assert r.status == 200
                    assert r.headers.get("X-Tile-Cache") == "hit"
                    assert await r.read() == b"\x89PNG cached"
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_unknown_layer_is_refused(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(
                        f"http://127.0.0.1:{hub_config.port}"
                        "/api/tiles/evil/10/1/1") as r:
                    assert r.status == 400
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_out_of_range_tile_is_refused(self, hub_config):
        from mavguard.hub.server import Hub

        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(
                        f"http://127.0.0.1:{hub_config.port}"
                        "/api/tiles/satellite/1/9/9") as r:
                    assert r.status == 400
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_disabled_tiles_return_404(self, hub_config):
        from mavguard.hub.server import Hub

        hub_config.tiles.enabled = False
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(
                        f"http://127.0.0.1:{hub_config.port}"
                        "/api/tiles/satellite/10/1/1") as r:
                    assert r.status == 404
        finally:
            await hub.stop()

    @pytest.mark.asyncio
    async def test_unreachable_upstream_404s_quickly(self, hub_config):
        """A missing tile must not hang the map — it 404s and the UI draws
        a grid."""
        from mavguard.hub.server import Hub

        hub_config.tiles.timeout_s = 1.0
        hub_config.tiles.layers = {
            "satellite": "http://127.0.0.1:1/{z}/{x}/{y}.png"}
        hub = Hub(hub_config)
        await hub.start()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(
                        f"http://127.0.0.1:{hub_config.port}"
                        "/api/tiles/satellite/10/1/1") as r:
                    assert r.status == 404
        finally:
            await hub.stop()


class TestHubConfigLoading:
    def test_tiles_default_on(self, tmp_path):
        from mavguard.hub.cli import load_hub_config

        path = tmp_path / "hub.toml"
        path.write_text("[hub]\nport = 5801\n")
        assert load_hub_config(path).tiles.enabled is True

    def test_tiles_can_be_disabled(self, tmp_path):
        from mavguard.hub.cli import load_hub_config

        path = tmp_path / "hub.toml"
        path.write_text("[hub]\nport = 5801\n\n[tiles]\nenabled = false\n"
                        "cache_max_mb = 64\n")
        cfg = load_hub_config(path)
        assert cfg.tiles.enabled is False
        assert cfg.tiles.cache_max_mb == 64


class TestContentType:
    """Providers disagree on format — ESRI World Imagery serves JPEG, OSM
    PNG — so the response type is sniffed from the bytes."""

    def test_png(self):
        assert content_type_of(b"\x89PNG\r\n\x1a\n" + b"rest") == "image/png"

    def test_jpeg(self):
        assert content_type_of(b"\xff\xd8\xff\xe0" + b"rest") == "image/jpeg"

    def test_webp(self):
        assert content_type_of(b"RIFF" + b"\x00" * 4 + b"WEBP") == "image/webp"

    def test_unknown_is_not_claimed_as_an_image(self):
        assert content_type_of(b"<html>not a tile") == "application/octet-stream"

    def test_empty_does_not_raise(self):
        assert content_type_of(b"") == "application/octet-stream"
