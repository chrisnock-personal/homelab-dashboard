"""Drive warnings (#19): one phone message when a drive fails its health check or goes over its temperature limit.

Pure logic, no network. Each SMART read is turned into readings per drive; `DriveState.apply` returns only the
changes to send. A message goes out when a drive's set of problems changes (once per change, not on every read).
A drive whose read failed, was refused, or has no value this time keeps its previous state: an unreadable drive
is never reported as recovered. A reason the read does not report (for example no temperature) is also left as it was.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

HEALTH = "health"
TEMPERATURE = "temperature"
DRIVE_INTERVAL = 1800  # seconds; the same as the 30-minute SMART cache, so the drives are not asked more often than before


@dataclass
class DriveState:
    """The problems each drive had at the last check. Kept in memory: after a restart a drive that is still in
    trouble is reported once more."""
    active: dict[str, dict[str, str]] = field(default_factory=dict)  # device -> {reason: text}

    def apply(self, readings: dict[str, dict[str, Optional[str]]]) -> list[dict[str, str]]:
        """readings: device -> {reason: text when there is a problem, None when the drive is fine for that reason}.
        A reason missing from a device's readings is unknown this time and is kept as it was.
        Returns the changes to send, each {"device", "event": "down" or "recovered", "text"}."""
        changes: list[dict[str, str]] = []
        for device, reasons in readings.items():
            before = self.active.get(device, {})
            now = dict(before)
            for reason, text in reasons.items():
                if text is None:
                    now.pop(reason, None)
                else:
                    now[reason] = text
            if now:
                self.active[device] = now  # the newest figures are kept, but only a change of problem sends a message
            else:
                self.active.pop(device, None)
            if set(now) == set(before):
                continue
            if now:
                changes.append({"device": device, "event": "down", "text": "; ".join(now[r] for r in sorted(now))})
            else:
                changes.append({"device": device, "event": "recovered", "text": "back within limits"})
        return changes


def readings_from(items: list[dict[str, Any]]) -> dict[str, dict[str, Optional[str]]]:
    """Turns the disk_smart items into readings. A drive whose read was not ok gives no readings at all."""
    out: dict[str, dict[str, Optional[str]]] = {}
    for item in items:
        device = item.get("device")
        if not isinstance(device, str) or not device or item.get("access") != "ok":
            continue
        reasons: dict[str, Optional[str]] = {}
        health = item.get("health")
        if isinstance(health, str) and health.strip():
            reasons[HEALTH] = "health check reports FAILED" if health.strip().upper() == "FAILED" else None
        state = item.get("temperature_state")
        temperature = item.get("temperature_c")
        if state == "over" and isinstance(temperature, (int, float)):
            limit = item.get("limit_c")
            reasons[TEMPERATURE] = f"{temperature} °C, over the {limit} °C limit"
        elif state == "ok":
            reasons[TEMPERATURE] = None
        out[device] = reasons
    return out
