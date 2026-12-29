"""What changed since your last visit (#21): a small server-side log of changes to VMs, containers, backups and sources.

Every minute the dashboard takes a snapshot and compares it with the one before. The result is kept in
changes.json (atomic write, capped by age and count). Rules that keep the list honest:
- A source that could not be read is not "all VMs stopped": its items keep their last known state and no change is written for them.
- After a gap (the dashboard was not checking for a while) one "gap" line is written and no item changes are guessed.
- The first snapshot only records the starting state; it writes no changes.
Only names, states and times are stored. No address, token or log text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import history_cap

log = logging.getLogger("homelab-dashboard")

KEEP_DAYS = 14
MAX_EVENTS = 300
GAP_SECONDS = 360            # a gap longer than 3 polls of two minutes each
GROUP_SECONDS = 600          # service up/down lines inside 10 minutes become one line
MAX_TEXT = 120

# Each kind: (word shown, level). level: "bad", "good" or "info".
KINDS = {
    "stopped": ("Stopped", "bad"),
    "started": ("Started", "good"),
    "restarted": ("Restarted", "info"),
    "new": ("New", "info"),
    "removed": ("Removed", "info"),
    "backup_failed": ("Backup failed", "bad"),
    "backup_old": ("Backup out of date", "bad"),
    "source_down": ("Could not be read", "bad"),
    "source_up": ("Answers again", "good"),
    "gap": ("Not checked", "info"),
    "service_down": ("Offline", "bad"),
    "service_up": ("Back online", "good"),
}

TARGETS = {"vm": "#vms", "container": "#containers", "backup": "#vms", "service": "#services"}


def _clip(value: Any) -> str:
    return str(value if value is not None else "")[:MAX_TEXT]


def _when(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M")


# ---- snapshot ------------------------------------------------------------------------------

def build_snapshot(prev: Optional[dict[str, Any]], vms: Iterable[dict[str, Any]], containers: Iterable[dict[str, Any]],
                   backups: Optional[Iterable[dict[str, Any]]], sources: dict[str, bool]) -> dict[str, Any]:
    """The state now. vms: rows with host, vmid, name, status, uptime, type ("lxc" or qemu). containers: rows with host, name, status.
    backups: rows with vmid, state, failed (None when the backup list could not be read this time).
    sources: {"pve:<host>": True/False, "lxc:<host>": True/False, "podman:<host>": True/False}. QEMU VMs and LXC
    containers are separate sources, so an unreadable LXC list does not hide VM changes. A False source keeps its
    previous items. `read` lists the sources that have been readable at least once; nothing is "new" for the others."""
    prev = prev or {}
    vm_now = {f"{v['host']}/{v['vmid']}": {"host": v["host"], "name": _clip(v.get("name")), "running": v.get("status") == "running",
                                          "uptime": int(v.get("uptime") or 0),
                                          "src": f"lxc:{v['host']}" if v.get("type") == "lxc" else f"pve:{v['host']}"} for v in vms}
    ct_now = {f"{c['host']}/{c['name']}": {"host": c["host"], "name": _clip(c["name"]), "running": c.get("status") == "running",
                                          "src": f"podman:{c['host']}"} for c in containers}
    if backups is None:
        bk_now = dict(prev.get("backups", {}))
    else:
        # The main host keeps the bare VM id as its key (older snapshots use it); an extra host is host/VM id,
        # because two hosts can use the same VM id. A host that could not be read has no VM id: its last rows stay.
        bk_now = {}
        unreadable = set()
        for b in backups:
            if b.get("vmid") is None:
                if b.get("host"):
                    unreadable.add(b["host"])
                continue
            key = backup_key(b.get("host"), b["vmid"])
            bk_now[key] = {"state": b["state"], "failed": bool(b.get("failed")), "host": b.get("host"), "vmid": b["vmid"]}
        for key, item in prev.get("backups", {}).items():
            if item.get("host") in unreadable and key not in bk_now:
                bk_now[key] = item
    # Items of a source that could not be read keep their last known state.
    for key, src_state in (("vms", vm_now), ("containers", ct_now)):
        for k, item in prev.get(key, {}).items():
            if not sources.get(item["src"], True) and k not in src_state:
                src_state[k] = item
    read = set(_read_before(prev)) | {src for src, ok in sources.items() if ok}
    return {"vms": vm_now, "containers": ct_now, "backups": bk_now, "sources": dict(sources), "read": sorted(read)}


def _read_before(snapshot: dict[str, Any]) -> set[str]:
    """Sources readable in an earlier snapshot. Snapshots from before `read` existed count the ones read then."""
    if "read" in snapshot:
        return set(snapshot["read"])
    return {src for src, ok in (snapshot.get("sources") or {}).items() if ok}


def backup_key(host: Optional[str], vmid: Any) -> str:
    """Snapshot key of a backup row: the bare VM id on the main host, host/VM id on an extra host."""
    return str(vmid) if not host else f"{host}/{vmid}"


def backup_label(host: Optional[str], vmid: Any) -> str:
    return f"VM {vmid}" if not host else f"VM {vmid} on {host}"


def diff(prev: dict[str, Any], now: dict[str, Any], t: float) -> list[dict[str, Any]]:
    """The changes between two snapshots. Items of a source that is unreadable now write nothing."""
    out: list[dict[str, Any]] = []
    read_before = _read_before(prev)

    def add(kind: str, target_kind: str, subject: str, detail: str = "") -> None:
        out.append({"time": t, "kind": kind, "target": TARGETS[target_kind], "subject": _clip(subject), "detail": _clip(detail)})

    for src, ok in now["sources"].items():
        if src in prev["sources"] and prev["sources"][src] != ok:
            kind, label = src.split(":", 1)
            if ok and src not in read_before:
                continue  # first answer from a source never read: nothing was lost, so no "Answers again"
            if kind == "podman":
                subject, target_kind = label, "container"
            else:
                subject, target_kind = (f"{label} LXC containers" if kind == "lxc" else label), "vm"
            add("source_up" if ok else "source_down", target_kind, subject, "")

    for key, item in now["vms"].items():
        if not now["sources"].get(item["src"], True):
            continue
        before = prev["vms"].get(key)
        if before is None:
            if item["src"] in read_before:  # a source never read before has no "new" items yet
                add("new", "vm", item["name"])
            continue
        if before["running"] and not item["running"]:
            add("stopped", "vm", item["name"])
        elif item["running"] and not before["running"]:
            add("started", "vm", item["name"])
        elif item["running"] and item["uptime"] < before["uptime"]:
            add("restarted", "vm", item["name"])
    for key, item in prev["vms"].items():
        if key not in now["vms"] and now["sources"].get(item["src"], True):
            add("removed", "vm", item["name"])

    for key, item in now["containers"].items():
        if not now["sources"].get(item["src"], True):
            continue
        before = prev["containers"].get(key)
        if before is None:
            if item["src"] in read_before:
                add("new", "container", item["name"])
            continue
        if before["running"] and not item["running"]:
            add("stopped", "container", item["name"])
        elif item["running"] and not before["running"]:
            add("started", "container", item["name"])
    for key, item in prev["containers"].items():
        if key not in now["containers"] and now["sources"].get(item["src"], True):
            add("removed", "container", item["name"])

    for key, item in now["backups"].items():
        before = prev["backups"].get(key)
        if before is None:
            continue
        label = backup_label(item.get("host"), item.get("vmid", key))
        if before["state"] == "ok" and item["state"] in ("warn", "bad"):
            add("backup_old", "backup", label)
        if not before["failed"] and item["failed"]:
            add("backup_failed", "backup", label)
    return out


# ---- Proxmox task history (#21) ------------------------------------------------------------
# Only finished VM power tasks that ended OK. A failed start, or one still running, is not a change.
TASK_KINDS = {"qmstart": "started", "qmstop": "stopped", "qmshutdown": "stopped", "qmreboot": "restarted"}
TASKS_SEEN_KEPT = 500        # task IDs remembered, so a task is written once


def task_events(rows: Optional[Iterable[dict[str, Any]]], names: dict[str, str], t: float,
                seen: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Change lines for finished Proxmox tasks not seen before. `rows` is None when the task list could not be read:
    then nothing is written and the seen list stays as it was. `names` maps a VM ID to its name; unknown IDs show as "VM <id>"."""
    if rows is None:
        return [], list(seen)
    feed = list(rows)
    # Remember at least four times the feed, so a busy interval cannot push a still-listed task out of the list (#21).
    keep = max(TASKS_SEEN_KEPT, 4 * len(feed))
    known = set(seen)
    out: list[dict[str, Any]] = []
    for row in feed:
        upid = str(row.get("upid") or "")
        if not upid or upid in known:
            continue
        if not row.get("endtime"):
            continue  # still running: not remembered, so it is written when it finishes
        known.add(upid)
        seen = seen + [upid]
        kind = TASK_KINDS.get(str(row.get("type") or ""))
        if kind is None or row.get("status") != "OK":
            continue
        vmid = str(row.get("id") or "")
        if not vmid:
            continue
        when = row.get("endtime") or row.get("starttime") or t
        out.append({"time": float(when), "kind": kind, "target": TARGETS["vm"],
                    "subject": _clip(names.get(vmid, f"VM {vmid}")), "detail": ""})
    return out, seen[-keep:]


