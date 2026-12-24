"""Size cap for the SQLite histories (#195). Oldest rows go first until the table is under its cap.

Only rows the store keeps can go: the newest point of each series and any open record (an outage still running)
are never removed, even when they are over the cap. Each cull is logged by the caller with how much went.
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Optional

MB = 1024 * 1024
DEFAULT_MB = 200  # the approved default for histories (issue #195 mock-up)
MAX_MB = 10240


def cap_bytes(text: Optional[str], default_mb: int = DEFAULT_MB) -> int:
    """The history cap in bytes. Missing text means the default; 0 means no cap; bad text means the default."""
    if text is None or not str(text).strip():
        return default_mb * MB
    try:
        value = int(str(text).strip())
    except ValueError:
        return default_mb * MB
    return value * MB if 0 < value <= MAX_MB else 0


def enforce(db: sqlite3.Connection, lock: threading.Lock, table: str, order: str, size_expr: str,
            protected: str, max_bytes: int, batch: int = 200) -> int:
    """Delete the oldest rows of ``table`` (ordered by ``order``) that are not ``protected`` until the total
    of ``size_expr`` is under ``max_bytes``. Returns how many rows were removed. 0 means no cap."""
    if max_bytes <= 0:
        return 0
    removed = 0
    with lock:
        total = db.execute(f"SELECT COALESCE(SUM({size_expr}), 0) FROM {table}").fetchone()[0]
        while total > max_bytes:
            rows = db.execute(f"SELECT rowid, {size_expr} FROM {table} WHERE NOT ({protected}) "
                              f"ORDER BY {order} LIMIT ?", (batch,)).fetchall()
            if not rows:
                break  # only protected rows are left: they stay, even over the cap
            for rowid, size in rows:
                if total <= max_bytes:
                    break  # stop as soon as the table is under its cap, even inside a batch
                db.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
                total -= size
                removed += 1
        db.commit()
    return removed


def first_kept(sizes: list[int], max_bytes: int, base: int = 0) -> int:
    """Index of the first record to keep, so that ``base`` plus the kept sizes fit in ``max_bytes``. The oldest go
    first and the newest record is always kept. 0 means no cap (or everything already fits)."""
    if max_bytes <= 0:
        return 0
    total = base + sum(sizes)
    start = 0
    while total > max_bytes and start < len(sizes) - 1:
        total -= sizes[start]
        start += 1
    return start
