"""History of each app (Podman) container over time (#196, #224): memory, CPU, disk and network.

Only numbers and plain names are stored: host name, container name, time, and the values. Sampling reads each
configured host fresh on its own schedule (app.py), so the history does not depend on a page being open.
A failed read stores nothing, so a host that could not be reached shows as a gap, never as zero.

Memory is stored as bytes in use. CPU is the use now as a percent of one processor core, disk and network are
bytes per second (read plus write, and in plus out). Podman reports disk and network as running totals since the
container started, so the rates are worked out from the growth between two samples. A restart (a new start time),
a total that went down, or a gap too long to be "now" is a gap: no value is stored, never a negative or a spike.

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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from container_cpu import parse_cpu_time

SAMPLE_SECONDS = 300
RAW_DAYS = 7
MAX_AGE_DAYS = 365
HOUR = 3600
DAY = 86400
RANGES = {"hour": HOUR, "day": DAY, "week": 7 * DAY, "month": 30 * DAY, "year": 365 * DAY}
MIB = 1024 * 1024
MIN_RATE_GAP = 60  # shorter gaps between two samples give a jumpy rate
MAX_RATE_GAP = 3 * SAMPLE_SECONDS  # longer gaps, such as after an outage, are not "now"
DEFAULT_CAP_MB = 200
CAP_MIN_MB = 20
CAP_MAX_MB = 10240

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([A-Za-z]+)\s*$")
_UNITS = {"b": 1, "kb": 1000, "kib": 1024, "mb": 1000**2, "mib": 1024**2,
          "gb": 1000**3, "gib": 1024**3, "tb": 1000**4, "tib": 1024**4}
_RAW_EXTRA = ("cpu", "disk", "net")
_HOURLY_EXTRA = ("cpu_avg", "cpu_peak", "disk_avg", "disk_peak", "net_avg", "net_peak")


def cap_mb(text: Optional[str]) -> int:
    """The size cap in MB from Settings. Empty or not a whole number in range means the default."""
    try:
        value = int(str(text or "").strip())
    except ValueError:
        return DEFAULT_CAP_MB
    return value if CAP_MIN_MB <= value <= CAP_MAX_MB else DEFAULT_CAP_MB


def valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_NAME.match(value))


def parse_used_bytes(mem_usage: Any) -> Optional[float]:
    """Bytes in use from Podman's "used / limit" text, such as "12.5MiB / 1GiB". None if it is not that form."""
    match = _SIZE.match(str(mem_usage or "").split("/")[0])
    if not match or match.group(2).lower() not in _UNITS:
        return None
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


def parse_pair(text: Any) -> Optional[tuple[float, float]]:
    """Two byte counts from Podman's "first / second" text, such as "0B / 1.5kB". None if it is anything else."""
    parts = str(text or "").split("/")
    if len(parts) != 2:
        return None
    first, second = parse_used_bytes(parts[0]), parse_used_bytes(parts[1])
    return None if first is None or second is None else (first, second)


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


@dataclass(frozen=True)
class Reading:
    """One container's values at one sample. Totals are since the container started; None where Podman gave no value."""
    used: float
    cpu_s: Optional[float] = None  # processor seconds used so far
    net: Optional[tuple[float, float]] = None  # bytes in, bytes out, so far
    blk: Optional[tuple[float, float]] = None  # bytes read, bytes written, so far
    started: Optional[str] = None  # when this run of the container began; a restart changes it


def readings_from_output(text: str) -> dict[str, Reading]:
    """Readings by container name from `podman ps -a --format json`, then a line ---STATS---, then
    `podman stats --no-stream --format json`. Raises ValueError if the reply is not that."""
    boxes_text, sep, stats_text = text.partition("---STATS---")
    if not sep:
        raise ValueError("no stats section")
    boxes = json.loads(boxes_text.strip() or "[]")
    stats = json.loads(stats_text.strip() or "[]")
    if not isinstance(boxes, list) or not isinstance(stats, list):
        raise ValueError("reply is not a list")
    started: dict[str, str] = {}
    for box in boxes:
        names = (box or {}).get("Names") or []
        if names and valid_name(names[0]) and (box or {}).get("StartedAt") is not None:
            started[names[0]] = str(box["StartedAt"])
    out: dict[str, Reading] = {}
    for item in stats:
        item = item or {}
        name = str(item.get("name") or item.get("Name") or "")
        used = parse_used_bytes(item.get("mem_usage") or item.get("MemUsage"))
        if not valid_name(name) or used is None:
            continue
        out[name] = Reading(used=used, cpu_s=parse_cpu_time(item.get("cpu_time")), net=parse_pair(item.get("net_io")),
                            blk=parse_pair(item.get("block_io")), started=started.get(name))
    return out


