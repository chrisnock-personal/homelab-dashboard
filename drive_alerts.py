"""Drive warnings (#19): one phone message when a drive fails its health check or goes over its temperature limit.

Pure logic, no network. Each SMART read is turned into readings per drive; `DriveState.apply` returns the changes
to send, and `DriveState.confirm` keeps a change as the drive's state only once its message was delivered. So a
failed send is tried again at the next check. A message goes out when a drive's set of problems changes (once per
change, not on every read).

Health comes from Proxmox's disk list, which keeps the text smartctl printed. A failing ATA or NVMe drive shows
`FAILED!` (with the exclamation mark) and a SAS drive can print a longer sentence, so anything other than a
healthy word is a problem, with the reported text in the message. `PASSED` and `OK` are healthy. `UNKNOWN`, an
empty value and `SMART Disabled` say nothing, so the drive keeps its previous state.

Temperature is read only when the SMART read was ok. A reason the read does not report is kept as it was, and
a drive whose read failed is never reported as recovered for a reason it did not report.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

HEALTH = "health"
TEMPERATURE = "temperature"
DRIVE_INTERVAL = 1800  # seconds; the same as the 30-minute SMART cache, so the drives are not asked more often than before
HEALTHY_WORDS = {"PASSED", "OK"}
NO_VERDICT_WORDS = {"", "UNKNOWN", "SMART DISABLED"}


@dataclass
class DriveState:
    """The problems each drive had at the last delivered message. Kept in memory: after a restart a drive that is
    still in trouble is reported once more."""
    active: dict[str, dict[str, str]] = field(default_factory=dict)  # device -> {reason: text}

    def apply(self, readings: dict[str, dict[str, Optional[str]]]) -> list[dict[str, Any]]:
        """readings: device -> {reason: text when there is a problem, None when the drive is fine for that reason}.
        A reason missing from a device's readings is unknown this time and is kept as it was.
        Returns the changes to send, each {"device", "event": "down" or "recovered", "text", "state"}. The new state
        is not kept yet: call `confirm` with each change once its message is delivered. A device whose problems did
        not change only gets its newest figures."""
        changes: list[dict[str, Any]] = []
        for device, reasons in readings.items():
            before = self.active.get(device, {})
            now = dict(before)
            for reason, text in reasons.items():
                if text is None:
                    now.pop(reason, None)
                else:
                    now[reason] = text
            if set(now) == set(before):
                if now:
                    self.active[device] = now  # the same problem: newer figures, no message
                continue
            if now:
                changes.append({"device": device, "event": "down", "state": now,
                                "text": "; ".join(now[r] for r in sorted(now))})
            else:
                changes.append({"device": device, "event": "recovered", "state": {},
                                "text": "back within limits"})
        return changes

    def confirm(self, change: dict[str, Any]) -> None:
        """Keep a change as the drive's state. Called only after its message was delivered."""
        if change["state"]:
            self.active[change["device"]] = dict(change["state"])
        else:
            self.active.pop(change["device"], None)


def health_reading(health: Any) -> Optional[tuple[str, Optional[str]]]:
    """(reason, text) for a health value from the disk list, or None when it says nothing.
    Healthy gives (HEALTH, None); a problem gives the value as Proxmox reports it."""
    if not isinstance(health, str):
        return None
    word = health.strip()
    verdict = word.upper()
    if verdict in HEALTHY_WORDS:
        return HEALTH, None
    if verdict in NO_VERDICT_WORDS:
        return None
    return HEALTH, f"health check reports {word}"


def readings_from(items: list[dict[str, Any]], default_host: Optional[str] = None) -> dict[str, dict[str, Optional[str]]]:
    """Turns the disk_smart items into readings. Health is used whatever the SMART read said, because a dying
    drive is a likely reason for the read to fail. Temperature is used only when the read was ok."""
    out: dict[str, dict[str, Optional[str]]] = {}
    for item in items:
        device = item.get("device")
        if not isinstance(device, str) or not device:
            continue
        if item.get("host") not in (None, default_host):  # the same path on another host is another drive
            device = f"{device} on {item.get('host_name') or item['host']}"
        reasons: dict[str, Optional[str]] = {}
        read = health_reading(item.get("health"))
        if read:
            reasons[read[0]] = read[1]
        if item.get("access") == "ok":
            state = item.get("temperature_state")
            temperature = item.get("temperature_c")
            if state == "over" and isinstance(temperature, (int, float)):
                limit = item.get("limit_c")
                reasons[TEMPERATURE] = f"{temperature} °C, over the {limit} °C limit"
            elif state == "ok":
                reasons[TEMPERATURE] = None
        out[device] = reasons
    return out
