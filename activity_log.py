"""Action log: who did what to which target, and how it ended (#22).

Append-only JSON lines. Each action writes a "started" line before it is sent to
Proxmox or the container host, then a "finished" line with the result. A start with
no finish means the dashboard stopped mid-action, and is shown as "unknown".
Nobody can edit entries in the dashboard; old ones are dropped after RETENTION_DAYS.
Never record a PIN, a token, or the text of a request: callers pass short labels only.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

RETENTION_DAYS = 90
VIEW_LIMIT = 2000  # the most entries the admin page gets at once; the page says so when there are more
MAX_TEXT = 200
UNKNOWN = "Unknown: the dashboard stopped before the result was written"
ANONYMOUS = "Someone on the network"


class ActivityError(Exception):
    """The log could not be written. The action is then not sent."""


def _clip(value: Any) -> str:
    text = str(value) if value is not None else ""
    return text[:MAX_TEXT]


class ActionLog:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time, retention_days: int = RETENTION_DAYS,
                 max_bytes: int = 0):
        self.path = Path(path)
        self._clock = clock
        self._retention = retention_days * 86400
        # 0 = no size cap. The log is "owner decides" data, so the cap is off unless the owner sets it (#195).
        self._max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self._pruned_at: Optional[float] = None

    def _append(self, record: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A crash can leave the last line without its newline: start on a fresh line, so the new record is not joined to it.
            torn = self.path.exists() and self.path.stat().st_size > 0 and not self._ends_with_newline()
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(("\n" if torn else "") + json.dumps(record, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise ActivityError(f"The action log could not be written: {exc.strerror or exc}") from exc

    def _ends_with_newline(self) -> bool:
        with self.path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"

    def set_max_bytes(self, max_bytes: int) -> None:
        """Changes the size cap (0 = off). Read from the settings, so a change applies at the next prune."""
        self._max_bytes = max(0, int(max_bytes))

    def prune_if_due(self) -> None:
        """Runs prune() at most once a day. A failure is ignored: it must never stop an action."""
        now = self._clock()
        if self._pruned_at is not None and now - self._pruned_at < 86400:
            return
        self._pruned_at = now
        try:
            self.prune()
        except (OSError, ActivityError, KeyError, TypeError, ValueError):
            pass

    def begin(self, who: Optional[str], target: str, action: str) -> str:
        """Writes the start of an action. Raises ActivityError, so the caller sends nothing."""
        entry_id = secrets.token_hex(8)
        with self._lock:
            self._append({
                "kind": "started", "id": entry_id, "time": self._clock(),
                "who": _clip(who or ANONYMOUS), "target": _clip(target), "action": _clip(action),
            })
        return entry_id

    def finish(self, entry_id: str, ok: bool, result: str) -> None:
        """Writes the result of an action. A failure to write is logged, not raised: the action already ran."""
        with self._lock:
            try:
                self._append({"kind": "finished", "id": entry_id, "time": self._clock(), "ok": bool(ok), "result": _clip(result)})
            except ActivityError:
                pass

    def entries(self, who: Optional[str] = None, target: Optional[str] = None,
                day_from: Optional[float] = None, day_to: Optional[float] = None, limit: int = 200) -> list[dict[str, Any]]:
        """Newest first. Each action is one entry: its start, merged with its result when there is one."""
        starts: dict[str, dict[str, Any]] = {}
        results: dict[str, dict[str, Any]] = {}
        for record in self._read():
            if record.get("kind") == "started":
                starts[record["id"]] = record
            elif record.get("kind") == "finished":
                results[record["id"]] = record
        out: list[dict[str, Any]] = []
        for entry_id, start in starts.items():
            if who is not None and start["who"] != who:
                continue
            if target is not None and target.lower() not in start["target"].lower():
                continue
            if day_from is not None and start["time"] < day_from:
                continue
            if day_to is not None and start["time"] >= day_to:
                continue
            finish = results.get(entry_id)
            out.append({
                "id": entry_id, "time": start["time"], "who": start["who"], "target": start["target"], "action": start["action"],
                "ok": finish["ok"] if finish else None,
                "result": finish["result"] if finish else UNKNOWN,
            })
        out.sort(key=lambda e: e["time"], reverse=True)
        return out[:limit]

    def prune(self) -> int:
        """Drops entries older than the retention period, then, if a size cap is set, the oldest
        finished entries until the file fits. An action with no result yet is never dropped.
        Returns how many lines were removed."""
        cutoff = self._clock() - self._retention
        with self._lock:
            records = list(self._read())
            starts_old = {r["id"] for r in records if r.get("kind") == "started" and r["time"] < cutoff}
            keep = [r for r in records if r["id"] not in starts_old]
            if self._max_bytes > 0:
                keep = self._fit_size(keep)
            removed = len(records) - len(keep)
            if removed:
                tmp = self.path.with_suffix(".tmp")
                with tmp.open("w", encoding="utf-8") as fh:
                    for r in keep:
                        fh.write(json.dumps(r, separators=(",", ":")) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            return removed

    def _fit_size(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drops the oldest finished actions (both lines) until the lines fit the cap.
        A start with no result yet is kept, so a running action is never lost."""
        lines = {id(r): len(json.dumps(r, separators=(",", ":"))) + 1 for r in records}
        total = sum(lines.values())
        if total <= self._max_bytes:
            return records
        finished = {r["id"] for r in records if r.get("kind") == "finished"}
        order = sorted((r for r in records if r.get("kind") == "started" and r["id"] in finished),
                       key=lambda r: r["time"])
        drop: set[str] = set()
        for start in order:
            if total <= self._max_bytes:
                break
            drop.add(start["id"])
            total -= sum(lines[id(r)] for r in records if r["id"] == start["id"])
        return [r for r in records if r["id"] not in drop]

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a torn last line after a crash is skipped, never shown
        return records


def day_epoch(text: Optional[str]) -> Optional[float]:
    """Start of a local day written YYYY-MM-DD, or None when no date is given."""
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").timestamp()
    except ValueError:
        raise ActivityError("Dates must look like 2026-12-23.")
