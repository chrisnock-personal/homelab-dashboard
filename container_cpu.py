"""How busy a container is now, from two readings of its total processor time.

`podman stats --no-stream` gives the average since the container started, so a container that has just
become busy still looks idle. The total (`cpu_time`) grows with use: the growth between two readings,
divided by the time between them, is the use now. 100% is one processor core, as in `podman stats`.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Optional

MIN_SECONDS = 4.0  # shorter gaps, such as from two open pages, give a jumpy figure
MAX_SECONDS = 120.0  # longer gaps, such as after the page was closed, are not "now"

_PART = re.compile(r"(\d+(?:\.\d+)?)(h|ms|us|µs|μs|ns|m|s)")
_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ns": 1e-9}


def parse_cpu_time(value: Any) -> Optional[float]:
    """Seconds from Podman's form, such as "1h2m3.5s" or "384.342ms". None if it is anything else."""
    text = str(value or "").strip()
    parts = _PART.findall(text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None
    return sum(float(number) * _SECONDS[unit] for number, unit in parts)


def parse_uptime(value: str) -> Optional[float]:
    """The first number in /proc/uptime: a clock on the host that is not changed by time corrections."""
    try:
        return float(value.split()[0])
    except (IndexError, ValueError):
        return None


class CpuMeter:
    """Remembers the last reading of each host's containers. In memory only."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hosts: dict[str, dict[str, tuple[float, float, Optional[float]]]] = {}

    def update(self, host: str, clock: Optional[float], totals: dict[str, float]) -> dict[str, Optional[float]]:
        """Percent for each container, or None where there is nothing recent to compare with."""
        if clock is None:
            return dict.fromkeys(totals)
        with self._lock:
            before = self._hosts.get(host, {})
            kept: dict[str, tuple[float, float, Optional[float]]] = {}
            for key, total in totals.items():
                old = before.get(key)
                kept[key] = (clock, total, None)
                if old is None:
                    continue
                gap, used = clock - old[0], total - old[1]
                if abs(gap) < MIN_SECONDS and used >= 0:
                    kept[key] = old
                elif MIN_SECONDS <= gap <= MAX_SECONDS and used >= 0:
                    kept[key] = (clock, total, round(used / gap * 100, 1))
            self._hosts[host] = kept
            return {key: reading[2] for key, reading in kept.items()}