@dataclass(frozen=True)
class _Counters:
    t: float
    started: Optional[str]
    cpu_s: Optional[float]
    net: Optional[tuple[float, float]]
    blk: Optional[tuple[float, float]]


def _growth(old: Optional[float], new: Optional[float], gap: float, scale: float = 1.0) -> Optional[float]:
    if old is None or new is None or new < old:  # a total that went down was a reset: no rate
        return None
    return round((new - old) / gap * scale, 2)


def _growth_pair(old: Optional[tuple[float, float]], new: Optional[tuple[float, float]], gap: float) -> Optional[float]:
    if old is None or new is None:
        return None
    first, second = _growth(old[0], new[0], gap), _growth(old[1], new[1], gap)
    return None if first is None or second is None else round(first + second, 1)


def _rates(prev: Optional[_Counters], cur: _Counters) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """CPU percent of one core, disk bytes per second, network bytes per second, from two samples. None if not comparable."""
    if prev is None or cur.started is None or prev.started != cur.started:
        return None, None, None
    gap = cur.t - prev.t
    if not MIN_RATE_GAP <= gap <= MAX_RATE_GAP:
        return None, None, None
    return _growth(prev.cpu_s, cur.cpu_s, gap, 100.0), _growth_pair(prev.blk, cur.blk, gap), _growth_pair(prev.net, cur.net, gap)


