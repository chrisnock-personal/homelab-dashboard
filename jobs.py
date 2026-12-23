"""The Backups tab: the list of backup jobs and automations from backup_jobs.json, with what is known about each.

The list is written by hand. A job's result is only shown when the dashboard can really read it, which today
means Proxmox's VM backups: their results, schedule, retention and next run. Every other job is "not checked", never OK. Nothing is changed anywhere.
"""
import json
import re
from pathlib import Path
from typing import Any, Optional

MAX_FILE_BYTES = 100_000
MAX_JOBS = 100
MAX_TEXT = 300
KINDS = ("backup", "automation")
PROXMOX = "proxmox-vm-backups"
TEXT_FIELDS = ("what", "runs_on", "schedule", "destination", "note")
IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
DAY = 86400


class JobsError(Exception):
    """The file cannot be used. The text is shown on the page."""


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise JobsError(f"backup_jobs.json: {where} must be text of at most {MAX_TEXT} characters")
    if IPV4_RE.search(value):
        raise JobsError(f"backup_jobs.json: {where} has an IP address in it. Use the name of the host or share")
    return value.strip()


def _entry(raw: Any, where: str) -> dict[str, str]:
    if not isinstance(raw, dict) or not raw.get("name"):
        raise JobsError(f"backup_jobs.json: {where} needs a name")
    return {key: _text(raw.get(key, ""), f"{where} {key}") for key in ("name",) + TEXT_FIELDS}


def load_jobs(path: Path) -> Optional[list[dict[str, Any]]]:
    """The listed jobs, or None when there is no file."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise JobsError("backup_jobs.json could not be read")
    if len(raw) > MAX_FILE_BYTES:
        raise JobsError("backup_jobs.json is too large")
    try:
        data = json.loads(raw)
    except ValueError:
        raise JobsError("backup_jobs.json is not valid JSON")
    rows = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise JobsError(f'backup_jobs.json needs a "jobs" list of at most {MAX_JOBS}')
    jobs = []
    for number, row in enumerate(rows, 1):
        job: dict[str, Any] = _entry(row, f"job {number}")
        job["kind"] = row.get("kind", "backup")
        if job["kind"] not in KINDS:
            raise JobsError(f'backup_jobs.json: job {number} kind must be "backup" or "automation"')
        job["source"] = row.get("source")
        if job["source"] not in (None, PROXMOX):
            raise JobsError(f'backup_jobs.json: job {number} has an unknown source; only "{PROXMOX}" can be read')
        items = row.get("items", [])
        if not isinstance(items, list) or len(items) > MAX_JOBS:
            raise JobsError(f"backup_jobs.json: job {number} items must be a list")
        job["items"] = [_entry(item, f"job {number} item") for item in items]
        jobs.append(job)
    return jobs


def _keep(value: Any) -> str:
    """Proxmox's retention setting ("keep-weekly=1", or the same as an object) in words."""
    if isinstance(value, str):
        value = dict(part.split("=", 1) for part in value.split(",") if "=" in part)
    if not isinstance(value, dict):
        return ""
    if str(value.get("keep-all", "0")) == "1":
        return "Keep all"
    parts = [f"{number} {key[5:]}" for key, number in value.items() if key.startswith("keep-") and str(number) not in ("", "0")]
    return "Keep " + ", ".join(parts) if parts else ""


def proxmox_plan(rows: Any) -> dict[str, Any]:
    """Schedule, retention and next run from Proxmox's backup jobs (/cluster/backup). None means not read."""
    if not isinstance(rows, list):
        return {"schedule": None, "retention": None, "next_run": None}
    on = [row for row in rows if isinstance(row, dict) and str(row.get("enabled", 1)) != "0"]
    if not on:
        return {"schedule": "No backup job is switched on in Proxmox", "retention": "", "next_run": None}

    def joined(values: Any) -> str:
        return "; ".join(dict.fromkeys(str(v)[:MAX_TEXT] for v in values if v))

    upcoming = [row["next-run"] for row in on if type(row.get("next-run")) in (int, float) and 0 < row["next-run"] < 1e11]
    return {"schedule": joined(row.get("schedule") for row in on),
            "retention": joined(_keep(row.get("prune-backups")) for row in on),
            "next_run": min(upcoming) if upcoming else None}


def proxmox_last_run(tasks: list[dict[str, Any]], now: float) -> Optional[dict[str, Any]]:
    """The newest finished backup task (tasks are newest first), or None."""
    for task in tasks:
        if task.get("endtime") and task.get("status"):
            status = str(task["status"])
            words = "OK" if status == "OK" else "warnings" if status.startswith("WARNINGS") else "failed"
            return {"age": max(0, round(now - task["starttime"])), "words": words}
    return None


def proxmox_status(rows: Optional[list[dict[str, Any]]]) -> dict[str, Any]:
    """One result for all VM backups, from the per-VM ages. None means they could not be read.

    failed: the newest try of a VM failed. old: a VM has no recent good backup (no schedule is read, so
    this is not called missed). ok only when every VM that should be backed up has a recent one.
    """
    def result(state: str, words: str, age: Optional[int] = None) -> dict[str, Any]:
        return {"state": state, "words": words, "age": age}

    if rows is None:
        return result("not_checked", "Old data: Proxmox could not be read")
    vms = [row for row in rows if row["state"] != "skipped"]
    if not vms:
        return result("not_checked", "Not checked: no VMs to back up were found")
    total = len(vms)
    ages = [row["age"] for row in vms if row["age"] is not None]
    newest = min(ages) if ages else None
    failed = [row for row in vms if row["failed_age"] is not None and (row["age"] is None or row["failed_age"] < row["age"])]
    if failed:
        return result("failed", f"Failed: {len(failed)} of {total} VMs", min(row["failed_age"] for row in failed))
    if any(row["state"] == "unknown" for row in vms):
        return result("not_checked", "Not checked: some backup logs are not read yet", newest)
    old = sum(row["state"] != "ok" for row in vms)
    if old:
        return result("old", f"Old backup: {old} of {total} VMs", newest)
    return result("ok", f"OK: {total} of {total} VMs", newest)
