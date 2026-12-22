"""Clean-up candidates: old or unused images, volumes and containers on each podman host, and the nested
libvirt VMs. Read-only. Nothing here deletes, stops or changes anything, and every result is either a
value that was read or "not checked": an unreadable host is never shown as zero.

Podman is read with one SSH command per host (JSON). libvirt is read with `virsh -r`, the read-only
connection, so this code cannot change a VM even by mistake.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, Callable, Iterable, Optional

PODMAN_CLEANUP_CMD = (
    "podman images --format json || exit; "
    "echo '---CONTAINERS---'; podman ps -a --format json || exit; "
    "echo '---VOLUMES---'; podman volume ls --filter dangling=true --format json || exit; "
    "echo '---DF---'; podman system df --format json || exit"
)

# One line per fact, each starting with a tag, so the output needs no fixed order.
# `virsh -r` only reads. The DISK line is the disk's source path plus its capacity and allocation.
LIBVIRT_CLEANUP_CMD = (
    "virsh -r list --all --name >/dev/null || exit; "
    "virsh -r pool-list --all --name | while IFS= read -r p; do [ -n \"$p\" ] || continue; "
    "virsh -r pool-info \"$p\" | sed \"s/^/PINFO $p /\"; "
    "virsh -r vol-list \"$p\" --details | sed \"s/^/VOL $p /\"; done; "
    "virsh -r list --all --name | while IFS= read -r d; do [ -n \"$d\" ] || continue; "
    "echo \"STATE $d $(virsh -r domstate \"$d\")\"; "
    "echo \"LOG $d $(stat -c %Y /var/log/libvirt/qemu/$d.log 2>/dev/null)\"; "
    "virsh -r domblklist \"$d\" --details | while read -r ty dev tgt src; do "
    "[ \"$dev\" = disk ] && [ \"$src\" != '-' ] && echo \"DISK $d $tgt $src $(virsh -r domblkinfo \"$d\" \"$tgt\" | tr '\\n' ' ')\"; "
    "done; "
    "virsh -r snapshot-list \"$d\" | sed \"s/^/SNAP $d /\"; done; "
    "echo \"MEM $(awk '/MemAvailable/ {print $2}' /proc/meminfo)\""
)

DAY = 86400
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
         "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
SIZE_RE = re.compile(r"^([\d.]+)\s*([KMGT]?i?B)$")
PINFO_RE = re.compile(r"^PINFO (\S+) (Capacity|Available):\s*(.+)$")
VOL_RE = re.compile(r"^VOL (\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+([\d.]+ \S+)\s+([\d.]+ \S+)\s*$")
STATE_RE = re.compile(r"^STATE (\S+) (.*)$")
LOG_RE = re.compile(r"^LOG (\S+) ?(\d*)\s*$")
DISK_RE = re.compile(r"^DISK (\S+) (\S+) (\S+) Capacity:\s*(\d+)\s+Allocation:\s*(\d+)")
SNAP_RE = re.compile(r"^SNAP (\S+)\s+(\S+)\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ([+-]\d{4})\s+(\S+)\s*$")
MEM_RE = re.compile(r"^MEM (\d+)\s*$")
VOLUME_TYPES = {"file", "block", "dir"}


class CleanupError(Exception):
    """The output was not what was expected. The message is safe to show."""


def _int_or_none(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def age_days(ts: Optional[float], now: float) -> Optional[int]:
    """Whole days since a Unix time. None if the time is missing or not a real date (podman uses year 1 for "never")."""
    if ts is None or ts <= 0:
        return None
    return max(0, int((now - ts) // DAY))


def parse_human_size(text: str) -> Optional[int]:
    """'10.00 GiB' to bytes, as virsh prints it. None if it does not look like a size."""
    m = SIZE_RE.match((text or "").strip())
    if not m or m.group(2) not in UNITS:
        return None
    return int(float(m.group(1)) * UNITS[m.group(2)])


def _json_list(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw.strip() or "[]")
    except json.JSONDecodeError as exc:
        raise CleanupError("podman printed something that is not JSON") from exc
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise CleanupError("podman printed a list in an unexpected shape")
    return data


def _is_kept(keep: frozenset[str], names: Iterable[str]) -> bool:
    """A keep entry matches a full name or tag, or the name part of a tag (so 'app:1.2' or 'app')."""
    for name in names:
        if not name:
            continue
        if name in keep or name.split(":", 1)[0] in keep:
            return True
    return False


def parse_podman(out: str, now: float, days: int, keep: frozenset[str]) -> dict[str, Any]:
    images_raw, _, rest = out.partition("---CONTAINERS---")
    containers_raw, _, rest = rest.partition("---VOLUMES---")
    volumes_raw, _, df_raw = rest.partition("---DF---")

    images = []
    for img in _json_list(images_raw):
        # podman 6 puts image tags in "Names"; older output used "RepoTags".
        tags = [t for t in (img.get("Names") or []) if isinstance(t, str)]
        if not tags:
            tags = [t for t in (img.get("RepoTags") or []) if isinstance(t, str)]
        short_id = str(img.get("Id") or "")[:12]
        name = tags[0] if tags else f"<none> {short_id}"
        containers = _int_or_none(img.get("Containers"))
        age = age_days(_int_or_none(img.get("Created")), now)
        kept = _is_kept(keep, tags + [short_id])
        unused = None if containers is None else containers == 0
        candidate = bool(unused and age is not None and age >= days and not kept)
        images.append({
            "name": name,
            "size": _int_or_none(img.get("Size")),
            "age_days": age,
            "in_use": None if unused is None else not unused,
            "kept": kept,
            "candidate": candidate,
        })

    containers = []
    for c in _json_list(containers_raw):
        names = [n for n in (c.get("Names") or []) if isinstance(n, str)]
        name = names[0] if names else str(c.get("Id") or "")[:12]
        state = str(c.get("State") or "unknown")
        stopped = state != "running"
        # A stopped container with no exit time (podman writes year 1 for "never") is listed, not flagged.
        exited = age_days(_int_or_none(c.get("ExitedAt")), now) if stopped else None
        kept = _is_kept(keep, names)
        containers.append({
            "name": name,
            "state": state,
            "stopped_days": exited,
            "kept": kept,
            "candidate": bool(stopped and exited is not None and exited >= days and not kept),
        })

    volumes = []
    for v in _json_list(volumes_raw):
        name = str(v.get("Name") or "")
        if not name:
            continue
        # The filter asks podman for volumes no container mounts. Size per volume is not in this output.
        volumes.append({"name": name, "kept": _is_kept(keep, [name]), "candidate": not _is_kept(keep, [name])})

    reclaimable: dict[str, Optional[int]] = {"images": None, "containers": None, "volumes": None}
    key_for = {"Images": "images", "Containers": "containers", "Local Volumes": "volumes"}
    for row in _json_list(df_raw):
        key = key_for.get(str(row.get("Type") or ""))
        if key:
            reclaimable[key] = _int_or_none(row.get("RawReclaimable"))
    return {"images": images, "containers": containers, "volumes": volumes, "reclaimable": reclaimable}


def query_podman_host(name: str, target: str, run_ssh: Callable[..., str], now: float, days: int,
                      keep: frozenset[str], timeout: float) -> dict[str, Any]:
    host_ip = target.split("@", 1)[1] if "@" in target else target
    result: dict[str, Any] = {"host": name, "host_ip": host_ip, "ok": False, "error": None,
                              "images": [], "containers": [], "volumes": [],
                              "reclaimable": {"images": None, "containers": None, "volumes": None}}
    try:
        out = run_ssh(target, PODMAN_CLEANUP_CMD, timeout)
        result.update(parse_podman(out, now, days, keep))
        result["ok"] = True
    except CleanupError as exc:
        result["error"] = str(exc)
    except Exception as exc:  # one host never breaks the page; the message says what failed
        result["error"] = getattr(exc, "args", ["could not read this host"])[0] or "could not read this host"
    return result


def parse_libvirt(out: str, now: float, days: int, keep: frozenset[str],
                  throwaway: frozenset[str]) -> dict[str, Any]:
    pools: dict[str, dict[str, Any]] = {}
    volumes: list[dict[str, Any]] = []
    vm_state: dict[str, str] = {}
    vm_log: dict[str, Optional[int]] = {}
    disks: list[dict[str, Any]] = []
    snaps: dict[str, list[dict[str, Any]]] = {}
    free_ram: Optional[int] = None

    for line in out.splitlines():
        if m := PINFO_RE.match(line):
            pools.setdefault(m.group(1), {"name": m.group(1)})[m.group(2).lower()] = parse_human_size(m.group(3))
        elif m := VOL_RE.match(line):
            pool, vname, path, vtype = m.group(1), m.group(2), m.group(3), m.group(4)
            if vtype in VOLUME_TYPES:
                volumes.append({"pool": pool, "name": vname, "path": path,
                                "capacity": parse_human_size(m.group(5)),
                                "allocation": parse_human_size(m.group(6))})
        elif m := STATE_RE.match(line):
            vm_state[m.group(1)] = m.group(2).strip()
        elif m := LOG_RE.match(line):
            vm_log[m.group(1)] = int(m.group(2)) if m.group(2) else None
        elif m := DISK_RE.match(line):
            disks.append({"vm": m.group(1), "target": m.group(2), "source": m.group(3),
                          "virtual": int(m.group(4)), "used": int(m.group(5))})
        elif m := SNAP_RE.match(line):
            created = dt.datetime.strptime(f"{m.group(3)} {m.group(4)}", "%Y-%m-%d %H:%M:%S %z").timestamp()
            snaps.setdefault(m.group(1), []).append({"name": m.group(2), "created": created,
                                                     "age_days": age_days(created, now)})
        elif m := MEM_RE.match(line):
            free_ram = int(m.group(1)) * 1024

    sources = {d["source"] for d in disks}
    path_pool = {v["path"]: v["pool"] for v in volumes}
    vms = []
    for vm in sorted(vm_state):
        state = vm_state[vm]
        off = age_days(vm_log.get(vm), now) if state == "shut off" else None
        vm_snaps = snaps.get(vm, [])
        clean = [s for s in vm_snaps if s["name"] == "clean"]
        kept = vm in keep
        flags = []
        if not clean and not kept:
            flags.append("no snapshot named clean")
        if any(s["age_days"] is not None and s["age_days"] >= days for s in clean):
            flags.append(f"clean snapshot older than {days} days")
        if state == "shut off" and not kept:
            if off is not None and off >= days:
                flags.append(f"shut off for {off} days")
            if vm in throwaway:
                flags.append("throwaway VM still here after its run")
        vms.append({
            "name": vm,
            "state": state,
            "off_days": off,
            "kept": kept,
            "throwaway": vm in throwaway,
            "disks": [{"target": d["target"], "pool": path_pool.get(d["source"]),
                       "virtual": d["virtual"], "used": d["used"]} for d in disks if d["vm"] == vm],
            "snapshots": [{"name": s["name"], "age_days": s["age_days"]} for s in vm_snaps],
            "flags": flags,
        })

    orphans = [
        {"pool": v["pool"], "name": v["name"], "allocation": v["allocation"],
         "candidate": v["name"] not in keep and v["path"] not in sources}
        for v in volumes if v["path"] not in sources
    ]
    return {
        "pools": [{"name": p["name"], "available": p.get("available"), "capacity": p.get("capacity")}
                  for p in sorted(pools.values(), key=lambda p: p["name"])],
        "vms": vms,
        "orphans": orphans,
        "free_ram": free_ram,
    }


def query_libvirt(target: str, run_ssh: Callable[..., str], now: float, days: int, keep: frozenset[str],
                  throwaway: frozenset[str], timeout: float) -> dict[str, Any]:
    host_ip = target.split("@", 1)[1] if "@" in target else target
    result: dict[str, Any] = {"host_ip": host_ip, "ok": False, "error": None, "pools": [], "vms": [],
                              "orphans": [], "free_ram": None}
    try:
        out = run_ssh(target, LIBVIRT_CLEANUP_CMD, timeout)
        result.update(parse_libvirt(out, now, days, keep, throwaway))
        result["ok"] = True
    except Exception as exc:
        # Most often the SSH user is not in the libvirt group, so the message names that first.
        detail = getattr(exc, "args", [""])[0] or "could not read libvirt"
        result["error"] = f"Needs read access to libvirt for the SSH user (libvirt group). {detail}"
    return result
