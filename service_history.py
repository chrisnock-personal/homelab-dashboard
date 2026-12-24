"""A small rolling history of a few service numbers, for the dashed trend lines on the Services tab (#144).

Only numbers are stored: no secrets, titles or file names. Each series keeps at most one point every
SAMPLE_SECONDS (a speed test is kept at the time it ran), and every point is removed after KEEP_DAYS.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import history_cap

SAMPLE_SECONDS = 300
KEEP_DAYS = 30
DAY = 86400

# series name -> (label, how far back the card's chart looks)
SERIES: dict[str, tuple[str, int]] = {
    "nzbget_mbps": ("NZBGet download speed", DAY),
    "speed_down_mbps": ("Download speed test", 7 * DAY),
    "calibre_books": ("Books in the Calibre library", 30 * DAY),
    "arr_imports_sonarr": ("Sonarr imports in the last 7 days", 7 * DAY),
    "arr_imports_radarr": ("Radarr imports in the last 7 days", 7 * DAY),
}

# Linux machines (#161): CPU and memory per machine, 24 hours. Machine names come from the settings, so the
# series name is built only from a plain name; anything else is not kept.
LINUX_WINDOW = DAY
LINUX_KINDS = {"cpu": ("CPU", "cpu_pct"), "mem": ("Memory", "mem_pct")}
_LINUX_SERIES = re.compile(r"^linux_(cpu|mem):[A-Za-z0-9._-]{1,50}$")


def linux_series(kind: str, machine: Any) -> Optional[str]:
    """The series name for one machine's CPU ("cpu") or memory ("mem"), or None if the name is not a plain name."""
    name = f"linux_{kind}:{machine}"
    return name if kind in LINUX_KINDS and _LINUX_SERIES.match(name) else None


def _window(series: str) -> Optional[int]:
    if series in SERIES:
        return SERIES[series][1]
    return LINUX_WINDOW if _LINUX_SERIES.match(series) else None


class ServiceHistory:
    def __init__(self, path: Path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS samples (series TEXT NOT NULL, at INTEGER NOT NULL, "
                         "value REAL NOT NULL, PRIMARY KEY (series, at))")
        self._db.commit()

    def record(self, series: str, value: Any, at: Optional[float] = None, now: float = 0.0) -> bool:
        """Keep one number. Without `at` it is taken now, and only if the last point is older than a sample. Returns True if kept."""
        if _window(series) is None or value is None or isinstance(value, bool):
            return False
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(number):
            return False
        with self._lock:
            if at is None:
                stamp = int(now)
                last = self._db.execute("SELECT MAX(at) FROM samples WHERE series = ?", (series,)).fetchone()[0]
                if last is not None and stamp - last < SAMPLE_SECONDS - 30:
                    return False
            else:
                stamp = int(at)
            cursor = self._db.execute("INSERT OR IGNORE INTO samples (series, at, value) VALUES (?, ?, ?)", (series, stamp, number))
            self._db.commit()
            return cursor.rowcount == 1

    def bytes_used(self) -> int:
        """The size the cap measures: the summed size of the rows (same expression as prune). A file on disk can stay
        larger after rows are deleted, so the page uses this, not the file size."""
        with self._lock:
            return int(self._db.execute("SELECT COALESCE(SUM(length(series) + 16), 0) FROM samples").fetchone()[0])

    def prune(self, now: float, max_bytes: int = 0) -> int:
        """Drop points older than KEEP_DAYS, then the oldest points over the size cap (never the newest point of a
        series). Returns how many points the size cap removed."""
        with self._lock:
            self._db.execute("DELETE FROM samples WHERE at < ?", (int(now - KEEP_DAYS * DAY),))
            self._db.commit()
        return history_cap.enforce(self._db, self._lock, "samples", "at", "length(series) + 16",
                                   "at = (SELECT MAX(at) FROM samples s2 WHERE s2.series = samples.series)",
                                   max_bytes)

    def points(self, series: str, now: float) -> list[list[float]]:
        """The points of one series inside its window, oldest first: [[unix time, value], ...]."""
        window = _window(series)
        if window is None:
            return []
        with self._lock:
            rows = self._db.execute("SELECT at, value FROM samples WHERE series = ? AND at >= ? ORDER BY at",
                                    (series, int(now - window))).fetchall()
        return [[at, value] for at, value in rows]

    def close(self) -> None:
        with self._lock:
            self._db.close()


def speed_test_time(ran_at: Any) -> Optional[float]:
    """The time a speed test ran, from the tracker's "YYYY-MM-DD HH:MM:SS" text. None if it is not that form."""
    try:
        return datetime.strptime(str(ran_at), "%Y-%m-%d %H:%M:%S").timestamp()
    except (TypeError, ValueError):
        return None


def record_readings(history: ServiceHistory, now: float, *, nzbget: Optional[dict] = None,
                    speedtracker: Optional[dict] = None, arr_rows: Optional[list] = None,
                    calibre: Optional[dict] = None, linux_rows: Optional[list] = None) -> None:
    """Keep the numbers from one round of reads. Only good, current figures are kept: stale or failed reads are not."""
    def good(row: Optional[dict]) -> bool:
        return bool(row) and row.get("ok") is True and not row.get("stale")

    if good(nzbget):
        history.record("nzbget_mbps", nzbget.get("download_mbps"), now=now)
    speed = (speedtracker or {}).get("row")
    if good(speed) and speed.get("state", "ok") == "ok":
        at = speed_test_time(speed.get("ran_at"))
        if at is not None:
            history.record("speed_down_mbps", speed.get("download_mbps"), at=at)
    for row in arr_rows or []:
        name = str(row.get("name", "")).lower()
        if good(row) and f"arr_imports_{name}" in SERIES:
            history.record(f"arr_imports_{name}", row.get("imported_recent"), now=now)
    if good(calibre):
        history.record("calibre_books", calibre.get("books"), now=now)
    for row in linux_rows or []:
        # Only a reading that is current and has figures; an unreachable machine's old values are not kept.
        figures = row.get("figures") if isinstance(row, dict) else None
        if not isinstance(figures, dict) or row.get("stale") or row.get("status") not in ("up", "warning"):
            continue
        for kind, (_, key) in LINUX_KINDS.items():
            series = linux_series(kind, row.get("name"))
            if series:
                history.record(series, figures.get(key), now=now)
