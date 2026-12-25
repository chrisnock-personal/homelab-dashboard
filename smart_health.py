"""Per-disk SMART temperature, power-on hours and error counts (#19).

Read-only. Proxmox returns SMART for one disk at a time (GET /nodes/{node}/disks/smart?disk=<name>).
SATA disks come back as a list of attributes; NVMe and SAS disks come back as text. A disk that cannot be
read (403 refused, missing fields) is "not_reported", never a guess. Limits depend on the disk type.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# Warning limits in degrees Celsius (defaults from the approved mock-up; the owner can change them later).
LIMIT_C = {"nvme": 70, "ssd": 70, "hdd": 50}

# SATA attribute names (SMART ids 190/194 for temperature, 9 for power-on hours, 5/197/198 for errors).
_TEMP_NAMES = ("temperature_celsius", "airflow_temperature_cel", "temperature_case")
_HOURS_NAMES = ("power_on_hours",)
_ERROR_NAMES = ("reallocated_sector_ct", "current_pending_sector", "offline_uncorrectable")

_LEADING_INT = re.compile(r"-?\d+")
_NVME_TEMP = re.compile(r"Temperature:\s*(\d+)\s*Celsius", re.I)
_NVME_HOURS = re.compile(r"Power On Hours:\s*([\d,]+)", re.I)
_NVME_ERRORS = re.compile(r"Media and Data Integrity Errors:\s*([\d,]+)", re.I)
_SAS_TEMP = re.compile(r"Current Drive Temperature:\s*(\d+)\s*C", re.I)
_SAS_HOURS = re.compile(r"Accumulated power on time, hours:minutes\s+([\d,]+):", re.I)
_SAS_DEFECTS = re.compile(r"Elements in grown defect list:\s*([\d,]+)", re.I)


def disk_kind(connection: Optional[str], disk_type: Optional[str]) -> Optional[str]:
    """Map Proxmox's disk type to a limit group: nvme, ssd, hdd, or None when unknown."""
    text = f"{connection or ''} {disk_type or ''}".lower()
    if "nvme" in text:
        return "nvme"
    if "ssd" in text:
        return "ssd"
    if "hdd" in text or "rotational" in text:
        return "hdd"
    return None


def limit_for(kind: Optional[str]) -> Optional[int]:
    return LIMIT_C.get(kind) if kind else None


def _int_of(value: Any) -> Optional[int]:
    """The first whole number in a raw value such as "35 (Min/Max 20/50)" or 1234; None when there is none."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        match = _LEADING_INT.search(value.replace(",", ""))
        return int(match.group()) if match else None
    return None


def _from_attributes(attributes: list[Any]) -> dict[str, Any]:
    found: dict[str, Any] = {"temperature_c": None, "power_on_hours": None, "errors": {}}
    for item in attributes:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").lower()
        raw = item.get("raw", item.get("value"))
        if name in _TEMP_NAMES and found["temperature_c"] is None:
            found["temperature_c"] = _int_of(raw)
        elif name in _HOURS_NAMES:
            found["power_on_hours"] = _int_of(raw)
        elif name in _ERROR_NAMES:
            count = _int_of(raw)
            if count is not None:
                found["errors"][name] = count
    return found


def _from_text(text: str) -> dict[str, Any]:
    def grab(pattern: re.Pattern[str]) -> Optional[int]:
        match = pattern.search(text)
        return _int_of(match.group(1)) if match else None

    errors: dict[str, int] = {}
    nvme_errors = grab(_NVME_ERRORS)
    if nvme_errors is not None:
        errors["media_and_data_integrity_errors"] = nvme_errors
    defects = grab(_SAS_DEFECTS)
    if defects is not None:
        errors["grown_defect_list"] = defects
    temp = grab(_NVME_TEMP)
    if temp is None:
        temp = grab(_SAS_TEMP)
    hours = grab(_NVME_HOURS)
    if hours is None:
        hours = grab(_SAS_HOURS)
    return {"temperature_c": temp, "power_on_hours": hours, "errors": errors}


def parse(payload: Any) -> dict[str, Any]:
    """One disk's SMART reply, reduced to temperature, hours and error counts.

    state is "ok" when at least one value was read, otherwise "not_reported"."""
    if not isinstance(payload, dict):
        return {"state": "not_reported", "temperature_c": None, "power_on_hours": None, "errors": {}}
    attributes = payload.get("attributes")
    found = _from_attributes(attributes) if isinstance(attributes, list) else {"temperature_c": None, "power_on_hours": None, "errors": {}}
    text = payload.get("text")
    if isinstance(text, str) and (found["temperature_c"] is None or found["power_on_hours"] is None):
        from_text = _from_text(text)
        for key in ("temperature_c", "power_on_hours"):
            if found[key] is None:
                found[key] = from_text[key]
        if not found["errors"]:
            found["errors"] = from_text["errors"]
    has_value = found["temperature_c"] is not None or found["power_on_hours"] is not None or bool(found["errors"])
    return {"state": "ok" if has_value else "not_reported", **found}


def not_reported(reason: str) -> dict[str, Any]:
    return {"state": "not_reported", "reason": reason, "temperature_c": None, "power_on_hours": None, "errors": {}}


def temperature_state(temp: Optional[int], limit: Optional[int]) -> str:
    """"over" when at or above the limit, "ok" when below, "unknown" when either is missing."""
    if temp is None or limit is None:
        return "unknown"
    return "over" if temp >= limit else "ok"
