"""The Backups tab: the list of backup jobs and automations from backup_jobs.json, with what is known about each.

The list is written by hand. A job's result is only shown when the dashboard can really read it: Proxmox's VM backups
(results, schedule, retention and next run) and, for jobs without a source, job-status.json, which another program
writes about hourly. Without a good, fresh entry a job is "not checked", never OK. Nothing is changed anywhere.
"""
import json
import re
import stat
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
STATUS_MAX_AGE = 3 * 3600  # an older status file says nothing about today
CLOCK_SLACK = 300
STATE_WORDS = {"failed": "Failed", "missed": "Missed", "not_checked": "Not checked", "waiting": "Waiting", "ok": "OK", "off": "Off"}  # worst first
QUIET = ("off", "waiting")  # said by the file with "ok": null; neither good nor bad
RESTORE_SCOPES = ("stored", "method")  # stored: a saved backup was restored; method: a throwaway copy proves the script only
RESTORE_DEFAULT_DAYS = 90  # a restore test older than this is due (the owner can set max_age_days per job or item)
RESTORE_ORDER = ("failed", "unread", "due", "never", "method", "tested")  # worst first, for a job with items


class JobsError(Exception):
    """The file cannot be used. The text is shown on the page."""


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise JobsError(f"backup_jobs.json: {where} must be text of at most {MAX_TEXT} characters")
    if IPV4_RE.search(value):
        raise JobsError(f"backup_jobs.json: {where} has an IP address in it. Use the name of the host or share")
    return value.strip()


