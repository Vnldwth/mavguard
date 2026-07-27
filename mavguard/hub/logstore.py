"""Per-device flight logs, so an unattended overnight test is reviewable.

Two things get written, both to one JSONL file per device per day:

  events    — link up/down, arm/disarm, mode change, GPS fix change, battery
              steps, STATUSTEXT. Sparse; these are the things you scroll to.
  snapshots — periodic position/battery samples. Dense enough to plot,
              sparse enough that a week doesn't fill the disk.

JSONL because it appends without rewriting, survives a hard kill with at most
one truncated final line, and is greppable when the UI isn't available.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


def _day_stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


@dataclass
class LogConfig:
    enabled: bool = True
    directory: str = "/var/lib/mavguard-hub/logs"
    snapshot_interval_s: float = 10.0
    retention_days: int = 30
    max_read_lines: int = 5000


class DeviceLog:
    """Append-only log for one device. Rolls over at UTC midnight."""

    def __init__(self, device_id: str, config: LogConfig):
        self._device_id = device_id
        self._config = config
        self._dir = Path(config.directory) / device_id
        self._handle = None
        self._open_day = ""
        self._last_snapshot = 0.0

    # ── writing ──────────────────────────────────────────────────

    def write_event(self, kind: str, data: dict | None = None,
                    now: float | None = None) -> None:
        self._write({"t": now or time.time(), "kind": kind, **(data or {})})

    def maybe_snapshot(self, state_summary: dict, now: float | None = None) -> bool:
        """Write a snapshot if the interval has elapsed. Returns whether it did."""
        now = now or time.time()
        if now - self._last_snapshot < self._config.snapshot_interval_s:
            return False
        self._last_snapshot = now
        self._write({"t": now, "kind": "snapshot", **state_summary})
        return True

    def _write(self, record: dict) -> None:
        if not self._config.enabled:
            return
        try:
            handle = self._handle_for(record["t"])
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            handle.flush()
        except OSError as e:
            # Losing a log line must never take down a live session.
            log.warning("Log write failed for %s: %s", self._device_id, e)

    def _handle_for(self, ts: float):
        day = _day_stamp(ts)
        if self._handle is not None and day == self._open_day:
            return self._handle
        self.close()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._handle = open(self._dir / f"{day}.jsonl", "a")
        self._open_day = day
        return self._handle

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
            self._open_day = ""

    # ── reading ──────────────────────────────────────────────────

    def days(self) -> list[str]:
        if not self._dir.exists():
            return []
        return sorted((p.stem for p in self._dir.glob("*.jsonl")), reverse=True)

    def read(self, day: str | None = None, kinds: set[str] | None = None,
             limit: int | None = None) -> list[dict]:
        """Read back a day's records, newest last. Defaults to today."""
        day = day or _day_stamp(time.time())
        path = self._dir / f"{day}.jsonl"
        if not path.exists():
            return []

        limit = limit or self._config.max_read_lines
        records: list[dict] = []
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        # A kill mid-write leaves one bad final line.
                        continue
                    if kinds and rec.get("kind") not in kinds:
                        continue
                    records.append(rec)
        except OSError as e:
            log.warning("Log read failed for %s: %s", self._device_id, e)
            return []

        return records[-limit:]

    def raw_path(self, day: str | None = None) -> Path:
        return self._dir / f"{day or _day_stamp(time.time())}.jsonl"

    def prune(self, now: float | None = None) -> int:
        """Delete logs past the retention window. Returns files removed."""
        if self._config.retention_days <= 0 or not self._dir.exists():
            return 0
        cutoff = (now or time.time()) - self._config.retention_days * 86400
        cutoff_day = _day_stamp(cutoff)
        removed = 0
        for path in self._dir.glob("*.jsonl"):
            if path.stem < cutoff_day:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        if removed:
            log.info("Pruned %d old log file(s) for %s", removed, self._device_id)
        return removed


class LogStore:
    """Owns one DeviceLog per device."""

    def __init__(self, config: LogConfig):
        self._config = config
        self._logs: dict[str, DeviceLog] = {}

    def for_device(self, device_id: str) -> DeviceLog:
        if device_id not in self._logs:
            self._logs[device_id] = DeviceLog(device_id, self._config)
        return self._logs[device_id]

    def drop(self, device_id: str) -> None:
        dl = self._logs.pop(device_id, None)
        if dl:
            dl.close()

    def prune_all(self) -> int:
        return sum(dl.prune() for dl in self._logs.values())

    def close(self) -> None:
        for dl in self._logs.values():
            dl.close()
        self._logs.clear()