# ---- store ---------------------------------------------------------------------------------

class ChangeStore:
    """changes.json: the last snapshot, when it was taken, and the recent changes. Atomic writes, never raises on read errors."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time, keep_days: int = KEEP_DAYS, max_events: int = MAX_EVENTS):
        self.path = Path(path)
        self._clock = clock
        self._keep = keep_days * 86400
        self._max = max_events
        self.max_bytes = 0  # the size cap in bytes for the whole file; 0 means no size cap (#195)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        empty: dict[str, Any] = {"last_poll": None, "snapshot": None, "events": []}
        if not self.path.exists():
            return empty
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("events"), list):
                raise ValueError("bad shape")
            return {"last_poll": data.get("last_poll"), "snapshot": data.get("snapshot"),
                    "events": [e for e in data["events"] if isinstance(e, dict) and "time" in e and "kind" in e]}
        except (OSError, ValueError, TypeError):
            log.warning("changes.json could not be read; starting again")
            return empty

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._load()

    def save(self, snapshot: dict[str, Any], t: float, events: list[dict[str, Any]]) -> None:
        with self._lock:
            data = self._load()
            cutoff = t - self._keep
            kept = [e for e in data["events"] if e["time"] >= cutoff] + events
            kept = kept[-self._max:]
            base = len(json.dumps({"last_poll": t, "snapshot": snapshot, "events": []}, separators=(",", ":")))
            sizes = [len(json.dumps(e, separators=(",", ":"))) + 1 for e in kept]
            start = history_cap.first_kept(sizes, self.max_bytes, base)
            if start:
                log.info("changes: %d oldest entries removed to stay under the size cap", start)
            self._write({"last_poll": t, "snapshot": snapshot, "events": kept[start:]})

    def events(self, since: float, now: float) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load()
        cutoff = max(since, now - self._keep)
        return [e for e in data["events"] if e["time"] > cutoff]


# ---- watcher -------------------------------------------------------------------------------

class ChangeWatcher:
    """Takes a snapshot and writes the changes. `collect` returns the rows for one poll (see build_snapshot)."""

    def __init__(self, store: ChangeStore, collect: Callable[[], dict[str, Any]], clock: Callable[[], float] = time.time,
                 interval: float = 120.0, gap_seconds: float = GAP_SECONDS):
        self.store = store
        self._collect = collect
        self._clock = clock
        self.interval = interval
        self._gap = gap_seconds

    def poll_once(self) -> list[dict[str, Any]]:
        """One snapshot. Returns the changes it wrote. A failed read of the whole poll writes nothing."""
        data = self._collect()
        t = self._clock()
        state = self.store.state()
        last_snapshot, last = state["snapshot"], state["last_poll"]
        prev = last_snapshot
        events: list[dict[str, Any]] = []
        if prev is None:
            pass  # first snapshot: record the starting state only
        elif last is not None and t - last > self._gap:
            events = [{"time": t, "kind": "gap", "target": None, "subject": "",
                       "detail": f"The dashboard was not checking from {_when(last)} to {_when(t)}. Changes in that time are not shown."}]
            prev = None  # no item changes are guessed across the gap
        # Items of an unreadable source are carried over from the last snapshot even across a gap.
        snapshot = build_snapshot(last_snapshot, data.get("vms", []), data.get("containers", []), data.get("backups"), data["sources"])
        if prev is not None:
            events = events + diff(prev, snapshot, t)
        # Proxmox task history (#21): a start or stop between two checks shows even if the state looks the same at both ends.
        # The first snapshot only records which tasks exist, like it records the starting state.
        names = {str(row["vmid"]): row["name"] for row in data.get("vms", []) if "vmid" in row and "name" in row}
        # Tasks are tracked from the first readable task list. A snapshot from before this feature has no seen list:
        # finished tasks that ended before the last check are treated as old history and not written, so an upgrade
        # does not list them as new. The first snapshot itself writes no task lines.
        rows = data.get("tasks")
        has_seen = last_snapshot is not None and "tasks_seen" in last_snapshot
        seen_before = list(last_snapshot.get("tasks_seen", [])) if has_seen else []
        seen_now: Optional[list[str]]
        if rows is not None and not has_seen:
            cutoff = float(last) if last is not None else t
            seed = [str(r["upid"]) for r in rows if r.get("upid") and r.get("endtime") and float(r["endtime"]) < cutoff]
            task_lines, seen_now = task_events(rows, names, t, seed)
            if last_snapshot is None:
                task_lines = []
        elif has_seen:
            task_lines, seen_now = task_events(rows, names, t, seen_before)
        else:
            task_lines, seen_now = [], None  # task list not read yet and no seen list: wait for a readable poll
        have = {(e["kind"], e["subject"]) for e in events}
        events = events + [e for e in task_lines if (e["kind"], e["subject"]) not in have]  # the state diff already said it
        if seen_now is not None:
            snapshot["tasks_seen"] = seen_now
        self.store.save(snapshot, t, events)
        return events

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.poll_once)
            except Exception:  # a failed poll must not stop the watcher
                log.warning("change check failed; trying again")
            await asyncio.sleep(self.interval)


# ---- what the page shows -------------------------------------------------------------------

def from_alerts(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Service down and back up lines, from the down-alert history (#63)."""
    out = []
    for e in entries:
        kind = "service_down" if e.get("event") == "down" else "service_up" if e.get("event") == "recovered" else None
        if kind:
            out.append({"time": e["time"], "kind": kind, "target": TARGETS["service"], "subject": _clip(e.get("service")), "detail": ""})
    return out