def _entry(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw.get("name"):
        raise JobsError(f"backup_jobs.json: {where} needs a name")
    out: dict[str, Any] = {key: _text(raw.get(key, ""), f"{where} {key}") for key in ("name",) + TEXT_FIELDS}
    if raw.get("hidden") not in (None, True, False):
        raise JobsError(f"backup_jobs.json: {where} hidden must be true or false")
    out["hidden"] = bool(raw.get("hidden", False))
    if raw.get("max_age_hours") is not None:
        limit = raw.get("max_age_hours")
        if type(limit) not in (int, float) or not 1 <= limit <= 8760:
            raise JobsError(f"backup_jobs.json: {where} max_age_hours must be a number from 1 to 8760")
        out["max_age_hours"] = int(limit)
    return out


def load_jobs(path: Path, include_hidden: bool = False) -> Optional[list[dict[str, Any]]]:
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
        job["host"] = None  # the main Proxmox host; a name reads that extra host's VMs instead (#54)
        if row.get("host") is not None:
            if job["source"] != PROXMOX:
                raise JobsError(f'backup_jobs.json: job {number} has a host, which needs source "{PROXMOX}"')
            job["host"] = _text(row["host"], f"job {number} host").strip()
            if not job["host"]:
                raise JobsError(f"backup_jobs.json: job {number} host must not be empty")
        items = row.get("items", [])
        if not isinstance(items, list) or len(items) > MAX_JOBS:
            raise JobsError(f"backup_jobs.json: job {number} items must be a list")
        job["items"] = [_entry(item, f"job {number} item") for item in items]
        if include_hidden or not job.get("hidden"):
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


def host_rows(items: Optional[list[dict[str, Any]]], host: Optional[str]) -> Optional[list[dict[str, Any]]]:
    """The VM rows one job reads: the main host's (host None) unless the job names an extra host. None stays None."""
    if items is None:
        return None
    return [row for row in items if row.get("host") == host]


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


def _time(value: Any) -> bool:
    return type(value) in (int, float) and 0 < value < 1e11  # also refuses NaN and infinity


def load_status(path: Path, now: float) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """The entries of job-status.json, or what is wrong with it. Both None means there is no file.

    The file comes from another program, so nothing in it is trusted to be there or to have the right type.
    """
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # a pipe would hang the read
            return None, "The job status file could not be read"
        with open(path, "rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
        data = json.loads(raw) if len(raw) <= MAX_FILE_BYTES else None
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict) or not _time(data.get("generated")):
        return None, "The job status file could not be read"
    age = now - data["generated"]
    if age < -CLOCK_SLACK:
        return None, "The job status file has a time in the future"
    if age > STATUS_MAX_AGE:
        return None, f"The job status file is old: last written {int(age // 3600)} hours ago"
    return data["jobs"], None


def _clean(words: Any) -> str:
    return "".join(c for c in words[:MAX_TEXT] if c.isprintable()).strip() if isinstance(words, str) else ""


def entry_status(entry: Any, now: float) -> dict[str, Any]:
    """One job or item from the status file: state, its label, the file's short result, and seconds since the run."""
    state, age, result = "not_checked", None, ""
    if isinstance(entry, dict) and entry.get("ok", 0) is None and entry.get("state") in QUIET:
        words = _clean(entry.get("words"))
        return {"state": entry["state"], "words": words or STATE_WORDS[entry["state"]], "result": "", "age": None}
    if isinstance(entry, dict):
        last, limit, words = entry.get("last_run"), entry.get("max_age_hours"), entry.get("words")
        if _time(last) and last <= now + CLOCK_SLACK:
            age = max(0, round(now - last))
        if entry.get("ok") is False:  # a failure counts even when the rest of the entry is wrong
            state = "failed"
        elif entry.get("ok") is True and age is not None and _time(limit):
            state = "ok" if age <= limit * 3600 else "missed"
        if state != "not_checked":
            result = _clean(words)
    return {"state": state, "words": STATE_WORDS[state], "result": result, "age": age}


def _age_words(age: int) -> str:
    """Seconds since a test, in short words: "less than an hour ago", "5 h ago", "3 days ago"."""
    if age < 3600:
        return "less than an hour ago"
    if age < DAY:
        return f"{age // 3600} h ago"
    days = age // DAY
    return "1 day ago" if days == 1 else f"{days} days ago"


def restore_status(raw: Any, now: float) -> dict[str, Any]:
    """The last restore test of a job or item, from its entry in job-status.json (optional `restore_test`).

    The file is written by another program: a missing, odd or future record counts as never tested. A newer failure
    replaces an older pass because only one record is kept. A pass is due after max_age_days (default 90).
    """
    never = {"state": "never", "label": "Never tested", "age": None, "detail": "", "by": ""}
    if not isinstance(raw, dict) or not _time(raw.get("at")) or raw["at"] > now + CLOCK_SLACK:
        return never
    if raw.get("scope") not in RESTORE_SCOPES or type(raw.get("ok")) is not bool:
        return never
    age = max(0, round(now - raw["at"]))
    days = raw.get("max_age_days", RESTORE_DEFAULT_DAYS)
    if type(days) is not int or not 1 <= days <= 3650:
        days = RESTORE_DEFAULT_DAYS
    words = _clean(raw.get("words"))
    detail = "" if IPV4_RE.search(words) else words  # no IP addresses on the page
    if raw["ok"] is False:
        state, label = "failed", f"Restore test failed {_age_words(age)}"
    elif age > days * DAY:
        state, label = "due", f"Restore test due, last {_age_words(age)}"
    elif raw["scope"] == "method":
        state, label = "method", f"Method tested only, {_age_words(age)}"
    else:
        state, label = "tested", f"Restore tested {_age_words(age)}"
    return {"state": state, "label": label, "age": age, "detail": detail, "by": _clean(raw.get("who"))}


def _restore_record(entry: Any) -> Any:
    return entry.get("restore_test") if isinstance(entry, dict) else None


def restore_for(key: str, entries: Optional[dict[str, Any]], now: float, manual: Optional[dict[str, Any]] = None,
                unread: bool = False) -> dict[str, Any]:
    """The restore test of one job or item (key "Job" or "Job/Item"): the newer of the status file's record and the
    dashboard's own record (restore_tests.json, #133 step 3). unread: the dashboard's file could not be read, so
    only the status file's record is used and otherwise the test is "not read", never "never tested"."""
    status_raw = _restore_record((entries or {}).get(key))
    mine = None if unread else (manual or {}).get(key)
    picks = [raw for raw in (status_raw, mine) if isinstance(raw, dict) and _time(raw.get("at"))]
    if not picks and unread:
        return {"state": "unread", "label": "Restore test not read", "age": None, "detail": "", "by": ""}
    return restore_status(max(picks, key=lambda raw: raw["at"]) if picks else None, now)


def with_restore(job: dict[str, Any], entries: Optional[dict[str, Any]], now: float, manual: Optional[dict[str, Any]] = None,
                 unread: bool = False) -> dict[str, Any]:
    """The restore test on a job and on each of its items. A job with items takes its worst item's test.
    Automation jobs make no backup, so they have none."""
    if job.get("kind") == "automation":
        return job
    if not job["items"]:
        return {**job, "restore": restore_for(job["name"], entries, now, manual, unread)}
    items = [{**item, "restore": restore_for(f"{job['name']}/{item['name']}", entries, now, manual, unread)} for item in job["items"]]
    worst = min((item["restore"] for item in items), key=lambda r: RESTORE_ORDER.index(r["state"]))
    return {**job, "items": items, "restore": worst}


def with_status(job: dict[str, Any], entries: Optional[dict[str, Any]], now: float, manual: Optional[dict[str, Any]] = None,
                unread: bool = False) -> dict[str, Any]:
    """A job without a source, with what the status file says. A grouped job takes its worst item."""
    entries = entries or {}
    if not job["items"]:
        status = entry_status(entries.get(job["name"]), now)
        limit = job.get("max_age_hours")
        # if a max age is set but the status entry has none, apply it
        entry = entries.get(job["name"])
        if limit and isinstance(entry, dict) and _time(entry.get("last_run")) and entry.get("max_age_hours") is None:
            age = max(0, round(now - entry["last_run"]))
            if entry.get("ok") is True:
                status = {**status, "state": "ok" if age <= int(limit) * 3600 else "missed", "words": "OK" if age <= int(limit) * 3600 else "Missed"}
            elif entry.get("ok") is False:
                status = {**status, "state": "failed", "words": "Failed"}
        return with_restore({**job, **status}, entries, now, manual, unread)
    items = []
    for item in job["items"]:
        st = entry_status(entries.get(f"{job['name']}/{item['name']}"), now)
        limit = item.get("max_age_hours")
        entry = entries.get(f"{job['name']}/{item['name']}")
        if limit and isinstance(entry, dict) and _time(entry.get("last_run")) and entry.get("max_age_hours") is None:
            age = max(0, round(now - entry["last_run"]))
            if entry.get("ok") is True:
                st = {**st, "state": "ok" if age <= int(limit) * 3600 else "missed", "words": "OK" if age <= int(limit) * 3600 else "Missed"}
            elif entry.get("ok") is False:
                st = {**st, "state": "failed", "words": "Failed"}
        items.append({**item, **st})
    state = min((item["state"] for item in items), key=list(STATE_WORDS).index)
    worst = [item for item in items if item["state"] == state]
    ages = [item["age"] for item in worst if item["age"] is not None]
    # An item the owner turned off (state "off") is left out of the count and named apart (#289).
    off = [item for item in items if item["state"] == "off"]
    on = [item for item in items if item["state"] != "off"]
    words = f"{STATE_WORDS[state]}: {len(worst)} of {len(on)}" + (f", {len(off)} off" if off and on else "")
    if not on:
        words = f"{STATE_WORDS[state]}: {len(worst)} of {len(items)}"
    if state in QUIET and len(worst) == 1:
        words = worst[0]["words"]
    elif state == "not_checked" and len(worst) == len(on):
        words = STATE_WORDS[state]
    # The oldest run of them, so "ran in the last 24 hours" is only said when all of them did.
    return with_restore({**job, "items": items, "state": state, "words": words, "result": "", "age": max(ages) if ages else None}, entries, now, manual, unread)
