""""Full in about N days" for the system disk and storage pools, from Proxmox's own history.

Pure functions, nothing is stored. Rows come from rrddata (month, AVERAGE). The trend is the median slope
between daily values (Theil-Sen), and a single large write is taken out,
so it does not turn into a forecast. A change of size
or a big drop (a clean-up) starts the history again.
"""
from __future__ import annotations

from statistics import median
from typing import Any, Iterable, Optional

WINDOW_DAYS = 14
MIN_DAYS = 7
MIN_READING_DAYS = 5  # readings must fall on at least this many separate days, not just span MIN_DAYS
DAY = 86400
RESIZE = 0.01  # total changing by more than this starts again
DROP = 0.05  # used falling by more than this share of the total starts again
FAR_DAYS = 365


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and value != float("inf") and value >= 0 else None


def points(rows: Iterable[Any], used_key: str, total_key: str) -> list[tuple[float, float, float]]:
    """(time, used, total) for every row that has all three. Gaps are left out, never read as zero."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        at, used, total = _number(row.get("time")), _number(row.get(used_key)), _number(row.get(total_key))
        if at is not None and used is not None and total:
            out.append((at, used, total))
    return sorted(out)


def forecast(series: list[tuple[float, float, float]]) -> dict[str, Any]:
    """state is "full_in" (with days), "not_growing" or "short" (not enough history)."""
    if not series:
        return {"state": "short", "days": None, "basis_days": 0}
    newest = series[-1][0]
    recent = [p for p in series if p[0] >= newest - WINDOW_DAYS * DAY]
    start = 0
    for i in range(1, len(recent)):
        _, used, total = recent[i]
        _, before, old_total = recent[i - 1]
        if abs(total - old_total) > RESIZE * old_total or before - used > DROP * total:
            start = i
    recent = recent[start:]
    basis = int((recent[-1][0] - recent[0][0]) // DAY)
    if basis < MIN_DAYS:
        return {"state": "short", "days": None, "basis_days": basis}
    by_day: dict[int, list[tuple[float, float]]] = {}
    for at, used, _ in recent:
        by_day.setdefault(int((at - recent[0][0]) // DAY), []).append((at, used))
    if len(by_day) < MIN_READING_DAYS:
        return {"state": "short", "days": None, "basis_days": basis}
    daily = [(median(p[0] for p in group), median(p[1] for p in group)) for _, group in sorted(by_day.items())]
    # A one-off large write (a big step, far above the usual daily change) is taken out of the trend.
    total = recent[-1][2]
    steps = [b[1] - a[1] for a, b in zip(daily, daily[1:])]
    usual = median(steps) if steps else 0.0
    shift, level = 0.0, [daily[0]]
    for (at, used), step in zip(daily[1:], steps):
        if step > DROP * total and step > 5 * max(usual, 0.0):
            shift += step - usual
        level.append((at, used - shift))
    daily = level
    slopes = [(b[1] - a[1]) / (b[0] - a[0]) * DAY
              for i, a in enumerate(daily) for b in daily[i + 1:] if b[0] > a[0]]
    slope = median(slopes) if slopes else 0.0
    _, used, total = recent[-1]
    # Under 1 MB a day is noise, not growth.
    if slope < 1_000_000:
        return {"state": "not_growing", "days": None, "basis_days": basis}
    days = max(0, int((total - used) / slope + 1e-6))
    return {"state": "full_in", "days": min(days, FAR_DAYS + 1), "basis_days": basis}
