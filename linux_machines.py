"""Standalone Linux machines (not Proxmox guests) read over SSH (#113).

Each machine has a low-rights user whose key is forced to run `lab-report` (tools/lab_report.py).
The dashboard only sends that one command and reads one JSON object back. The reply is untrusted:
it is size-capped, every field is type-checked, and a field that is missing or wrong is shown as
not available (None), never as 0.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

log = logging.getLogger("homelab.linux")

REPORT_COMMAND = "lab-report"
MAX_REPLY = 16_384  # bytes; a normal report is a few kilobytes
REPORT_TIMEOUT_S = 10.0  # the whole SSH round trip
CACHE_S = 30.0  # an answer is reused this long
FAILS_BEFORE_UNREACHABLE = 2  # the existing card rule
STALE_LISTS_S = 3 * 24 * 3600  # package lists older than this are shown as stale
MAX_DISKS = 50
MAX_UNITS = 50
WARN_DISK_PCT = 90
WARN_TEMP_C = 80

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
TARGET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}@[A-Za-z0-9._:-]{1,253}$")


def parse_machines(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """LINUX_MACHINES: name|user@address, comma separated. Returns the valid machines and a plain message per bad entry."""
    machines, problems, names = [], [], set()
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, target = part.partition("|")
        name, target = name.strip(), target.strip()
        if not sep or not NAME_RE.match(name) or not TARGET_RE.match(target):
            problems.append(f"'{part}' is not name|user@address (letters, digits, dots, dashes)")
            continue
        if name in names:
            problems.append(f"'{name}' is listed twice; the second entry is not used")
            continue
        names.add(name)
        machines.append((name, target))
    return machines, problems


class ReportError(ValueError):
    """The reply is not a report: the card says so and keeps the last good figures."""


def _num(value: Any, low: float, high: float, integer: bool = False) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not low <= value <= high:
        return None
    return int(value) if integer else round(float(value), 1)


def _text(value: Any, limit: int = 200) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch for ch in value if ch.isprintable())[:limit].strip()
    return cleaned or None


def check_report(raw: str) -> dict[str, Any]:
    """One reply from lab-report, checked. Bad or missing fields become None; a reply that is not a report raises ReportError."""
    if len(raw.encode("utf-8", "replace")) > MAX_REPLY:
        raise ReportError("the report is too large")
    try:
        data = json.loads(raw)
    except ValueError:
        raise ReportError("the report is not JSON")
    if not isinstance(data, dict) or data.get("v") != 1:
        raise ReportError("the report is not version 1")

    disks = []
    for d in data.get("disks") if isinstance(data.get("disks"), list) else []:
        if isinstance(d, dict) and _text(d.get("mount"), 200):
            size, used = _num(d.get("size_kb"), 0, 1e12, True), _num(d.get("used_kb"), 0, 1e12, True)
            if size and used is not None:
                disks.append({"mount": _text(d.get("mount")), "size_kb": size, "used_kb": min(used, size)})
        if len(disks) >= MAX_DISKS:
            break

    units = None  # None: the list is missing, so the count is not known (never 0)
    if isinstance(data.get("failed_units"), list):
        units = []
        for u in data["failed_units"]:
            if _text(u):
                units.append(_text(u))
            if len(units) >= MAX_UNITS:
                break

    upd = data.get("updates") if isinstance(data.get("updates"), dict) else None
    updates = None
    if upd is not None:
        updates = {
            "count": _num(upd.get("count"), 0, 100000, True),
            "security": _num(upd.get("security"), 0, 100000, True),
            "checked_at": _num(upd.get("checked_at"), 0, 4e10),
            "lists_at": _num(upd.get("lists_at"), 0, 4e10),
        }

    reboot = data.get("reboot_required")
    os_info = data.get("os") if isinstance(data.get("os"), dict) else {}
    return {
        "os": " ".join(p for p in (_text(os_info.get("id"), 40), _text(os_info.get("version"), 40)) if p) or None,
        "uptime_s": _num(data.get("uptime_s"), 0, 4e9, True),
        "cpu_pct": _num(data.get("cpu_pct"), 0, 100),
        "mem_total_kb": _num(data.get("mem_total_kb"), 0, 1e12, True),
        "mem_avail_kb": _num(data.get("mem_avail_kb"), 0, 1e12, True),
        "disks": disks,
        "temp_c": _num(data.get("temp_c"), 1, 130),
        "failed_units": units,
        "updates": updates,
        "reboot_required": reboot if isinstance(reboot, bool) else None,
    }


def assess(report: dict[str, Any]) -> tuple[str, list[str]]:
    """Up, or Warning with the reasons in words. A value that is not available is not a warning."""
    reasons = []
    if report.get("disks"):
        worst = max(report["disks"], key=lambda d: d["used_kb"] / d["size_kb"])
        pct = round(100 * worst["used_kb"] / worst["size_kb"])
        if pct >= WARN_DISK_PCT:
            reasons.append(f"disk {worst['mount']} {pct}% full")
    if report.get("failed_units"):
        n = len(report["failed_units"])
        reasons.append(f"{n} failed service{'s' if n != 1 else ''}")
    if report.get("reboot_required"):
        reasons.append("reboot needed")
    updates = report.get("updates") or {}
    if updates.get("security"):
        reasons.append(f"{updates['security']} security update{'s' if updates['security'] != 1 else ''}")
    if report.get("temp_c") is not None and report["temp_c"] >= WARN_TEMP_C:
        reasons.append(f"temperature {report['temp_c']:g} C")
    return ("warning" if reasons else "up"), reasons


def figures(report: dict[str, Any]) -> dict[str, Any]:
    """The values the card shows. None means not available."""
    total, avail = report.get("mem_total_kb"), report.get("mem_avail_kb")
    mem_pct = round(100 * (total - avail) / total, 1) if total and avail is not None and avail <= total else None
    disks = report.get("disks") or []
    root = next((d for d in disks if d["mount"] == "/"), None)
    disk_pct = round(100 * root["used_kb"] / root["size_kb"]) if root else None
    updates = report.get("updates") or {}
    return {
        "cpu_pct": report.get("cpu_pct"),
        "mem_pct": mem_pct,
        "disk_pct": disk_pct,
        "temp_c": report.get("temp_c"),
        "uptime_s": report.get("uptime_s"),
        "failed": len(report["failed_units"]) if report.get("failed_units") is not None else None,
        "updates": updates.get("count"),
        "security": updates.get("security"),
        "lists_stale": bool(updates.get("lists_at") and time.time() - updates["lists_at"] > STALE_LISTS_S),
        "os": report.get("os"),
    }


class LinuxMachineReader:
    """Reads every machine in parallel, reuses an answer for CACHE_S, and keeps the last good figures."""

    def __init__(self, machines: list[tuple[str, str]], run_ssh: Callable[..., str],
                 clock: Callable[[], float] = time.time):
        self.machines = list(machines)
        self.run_ssh = run_ssh
        self.clock = clock
        self.cache: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def read_all(self) -> list[dict[str, Any]]:
        if not self.machines:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(self.machines))) as pool:
            return list(pool.map(self.read_one, self.machines))

    def read_one(self, machine: tuple[str, str]) -> dict[str, Any]:
        name, target = machine
        now = self.clock()
        with self.lock:
            entry = self.cache.get(name)
        if entry is None or now - entry["checked"] >= CACHE_S:
            entry = self._fetch(name, target, entry, now)
            with self.lock:
                self.cache[name] = entry
        return self._view(name, entry)

    def _fetch(self, name: str, target: str, previous: Optional[dict[str, Any]], now: float) -> dict[str, Any]:
        try:
            report = check_report(self.run_ssh(target, REPORT_COMMAND, REPORT_TIMEOUT_S))
            return {"checked": now, "good": now, "report": report, "fails": 0, "error": None}
        except Exception as exc:  # the cause goes to the log; the card says what the user can do
            log.warning("linux machine %s: %s", name, exc)
            fails = (previous or {}).get("fails", 0) + 1
            kept = previous or {}
            reason = str(exc) if isinstance(exc, ReportError) else "not answering"
            return {"checked": now, "good": kept.get("good"), "report": kept.get("report"),
                    "fails": fails, "error": reason}

    def _view(self, name: str, entry: dict[str, Any]) -> dict[str, Any]:
        report, fails = entry.get("report"), entry.get("fails", 0)
        if report is None:
            return {"name": name, "status": "unreachable", "reasons": [], "figures": None,
                    "at": None, "stale": True, "error": entry.get("error") or "not answering"}
        if fails >= FAILS_BEFORE_UNREACHABLE:
            return {"name": name, "status": "unreachable", "reasons": [], "figures": figures(report),
                    "at": entry.get("good"), "stale": True, "error": "not answering; last values"}
        status, reasons = assess(report)
        return {"name": name, "status": status, "reasons": reasons, "figures": figures(report),
                "at": entry.get("good"), "stale": fails > 0, "error": None}


def parse_vm_links(text: str) -> dict[str, str]:
    """LINUX_VM_LINKS: machine=vm, comma separated (#217). Returns {machine: vm} with lower-cased keys.
    Bad entries are skipped here; the Settings check refuses them when saved."""
    links: dict[str, str] = {}
    for part in (text or "").split(","):
        machine, sep, vm = part.partition("=")
        machine, vm = machine.strip(), vm.strip()
        if sep and NAME_RE.match(machine) and NAME_RE.match(vm):
            links[machine.lower()] = vm.lower()
    return links