def timeline(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest first. Service lines of one kind inside GROUP_SECONDS become one line: "3 services went offline: a, b, c"."""
    ordered = sorted(events, key=lambda e: e["time"], reverse=True)
    out: list[dict[str, Any]] = []
    bucket: dict[str, dict[str, Any]] = {}
    for e in ordered:
        if e["kind"] in ("service_down", "service_up"):
            open_group = bucket.get(e["kind"])
            if open_group and open_group["time"] - e["time"] <= GROUP_SECONDS:
                open_group["names"].append(e["subject"])
                continue
            group = {"time": e["time"], "kind": e["kind"], "target": e["target"], "names": [e["subject"]], "detail": ""}
            bucket[e["kind"]] = group
            out.append(group)
        else:
            out.append({"time": e["time"], "kind": e["kind"], "target": e.get("target"), "subject": e.get("subject", ""),
                        "detail": e.get("detail", "")})
    lines = []
    for item in out:
        if "names" in item:
            names = item.pop("names")
            word = KINDS[item["kind"]][0]
            item["subject"] = names[0] if len(names) == 1 else f"{len(names)} services"
            item["detail"] = ", ".join(names) if len(names) > 1 else ""
            item["text"] = f"{item['subject']}: {word.lower()}" if len(names) == 1 else f"{len(names)} services: {word.lower()}"
        else:
            item["text"] = item["detail"] if item["kind"] == "gap" else (
                f"{item['subject']}: {KINDS[item['kind']][0].lower()}" if item["subject"] else KINDS[item["kind"]][0])
        word, level = KINDS[item["kind"]]
        item["word"], item["level"] = word, level
        lines.append(item)
    return lines


def summary(events: list[dict[str, Any]], since: float, now: float, limit: int = 5) -> dict[str, Any]:
    """The top of the list: the newest `limit` lines since `since`, the total, and whether a gap or an unreadable source is in them."""
    lines = timeline(events)
    return {"since": since, "now": now, "total": len(lines), "lines": lines[:limit], "items": lines}
