"""Over-time figures for the host and VMs, read from Proxmox's own history.

Proxmox already keeps per-minute and 30-minute history (rrddata), so this app saves nothing.
Each series is read twice: AVERAGE for the line and average figure, MAX for the peak.
Rates (network, disk) come from Proxmox already as bytes per second, so no counter is subtracted
and a reboot cannot show as a spike here. A missing point stays None and becomes a gap, never zero.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

MB = 1_000_000  # 1 MB = 1,000,000 bytes, the unit shown in the charts

# key, label, unit, and how to get the value from one Proxmox row
HOST_SPECS: list[tuple[str, str, str]] = [
    ("cpu", "CPU", "%"),
    ("mem", "Memory", "%"),
    ("disk", "Disk I/O wait", "%"),
    ("net", "Network", "MB/s"),
]
VM_SPECS: list[tuple[str, str, str]] = [
    ("cpu", "CPU", "%"),
    ("mem", "Memory", "%"),
    ("disk", "Disk", "MB/s"),
    ("net", "Network", "MB/s"),
]


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _scaled(value: Any, factor: float) -> Optional[float]:
    n = _num(value)
    return None if n is None else n * factor


def _ratio(used: Any, total: Any) -> Optional[float]:
    u, t = _num(used), _num(total)
    if u is None or t is None or t <= 0:
        return None
    return 100.0 * u / t


def _pair_mb(a: Any, b: Any) -> Optional[float]:
    x, y = _num(a), _num(b)
    if x is None or y is None:
        return None
    return (x + y) / MB


def host_value(key: str, row: dict) -> Optional[float]:
    if key == "cpu":
        return _scaled(row.get("cpu"), 100)
    if key == "mem":
        return _ratio(row.get("memused"), row.get("memtotal"))
    if key == "disk":  # the host has no disk rate in Proxmox's history, only I/O wait
        return _scaled(row.get("iowait"), 100)
    if key == "net":
        return _pair_mb(row.get("netin"), row.get("netout"))
    return None


def vm_value(key: str, row: dict) -> Optional[float]:
    if key == "cpu":
        return _scaled(row.get("cpu"), 100)
    if key == "mem":
        return _ratio(row.get("mem"), row.get("maxmem"))
    if key == "disk":
        return _pair_mb(row.get("diskread"), row.get("diskwrite"))
    if key == "net":
        return _pair_mb(row.get("netin"), row.get("netout"))
    return None


def _time(row: Any) -> Optional[int]:
    if not isinstance(row, dict):
        return None
    t = _num(row.get("time"))
    return None if t is None else int(t)


def _r1(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 1)


def _metric(key: str, label: str, unit: str, getter: Callable[[str, dict], Optional[float]],
            avg_rows: list[dict], max_rows: list[dict], live: Optional[float]) -> dict:
    points = []
    for row in avg_rows:
        t = _time(row)
        if t is not None:
            points.append({"t": t, "v": _r1(getter(key, row))})
    values = [p["v"] for p in points if p["v"] is not None]
    peaks = [getter(key, r) for r in max_rows if _time(r) is not None]
    peaks = [p for p in peaks if p is not None]
    if not peaks:
        peaks = values
    average = sum(values) / len(values) if values else None
    saved_latest = values[-1] if values else None
    current = live if live is not None else saved_latest
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "points": points,
        "average": _r1(average),
        "peak": _r1(max(peaks)) if peaks else None,
        "current": _r1(current),
        # "live" when read from the status now, "saved" when it is the latest saved point
        "current_source": "live" if live is not None else ("saved" if saved_latest is not None else None),
    }


def build_history(subject: str, name: str, status: str, window: str,
                  avg_rows: Any, max_rows: Any, live: dict[str, Optional[float]]) -> dict:
    """Shape the answer for one subject. Bad or missing rows are treated as gaps, not errors."""
    avg = [r for r in (avg_rows or []) if isinstance(r, dict) and _time(r) is not None]
    mx = [r for r in (max_rows or []) if isinstance(r, dict) and _time(r) is not None]
    avg.sort(key=_time)
    mx.sort(key=_time)
    if subject == "host":
        specs, getter = HOST_SPECS, host_value
    else:
        specs, getter = VM_SPECS, vm_value
    metrics = [
        _metric(key, label, unit, getter, avg, mx, live.get(key))
        for key, label, unit in specs
    ]
    times = [_time(r) for r in avg]
    steps = sorted({b - a for a, b in zip(times, times[1:]) if b > a})
    return {
        "subject": subject,
        "name": name,
        "status": status,
        "range": window,
        "time_zone": "UTC",
        "step_seconds": steps[0] if steps else None,
        "metrics": metrics,
    }


def host_live(status: dict) -> dict[str, Optional[float]]:
    mem = status.get("memory") or {}
    return {
        "cpu": _scaled(status.get("cpu"), 100),
        "mem": _ratio(mem.get("used"), mem.get("total")),
        "disk": _scaled(status.get("wait"), 100),
        "net": None,
    }


def vm_live(status: dict) -> dict[str, Optional[float]]:
    return {
        "cpu": _scaled(status.get("cpu"), 100),
        "mem": _ratio(status.get("mem"), status.get("maxmem")),
        "disk": None,
        "net": None,
    }
