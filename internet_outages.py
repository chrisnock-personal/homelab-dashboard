"""Internet outage log (#167): is the line down, and for how long.

Every minute the server tries a TCP connection to each configured address (port 443). One address failing is not
an outage. An outage starts when every address has failed in two rounds in a row, and ends at the first round in
which any address answers. Only those changes are stored, with their start and end times, for 30 days.
Off unless INTERNET_CHECK_TARGETS is set. Only addresses and times are stored: no page content, no secrets.
"""

from __future__ import annotations

import re
import socket
import sqlite3
import threading
from pathlib import Path
from typing import Callable, Optional

import history_cap

DAY = 86400
KEEP_DAYS = 30
PROBE_PORT = 443
PROBE_TIMEOUT = 5
CONFIRM_ROUNDS = 2
# Rounds run every minute. A longer gap means checks were not running (server down, checks off, addresses changed),
# so an open outage cannot be known to still be going: it is dropped, not ended with a made-up time.
GAP_SECONDS = 180
MAX_TARGETS = 5
_TARGET = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def parse_targets(text: str) -> list[str]:
    """The addresses from the settings: host names or IPv4 addresses, comma separated. Empty means checks are off."""
    found: list[str] = []
    for part in (text or "").split(","):
        name = part.strip()
        if not name:
            continue
        if not _TARGET.match(name) or name.startswith("-"):
            raise ValueError(f"'{name}' is not a host name or address (no http:// and no port)")
        if name not in found:
            found.append(name)
    if len(found) > MAX_TARGETS:
        raise ValueError(f"Use at most {MAX_TARGETS} addresses")
    return found


def probe(host: str) -> bool:
    """One TCP connection attempt. True if it opens. Nothing is sent."""
    try:
        with socket.create_connection((host, PROBE_PORT), timeout=PROBE_TIMEOUT):
            return True
    except OSError:
        return False


class OutageLog:
    def __init__(self, path: Path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS outages (id INTEGER PRIMARY KEY, started INTEGER NOT NULL, ended INTEGER)")
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        self._db.commit()

    def last_round(self) -> Optional[int]:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'last_round'").fetchone()
        return row[0] if row else None

    def set_last_round(self, at: int) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_round', ?)", (int(at),))
            # The first round ever recorded: days before it are "no data" on the card, not healthy (#184).
            self._db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('first_round', ?)", (int(at),))
            self._db.commit()

    def first_round(self) -> Optional[int]:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'first_round'").fetchone()
        return row[0] if row else None

    def drop_open(self) -> None:
        """Forget an outage that is still open when its end cannot be known (checks stopped or addresses changed)."""
        with self._lock:
            self._db.execute("DELETE FROM outages WHERE ended IS NULL")
            self._db.commit()

    def open_outage(self) -> Optional[tuple[int, int]]:
        with self._lock:
            row = self._db.execute("SELECT id, started FROM outages WHERE ended IS NULL ORDER BY started DESC LIMIT 1").fetchone()
        return (row[0], row[1]) if row else None

    def start(self, at: int) -> int:
        with self._lock:
            cursor = self._db.execute("INSERT INTO outages (started, ended) VALUES (?, NULL)", (int(at),))
            self._db.commit()
            return cursor.lastrowid

    def end(self, outage_id: int, at: int) -> None:
        with self._lock:
            self._db.execute("UPDATE outages SET ended = ? WHERE id = ? AND ended IS NULL", (int(at), outage_id))
            self._db.commit()

    def bytes_used(self) -> int:
        """The size the cap measures: 24 bytes per outage row (same as prune). See ServiceHistory.bytes_used."""
        with self._lock:
            return int(self._db.execute("SELECT COALESCE(SUM(24), 0) FROM outages").fetchone()[0])

    def prune(self, now: float, max_bytes: int = 0) -> int:
        """Drop outages that ended more than KEEP_DAYS ago, then the oldest finished ones over the size cap.
        An outage still running is never removed. Returns how many the size cap removed."""
        with self._lock:
            self._db.execute("DELETE FROM outages WHERE ended IS NOT NULL AND ended < ?", (int(now - KEEP_DAYS * DAY),))
            self._db.commit()
        return history_cap.enforce(self._db, self._lock, "outages", "started", "24",
                                   "ended IS NULL", max_bytes)

    def recent(self, now: float) -> list[tuple[int, int, Optional[int]]]:
        """Outages that started in the last KEEP_DAYS, newest first: (id, started, ended or None)."""
        with self._lock:
            rows = self._db.execute("SELECT id, started, ended FROM outages WHERE started >= ? ORDER BY started DESC",
                                    (int(now - KEEP_DAYS * DAY),)).fetchall()
        return [(i, s, e) for i, s, e in rows]

    def last_end(self) -> Optional[int]:
        with self._lock:
            row = self._db.execute("SELECT MAX(ended) FROM outages WHERE ended IS NOT NULL").fetchone()
        return row[0] if row and row[0] is not None else None

    def close(self) -> None:
        with self._lock:
            self._db.close()


class Monitor:
    """Turns rounds of probe results into outage changes. The start of an outage is the first failed round."""

    def __init__(self, log: OutageLog, targets: list[str]):
        self.log = log
        self.targets = list(targets)
        self._fails = 0
        self._streak_started: Optional[int] = None
        self.last_check: Optional[int] = None
        self.failing = 0  # addresses that failed in the last round (#184: shown as Checking, not as an outage)

    def round(self, now: int, results: dict[str, bool]) -> None:
        self.last_check = now
        self.failing = sum(1 for ok in results.values() if not ok)
        if not results:
            return
        previous = self.log.last_round()
        self.log.set_last_round(now)
        if previous is not None and now - previous > GAP_SECONDS:
            self.log.drop_open()
            self._fails = 0
            self._streak_started = None
        if any(results.values()):
            self._fails = 0
            self._streak_started = None
            open_outage = self.log.open_outage()
            if open_outage:
                self.log.end(open_outage[0], now)
            return
        self._fails += 1
        if self._fails == 1:
            self._streak_started = now
        if self._fails >= CONFIRM_ROUNDS and self.log.open_outage() is None:
            self.log.start(self._streak_started if self._streak_started is not None else now)

    def run(self, now: int, probe_fn: Callable[[str], bool] = probe) -> None:
        self.round(now, {host: probe_fn(host) for host in self.targets})


def state_of(log: OutageLog, now: float, last_check: Optional[int], failing: int = 0) -> dict:
    """What the card shows: down since, or up since, plus the outages of the last 30 days. 'failing' is how many
    addresses failed in the last round; 'watch_since' is the first round ever recorded (None before any)."""
    rows = log.recent(now)
    open_outage = log.open_outage()
    if open_outage:
        state, since = "down", open_outage[1]
    else:
        state, since = "up", log.last_end()
    return {
        "state": state, "since": since, "last_check": last_check, "keep_days": KEEP_DAYS,
        "failing": failing, "watch_since": log.first_round(),
        "outages": [{"started": s, "ended": e, "seconds": (e - s) if e is not None else None} for _, s, e in rows],
    }
