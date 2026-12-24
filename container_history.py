"""Memory of each app (Podman) container over time (#196), kept in its own SQLite file.

Only numbers and plain names are stored: host name, container name, time, bytes in use. Sampling reads each
configured host fresh on its own schedule (app.py), so the history does not depend on a page being open.
A failed read stores nothing, so a host that could not be reached shows as a gap, never as zero.

Raw points are kept for RAW_DAYS. After that they are rolled into hourly rows that keep the average and the
peak. Rows older than MAX_AGE_DAYS are dropped. If the file is still over its size cap, the oldest rows go
first, and the file is shrunk so the space is really given back.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

SAMPLE_SECONDS = 300
RAW_DAYS = 7
MAX_AGE_DAYS = 365
HOUR = 3600
DAY = 86400
RANGES = {"day": DAY, "week": 7 * DAY, "month": 30 * DAY, "year": 365 * DAY}
DEFAULT_CAP_MB = 200
CAP_MIN_MB = 20
CAP_MAX_MB = 10240

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def cap_mb(text: Optional[str]) -> int:
    """The size cap in MB from Settings. Empty or not a whole number in range means the default."""
    try:
        value = int(str(text or "").strip())
    except ValueError:
        return DEFAULT_CAP_MB
    return value if CAP_MIN_MB <= value <= CAP_MAX_MB else DEFAULT_CAP_MB


def valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_NAME.match(value))
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([A-Za-z]+)\s*$")
_UNITS = {"b": 1, "kb": 1000, "kib": 1024, "mb": 1000**2, "mib": 1024**2,
          "gb": 1000**3, "gib": 1024**3, "tb": 1000**4, "tib": 1024**4}


def parse_used_bytes(mem_usage: Any) -> Optional[float]:
    """Bytes in use from Podman's "used / limit" text, such as "12.5MiB / 1GiB". None if it is not that form."""
    match = _SIZE.match(str(mem_usage or "").split("/")[0])
    if not match or match.group(2).lower() not in _UNITS:
        return None
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


def memory_from_stats(text: str) -> dict[str, float]:
    """Container name -> bytes in use, from `podman stats --format json`. Raises ValueError if the reply is not that."""
    items = json.loads(text.strip() or "[]")
    if not isinstance(items, list):
        raise ValueError("stats reply is not a list")
    used: dict[str, float] = {}
    for item in items:
        name = str((item or {}).get("name") or (item or {}).get("Name") or "")
        value = parse_used_bytes((item or {}).get("mem_usage") or (item or {}).get("MemUsage"))
        if _NAME.match(name) and value is not None:
            used[name] = value
    return used


class ContainerMemoryHistory:
    def __init__(self, path: Path, cap_mb: int = DEFAULT_CAP_MB):
        self.path = path
        self.cap_bytes = cap_mb * 1024 * 1024
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        # Must be set before the first table is created, so the file can shrink after deletes.
        self._db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS raw (
                host TEXT NOT NULL, name TEXT NOT NULL, t INTEGER NOT NULL, used REAL NOT NULL,
                PRIMARY KEY (host, name, t));
            CREATE TABLE IF NOT EXISTS hourly (
                host TEXT NOT NULL, name TEXT NOT NULL, t INTEGER NOT NULL,
                avg REAL NOT NULL, peak REAL NOT NULL, n INTEGER NOT NULL,
                PRIMARY KEY (host, name, t));
        """)

    def record(self, host: str, readings: dict[str, float], now: float) -> int:
        """Stores one fresh reading per container on this host. Returns how many were stored."""
        if not valid_name(host):
            return 0
        t = int(now // SAMPLE_SECONDS) * SAMPLE_SECONDS
        rows = [(host, name, t, used) for name, used in readings.items() if valid_name(name)]
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO raw (host, name, t, used) VALUES (?, ?, ?, ?)", rows)
            self._db.commit()
        return len(rows)

    def cull(self, now: float) -> None:
        """Rolls old raw points into hourly rows, drops the oldest data, and holds the file to its size cap."""
        with self._lock:
            cutoff = int(now - RAW_DAYS * DAY) // HOUR * HOUR  # whole hours only, so a bucket is never split
            self._db.execute(
                """INSERT OR REPLACE INTO hourly (host, name, t, avg, peak, n)
                   SELECT host, name, (t / ?) * ?, AVG(used), MAX(used), COUNT(*)
                   FROM raw WHERE t < ? GROUP BY host, name, t / ?""",
                (HOUR, HOUR, cutoff, HOUR))
            self._db.execute("DELETE FROM raw WHERE t < ?", (cutoff,))
            oldest = int(now - MAX_AGE_DAYS * DAY)
            self._db.execute("DELETE FROM hourly WHERE t < ?", (oldest,))
            self._db.execute("DELETE FROM raw WHERE t < ?", (oldest,))
            self._db.commit()
            self._shrink()  # give back the pages the deletes above freed
            while self._size() > self.cap_bytes:  # oldest first: hourly rows (older) before raw points
                removed = self._db.execute(
                    "DELETE FROM hourly WHERE rowid IN (SELECT rowid FROM hourly ORDER BY t LIMIT 500)").rowcount
                if not removed:
                    removed = self._db.execute(
                        "DELETE FROM raw WHERE rowid IN (SELECT rowid FROM raw ORDER BY t LIMIT 500)").rowcount
                self._db.commit()
                if not removed:
                    break
                self._shrink()  # the size is measured on the file, so shrink before checking

    def _shrink(self) -> None:
        """Hands freed pages back to the system. The pragma returns one row per page, so every row is read."""
        self._db.commit()
        self._db.execute("PRAGMA incremental_vacuum").fetchall()
        self._db.commit()

    def _size(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def query(self, host: str, name: str, window: int, now: float) -> list[dict[str, Any]]:
        """Points for one container over the last `window` seconds, oldest first. A gap is a point with None values."""
        since = int(now - window)
        cutoff = int(now - RAW_DAYS * DAY) // HOUR * HOUR
        with self._lock:
            hourly = self._db.execute(
                "SELECT t, avg, peak FROM hourly WHERE host = ? AND name = ? AND t >= ? ORDER BY t",
                (host, name, since)).fetchall()
            raw = self._db.execute(
                "SELECT t, used FROM raw WHERE host = ? AND name = ? AND t >= ? ORDER BY t",
                (host, name, max(since, cutoff))).fetchall()
        points = [{"t": t, "avg": avg, "peak": peak, "step": HOUR} for t, avg, peak in hourly]
        points += [{"t": t, "avg": used, "peak": used, "step": SAMPLE_SECONDS} for t, used in raw]
        return _with_gaps(points)

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _with_gaps(points: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adds a gap point wherever the next point is more than three sample steps later."""
    out: list[dict[str, Any]] = []
    for p in points:
        if out:
            prev = out[-1]
            step = max(prev.get("step", SAMPLE_SECONDS), SAMPLE_SECONDS)
            if p["t"] - prev["t"] > 3 * step:
                out.append({"t": prev["t"] + step, "avg": None, "peak": None, "step": step})
        out.append(p)
    return [{"t": p["t"], "avg": p["avg"], "peak": p["peak"]} for p in out]
