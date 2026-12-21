"""How old each VM's last good backup is, worked out from Proxmox's own backup tasks (read-only).

A scheduled job for several VMs is one task with one overall result, so its log is read to see how each
VM did. Whatever cannot be read makes a VM "unknown", never good. Ages count from the start of the task,
so a backup is never shown as newer than it is.
"""
import logging
import re
import time
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote

log = logging.getLogger("homelab-dashboard")

DAY = 86400
TASK_LIMIT = 500  # newest backup tasks asked for
LOG_PAGE = 5000  # lines asked for at a time
LOG_PAGES = 4
READ_BUDGET = 12.0  # seconds for new logs in one go; the rest are read on the next refresh
VM_LINE_RE = re.compile(r"^(?:INFO: (Starting|Finished) Backup of VM (\d+)\b|ERROR: Backup of VM (\d+) (failed)\b)")
END_RE = re.compile(r"^TASK (?:OK|ERROR|WARNINGS)\b")


def parse_log(lines: Iterable[str]) -> tuple[dict[int, bool], bool]:
    """({VM ID: backed up?}, end of the task seen?). A VM that was started and never finished counts as failed."""
    result: dict[int, bool] = {}
    complete = False
    for line in lines:
        if END_RE.match(line):
            complete = True
        m = VM_LINE_RE.match(line)
        if m:
            result[int(m.group(2) or m.group(3))] = m.group(1) == "Finished"
    return result, complete


def valid_tasks(rows: Any) -> list[dict[str, Any]]:
    """Backup tasks with a usable ID and start time, newest first."""
    if not isinstance(rows, list):
        raise ValueError("not a list of tasks")
    tasks = [
        t for t in rows
        if isinstance(t, dict) and isinstance(t.get("upid"), str) and t["upid"] and t.get("type", "vzdump") == "vzdump"
        and isinstance(t.get("starttime"), (int, float)) and not isinstance(t["starttime"], bool)
    ]
    if len(tasks) != len(rows):
        raise ValueError("a task without an ID or a start time")
    return sorted(tasks, key=lambda t: t["starttime"], reverse=True)


def is_running(task: dict[str, Any]) -> bool:
    return not task.get("endtime") and task.get("status") in (None, "", "RUNNING", "running")


def one_vm(task: dict[str, Any]) -> Optional[int]:
    text = str(task.get("id") or "")
    return int(text) if text.isascii() and text.isdigit() else None


class BackupReader:
    """Keeps the logs of finished tasks, because they never change."""

    def __init__(self, get: Callable[[str], Any], clock: Callable[[], float] = time.monotonic):
        self.get = get  # GET a Proxmox path and return its data; raises when refused or unreachable
        self.clock = clock
        self.logs: dict[str, dict[int, bool]] = {}

    def outcome(self, task: dict[str, Any], deadline: float) -> Optional[dict[int, bool]]:
        """{VM ID: backed up?} for a finished task, or None if that cannot be told."""
        vmid = one_vm(task)
        if vmid is not None and task.get("status") == "OK":
            return {vmid: True}
        upid = task["upid"]
        if upid in self.logs:
            return self.logs[upid]
        if self.clock() >= deadline:
            return None
        try:
            result, complete = parse_log(self._lines(upid))
        except Exception as exc:  # one unreadable log must not hide the other tasks
            log.warning("A backup task log could not be read (%s)", type(exc).__name__)
            return {vmid: False} if vmid is not None and not str(task.get("status")).startswith("WARNINGS") else None
        if vmid is not None:
            result.setdefault(vmid, False)
        elif not result and not complete:  # an empty or cleaned-up log tells nothing
            return None
        self.logs[upid] = result
        return result

    def _lines(self, upid: str) -> list[str]:
        lines: list[str] = []
        for page in range(LOG_PAGES):
            rows = self.get(f"/nodes/{{node}}/tasks/{quote(upid, safe='')}/log?start={page * LOG_PAGE}&limit={LOG_PAGE}")
            if not isinstance(rows, list):
                raise ValueError("not a list of log lines")
            lines += [str(r.get("t") or "") for r in rows if isinstance(r, dict)]
            if len(rows) < LOG_PAGE:
                return lines
        raise ValueError("log too long")

    def read(self, vmids: Iterable[int], skip: frozenset[int], warn_days: float, bad_days: float, now: float) -> list[dict[str, Any]]:
        # Without Sys.Audit Proxmox does not refuse the task list: it leaves out other people's tasks.
        # Reading the node's status needs the same permission and does get refused, so ask for it first.
        self.get("/nodes/{node}/status")
        tasks = valid_tasks(self.get(f"/nodes/{{node}}/tasks?typefilter=vzdump&source=all&limit={TASK_LIMIT}"))
        cut_short = len(tasks) >= TASK_LIMIT
        kept = {t["upid"] for t in tasks}
        self.logs = {upid: r for upid, r in self.logs.items() if upid in kept}

        vms = {vmid: {"vmid": vmid, "last_good": None, "last_failed": None, "running": False, "unread": None} for vmid in vmids}
        waiting = {vmid for vmid in vms if vmid not in skip}
        deadline = self.clock() + READ_BUDGET
        for task in tasks:
            if not waiting:
                break
            if is_running(task):
                if one_vm(task) in vms:
                    vms[one_vm(task)]["running"] = True
                continue
            if one_vm(task) is not None and one_vm(task) not in waiting:
                continue
            outcome = self.outcome(task, deadline)
            start = min(task["starttime"], now)
            for vmid in list(waiting):
                vm = vms[vmid]
                if outcome is None:
                    if one_vm(task) in (None, vmid):
                        vm["unread"] = vm["unread"] or start
                elif outcome.get(vmid) is True:
                    vm["last_good"] = start
                    waiting.discard(vmid)
                elif outcome.get(vmid) is False:
                    vm["last_failed"] = vm["last_failed"] or start
        return [self._row(vm, skip, warn_days, bad_days, now, cut_short) for vm in vms.values()]

    @staticmethod
    def _row(vm: dict[str, Any], skip: frozenset[int], warn_days: float, bad_days: float, now: float, cut_short: bool) -> dict[str, Any]:
        good, failed = vm["last_good"], vm["last_failed"]
        age = None if good is None else now - good
        if vm["vmid"] in skip:
            state = "skipped"
        elif age is not None and age <= warn_days * DAY:
            state = "ok"
        elif vm["unread"]:  # a newer task could not be read, and it may hold a good backup
            state = "unknown"
        elif age is not None:
            state = "bad" if age > bad_days * DAY else "warn"
        else:
            state = "unknown" if cut_short else "none"
        return {
            "vmid": vm["vmid"],
            "state": state,
            "age": None if age is None else round(age),
            "failed_age": None if failed is None or state == "skipped" else round(now - failed),
            "running": vm["running"],
        }