class ContainerMemoryHistory:
    def __init__(self, path: Path, cap_mb: int = DEFAULT_CAP_MB):
        self.path = path
        self.cap_bytes = cap_mb * 1024 * 1024
        self._lock = threading.Lock()
        self._last: dict[tuple[str, str], _Counters] = {}  # the last sample of each container, to work out rates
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
        # Files from before #224 gain the CPU, disk and network columns; old rows keep them empty.
        for table, columns in (("raw", _RAW_EXTRA), ("hourly", _HOURLY_EXTRA)):
            have = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column not in have:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} REAL")
        self._db.commit()

    def record(self, host: str, readings: dict[str, Any], now: float) -> int:
        """Stores one fresh sample per container on this host. Values are bytes in use (a number) or a Reading.
        Returns how many were stored."""
        if not valid_name(host):
            return 0
        t = int(now // SAMPLE_SECONDS) * SAMPLE_SECONDS
        rows = []
        with self._lock:
            seen = set()
            for name, value in readings.items():
                if not valid_name(name):
                    continue
                reading = value if isinstance(value, Reading) else Reading(used=float(value))
                seen.add(name)
                cur = _Counters(t=now, started=reading.started, cpu_s=reading.cpu_s, net=reading.net, blk=reading.blk)
                cpu, disk, net = _rates(self._last.get((host, name)), cur)
                self._last[(host, name)] = cur
                rows.append((host, name, t, reading.used, cpu, disk, net))
            for key in [k for k in self._last if k[0] == host and k[1] not in seen]:
                del self._last[key]  # gone from the host: the next sighting starts afresh
            self._db.executemany(
                "INSERT OR REPLACE INTO raw (host, name, t, used, cpu, disk, net) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            self._db.commit()
        return len(rows)

    def cull(self, now: float) -> None:
        """Rolls old raw points into hourly rows, drops the oldest data, and holds the file to its size cap."""
        with self._lock:
            cutoff = int(now - RAW_DAYS * DAY) // HOUR * HOUR  # whole hours only, so a bucket is never split
            self._db.execute(
                """INSERT OR REPLACE INTO hourly (host, name, t, avg, peak, n, cpu_avg, cpu_peak, disk_avg, disk_peak, net_avg, net_peak)
                   SELECT host, name, (t / ?) * ?, AVG(used), MAX(used), COUNT(*),
                          AVG(cpu), MAX(cpu), AVG(disk), MAX(disk), AVG(net), MAX(net)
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

    def query_metrics(self, host: str, name: str, window: int, now: float) -> list[dict[str, Any]]:
        """Points for one container over the last `window` seconds, oldest first. Each metric is (average, peak);
        a gap point, or a metric with no reading, is (None, None)."""
        since = int(now - window)
        cutoff = int(now - RAW_DAYS * DAY) // HOUR * HOUR
        with self._lock:
            hourly = self._db.execute(
                """SELECT t, avg, peak, cpu_avg, cpu_peak, disk_avg, disk_peak, net_avg, net_peak FROM hourly
                   WHERE host = ? AND name = ? AND t >= ? ORDER BY t""", (host, name, since)).fetchall()
            raw = self._db.execute(
                "SELECT t, used, cpu, disk, net FROM raw WHERE host = ? AND name = ? AND t >= ? ORDER BY t",
                (host, name, max(since, cutoff))).fetchall()
        points: list[dict[str, Any]] = []
        for row in hourly:
            points.append({"t": row[0], "step": HOUR, "mem": (row[1], row[2]), "cpu": (row[3], row[4]),
                           "disk": (row[5], row[6]), "net": (row[7], row[8])})
        for row in raw:
            points.append({"t": row[0], "step": SAMPLE_SECONDS, "mem": (row[1], row[1]), "cpu": (row[2], row[2]),
                           "disk": (row[3], row[3]), "net": (row[4], row[4])})
        return _with_gaps(points)

    def query(self, host: str, name: str, window: int, now: float) -> list[dict[str, Any]]:
        """Memory only: points with the average and the peak in bytes, oldest first. A gap has None values."""
        return [{"t": p["t"], "avg": p["mem"][0], "peak": p["mem"][1]} for p in self.query_metrics(host, name, window, now)]

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _with_gaps(points: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adds a gap point wherever the next point is more than three sample steps later."""
    empty = (None, None)
    out: list[dict[str, Any]] = []
    for p in points:
        if out:
            prev = out[-1]
            step = max(prev.get("step", SAMPLE_SECONDS), SAMPLE_SECONDS)
            if p["t"] - prev["t"] > 3 * step:
                out.append({"t": prev["t"] + step, "step": step, "mem": empty, "cpu": empty, "disk": empty, "net": empty})
        out.append(p)
    return out


# What the pop-up draws: the key in the store, its label, its unit, and how to turn a stored value into that unit.
SERIES = (
    ("cpu", "CPU", "% of a core", lambda v: v),
    ("mem", "Memory", "MiB", lambda v: v / MIB),
    ("disk", "Disk", "kB/s", lambda v: v / 1000),
    ("net", "Network", "kB/s", lambda v: v / 1000),
)


def history_view(host: str, name: str, window: str, points: list[dict[str, Any]]) -> dict[str, Any]:
    """The same shape the VM pop-up draws: one entry per metric, every metric on the same times. Values are rounded
    for the screen; a gap is None, never zero."""
    metrics = []
    for key, label, unit, scale in SERIES:
        pts: list[dict[str, Any]] = []
        values: list[float] = []
        peaks: list[float] = []
        for p in points:
            avg, peak = p[key]
            value = None if avg is None else round(scale(avg), 1)
            top = None if peak is None else round(scale(peak), 1)
            pk = None if value is None else (top if top is not None else value)
            pts.append({"t": p["t"], "v": value, "pk": pk})
            if value is not None:
                values.append(value)
                peaks.append(pk)
        # "pk" is the peak per point: the chart draws it as the dashed line (peakKey), so hourly data shows spikes.
        metrics.append({"label": label, "unit": unit, "points": pts, "peakKey": "pk",
                        "current": values[-1] if values else None, "current_source": "saved",
                        "average": round(sum(values) / len(values), 1) if values else None,
                        "peak": max(peaks) if peaks else None})
    return {"host": host, "name": name, "range": window, "subject": "container", "metrics": metrics}
