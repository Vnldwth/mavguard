"""Async InfluxDB v2 writer using line protocol over HTTP.

No extra dependency — uses aiohttp, which the hub already requires. Points are
buffered and flushed every `flush_interval_s` or when the buffer hits
`batch_size`, whichever comes first. A flush failure logs and drops the batch
rather than backing up memory; telemetry is high-volume, low-value-per-point
data where losing a few seconds is fine but stalling the event loop is not.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from aiohttp import ClientSession, ClientTimeout

log = logging.getLogger(__name__)


@dataclass
class InfluxConfig:
    enabled: bool = False
    url: str = "http://localhost:8086"
    token: str = ""
    org: str = "default"
    bucket: str = "flights"
    flush_interval_s: float = 2.0
    batch_size: int = 500


class InfluxWriter:
    """Batching async writer for InfluxDB v2 line protocol."""

    def __init__(self, config: InfluxConfig):
        self._config = config
        self._buffer: list[str] = []
        self._http: ClientSession | None = None
        self._flush_task: asyncio.Task | None = None
        self._write_url = (
            f"{config.url.rstrip('/')}/api/v2/write"
            f"?org={config.org}&bucket={config.bucket}&precision=ms"
        )
        self._headers = {
            "Authorization": f"Token {config.token}",
            "Content-Type": "text/plain; charset=utf-8",
        }
        self._points_written = 0
        self._flush_errors = 0

    async def start(self) -> None:
        if not self._config.enabled:
            return
        self._http = ClientSession(timeout=ClientTimeout(total=10))
        self._flush_task = asyncio.create_task(self._flush_loop())
        log.info("InfluxDB writer started → %s/%s",
                 self._config.url, self._config.bucket)

    async def stop(self) -> None:
        if self._flush_task:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None
        if self._buffer:
            await self._flush()
        if self._http and not self._http.closed:
            await self._http.close()
        self._http = None

    def write_telemetry(self, device_id: str, flight_id: str | None,
                        state: dict, ts: float | None = None,
                        *, sim: bool = False) -> None:
        """Buffer a telemetry point from a vehicle state summary."""
        if not self._config.enabled:
            return
        ts_ms = int((ts or time.time()) * 1000)

        tags = f"device={_escape_tag(device_id)}"
        if flight_id:
            tags += f",flight={_escape_tag(flight_id)}"
        tags += f",sim={'true' if sim else 'false'}"

        fields = []
        _add_float(fields, "lat", state.get("lat"))
        _add_float(fields, "lon", state.get("lon"))
        _add_float(fields, "alt_msl", state.get("alt_msl"))
        _add_float(fields, "alt_agl", state.get("alt_agl"))
        _add_float(fields, "heading", state.get("heading"))
        _add_float(fields, "groundspeed", state.get("groundspeed"))
        _add_float(fields, "climb", state.get("climb"))
        _add_float(fields, "roll", state.get("roll"))
        _add_float(fields, "pitch", state.get("pitch"))
        _add_int(fields, "battery_pct", state.get("battery_pct"))
        _add_int(fields, "battery_mv", state.get("battery_mv"))
        _add_int(fields, "satellites", state.get("satellites"))
        if state.get("mode"):
            fields.append(f'mode="{_escape_str(state["mode"])}"')
        if state.get("fix_type"):
            fields.append(f'fix_type="{_escape_str(state["fix_type"])}"')
        if state.get("armed") is not None:
            fields.append(f'armed={"true" if state["armed"] else "false"}')

        if not fields:
            return
        line = f"telemetry,{tags} {','.join(fields)} {ts_ms}"
        self._buffer.append(line)

        if len(self._buffer) >= self._config.batch_size:
            asyncio.create_task(self._flush())

    def write_event(self, device_id: str, flight_id: str | None,
                    kind: str, data: dict | None = None,
                    ts: float | None = None,
                    *, sim: bool = False) -> None:
        """Buffer a flight event (arm, disarm, mode change, etc.)."""
        if not self._config.enabled:
            return
        ts_ms = int((ts or time.time()) * 1000)
        tags = f"device={_escape_tag(device_id)}"
        if flight_id:
            tags += f",flight={_escape_tag(flight_id)}"
        tags += f",sim={'true' if sim else 'false'}"
        tags += f",kind={_escape_tag(kind)}"

        fields = [f'event="{_escape_str(kind)}"']
        if data:
            for k, v in data.items():
                if isinstance(v, bool):
                    fields.append(f'{k}={"true" if v else "false"}')
                elif isinstance(v, int):
                    fields.append(f"{k}={v}i")
                elif isinstance(v, float):
                    fields.append(f"{k}={v}")
                elif isinstance(v, str):
                    fields.append(f'{k}="{_escape_str(v)}"')

        line = f"flight_events,{tags} {','.join(fields)} {ts_ms}"
        self._buffer.append(line)

    @property
    def stats(self) -> dict:
        return {
            "enabled": self._config.enabled,
            "buffered": len(self._buffer),
            "written": self._points_written,
            "errors": self._flush_errors,
        }

    async def _flush_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._config.flush_interval_s)
                if self._buffer:
                    await self._flush()
        except asyncio.CancelledError:
            pass

    async def _flush(self) -> None:
        if not self._buffer or not self._http:
            return
        batch = self._buffer
        self._buffer = []
        body = "\n".join(batch)
        try:
            async with self._http.post(
                    self._write_url, data=body, headers=self._headers) as resp:
                if resp.status == 204:
                    self._points_written += len(batch)
                else:
                    text = await resp.text()
                    self._flush_errors += 1
                    log.warning("InfluxDB write failed (%d): %s",
                                resp.status, text[:200])
        except Exception as e:  # noqa: BLE001
            self._flush_errors += 1
            log.warning("InfluxDB flush error: %s", e)


def _escape_tag(s: str) -> str:
    return s.replace(" ", r"\ ").replace(",", r"\,").replace("=", r"\=")


def _escape_str(s: str) -> str:
    return s.replace('"', r'\"').replace("\\", "\\\\")


def _add_float(fields: list, name: str, val) -> None:
    if val is not None:
        fields.append(f"{name}={float(val)}")


def _add_int(fields: list, name: str, val) -> None:
    if val is not None and val >= 0:
        fields.append(f"{name}={int(val)}i")
