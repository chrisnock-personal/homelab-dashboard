"""Down-alert history (#63): every ntfy message the dashboard tries to send, kept for 30 days.

One JSON line per send: when, which service, "down" or "recovered", whether ntfy accepted it, and a short
reason in words when it did not. Only the service's name is kept (the address is the same one the status checks use).
Nothing secret is written. A failed write is logged and never stops the status checks.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import history_cap

log = logging.getLogger("homelab-dashboard")

KEEP_DAYS = 30
MAX_ENTRIES = 500
MAX_TEXT = 120
EVENTS = ("down", "recovered")


def _clip(value: Any) -> str:
    return str(value if value is not None else "")[:MAX_TEXT]


class AlertHistory:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time, keep_days: int = KEEP_DAYS, max_entries: int = MAX_ENTRIES):
        self.path = Path(path)
        self._clock = clock
        self._keep = keep_days * 86400
        self._max = max_entries
        self.max_bytes = 0  # the size cap in bytes; 0 means no size cap (#195)
        self._lock = threading.Lock()

    def _lines(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue  # a torn line from a crash is skipped, not fatal
            if isinstance(record, dict) and record.get("event") in EVENTS:
                out.append(record)
        return out

    def _write(self, records: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def record(self, service: str, event: str, sent: bool, reason: str = "") -> None:
        """Adds one send. Never raises: the caller is a status check that must keep running."""
        if event not in EVENTS:
            return
        entry = {"time": self._clock(), "service": _clip(service), "event": event, "sent": bool(sent), "reason": _clip(reason)}
        with self._lock:
            try:
                records = self._lines()
                cutoff = entry["time"] - self._keep
                records = [r for r in records if r.get("time", 0) >= cutoff]
                records.append(entry)
                records = records[-self._max:]
                sizes = [len(json.dumps(r, separators=(",", ":"))) + 1 for r in records]
                start = history_cap.first_kept(sizes, self.max_bytes)
                if start:
                    log.info("alert history: %d oldest entries removed to stay under the size cap", start)
                self._write(records[start:])
            except (OSError, TypeError, ValueError) as exc:
                log.warning("alert history could not be written: %s", exc.__class__.__name__)

    def entries(self) -> list[dict[str, Any]]:
        """Newest first, only the last KEEP_DAYS days."""
        with self._lock:
            cutoff = self._clock() - self._keep
            recent = [r for r in self._lines() if r.get("time", 0) >= cutoff]
        recent.sort(key=lambda r: r["time"], reverse=True)
        return recent


def summary(entries: list[dict[str, Any]], states: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Counts for the page. "still down" = the newest event for a service is a down alert that was sent.

    states: the live state ("online", "down" or "unchecked") of each current bookmark or service, by name
    and by address. When given, a service is listed only while it is one of them and not "online", so a
    recovery seen after a restart, or a bookmark removed or renamed since, clears the strip. "unchecked"
    stays listed until the first check has run."""
    latest: dict[str, dict[str, Any]] = {}
    for entry in sorted(entries, key=lambda r: r["time"]):
        latest[entry["service"]] = entry
    down = {name: e["time"] for name, e in latest.items() if e["event"] == "down"}
    if states is not None:
        down = {name: since for name, since in down.items() if name in states and states[name] != "online"}
    return {
        "sent_down": sum(1 for e in entries if e["event"] == "down" and e["sent"]),
        "recovered": sum(1 for e in entries if e["event"] == "recovered" and e["sent"]),
        "failed": sum(1 for e in entries if not e["sent"]),
        "still_down": sorted(down),
        "still_down_since": down,
    }
