"""Append-only JSONL audit log for the broker.

Records every security-relevant decision the broker makes:
  - command forwarded / denied (who, what group, why)
  - ownership changes (claim, release, transfer, force, timeout)
  - client connect / disconnect (identity, role, transport)

Same crash-safe pattern as the hub's logstore: one line per event,
flush after each write, greppable without tooling.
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


@dataclass
class BrokerLogConfig:
    enabled: bool = True
    directory: str = "/var/lib/mavguard/logs"
    retention_days: int = 90


class BrokerLog:
    """Append-only audit log. Rolls over at UTC midnight."""

    def __init__(self, config: BrokerLogConfig):
        self._config = config
        self._dir = Path(config.directory)
        self._handle = None
        self._open_day = ""

    # ── writing ──────────────────────────────────────────────────

    def write(self, kind: str, data: dict | None = None,
              now: float | None = None) -> None:
        if not self._config.enabled:
            return
        now = now or time.time()
        record = {"t": now, "kind": kind, **(data or {})}
        try:
            handle = self._handle_for(now)
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            handle.flush()
        except OSError as e:
            log.warning("Audit log write failed: %s", e)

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

    # ── convenience writers ──────────────────────────────────────

    def command(self, *, client_id: str, role: str, msg_id: int,
                group: str, allowed: bool, reason: str = "",
                mav_cmd: int | None = None) -> None:
        d: dict = {
            "client": client_id,
            "role": role,
            "msg_id": msg_id,
            "group": group,
            "allowed": allowed,
        }
        if reason:
            d["reason"] = reason
        if mav_cmd is not None:
            d["mav_cmd"] = mav_cmd
        self.write("command", d)

    def ownership(self, event: str, data: dict | None = None) -> None:
        self.write("ownership", {"event": event, **(data or {})})

    def client_event(self, event: str, *, client_id: str,
                     role: str = "", transport: str = "",
                     name: str = "", extra: dict | None = None) -> None:
        d: dict = {"client": client_id}
        if role:
            d["role"] = role
        if transport:
            d["transport"] = transport
        if name:
            d["name"] = name
        if extra:
            d.update(extra)
        self.write(event, d)

    # ── pruning ──────────────────────────────────────────────────

    def prune(self, now: float | None = None) -> int:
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
            log.info("Pruned %d old audit log(s)", removed)
        return removed
