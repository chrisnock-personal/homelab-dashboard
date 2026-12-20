"""Family calendar events: one or more days, all-day or timed, for one person.

Dates and times are kept as wall-clock text ("2026-12-24", "18:30"), so a clock change never moves an event.
Events are stored in events.json (atomic write, a .bak copy, one lock for edits)."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from chores import CONTROL_RE, monday_of, parse_day
from people import PeopleError

MAX_TITLE = 80
MAX_SPAN_DAYS = 31          # an event can run for at most a month
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def clean_title(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_TITLE or CONTROL_RE.search(value):
        raise PeopleError(400, f"The title must be 1 to {MAX_TITLE} characters.")
    return value.strip()


def clean_time(value: Any, label: str) -> Optional[str]:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not TIME_RE.match(value):
        raise PeopleError(400, f"{label} must be a time such as 18:30.")
    return value


def normalise(fields: dict[str, Any], old: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Checks every field of an event. Missing fields come from `old` when editing."""
    merged = {**(old or {}), **fields}
    start = parse_day(merged.get("date"), "Date").isoformat()
    first = date.fromisoformat(start)
    end_day = merged.get("end_date") or start
    last = parse_day(end_day, "End date")
    if last < first or (last - first).days > MAX_SPAN_DAYS:
        raise PeopleError(400, f"An event ends on or after its first day and lasts at most {MAX_SPAN_DAYS} days.")
    all_day = merged.get("all_day", False)
    if not isinstance(all_day, bool):
        raise PeopleError(400, "All day must be yes or no.")
    begin = None if all_day else clean_time(merged.get("start"), "Start time")
    finish = None if all_day else clean_time(merged.get("end"), "End time")
    if not all_day and begin is None:
        raise PeopleError(400, "Give a start time, or make it an all-day event.")
    if begin and finish and last == first and finish <= begin:
        raise PeopleError(400, "The end time must be after the start time.")
    person_id = str(merged.get("person_id") or "")
    if not person_id:
        raise PeopleError(400, "Pick who the event is for.")
    return {"title": clean_title(merged.get("title")), "person_id": person_id, "date": start, "end_date": last.isoformat(),
            "all_day": all_day, "start": begin, "end": finish}


def month_grid(first: date) -> tuple[date, date]:
    """The six-week grid that shows a month: Monday first, always 42 days."""
    start = monday_of(first.replace(day=1))
    return start, start + timedelta(days=41)


def parse_month(value: Optional[str], today: date) -> date:
    if not value:
        return today.replace(day=1)
    if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", value):
        raise PeopleError(400, "Month must look like 2026-12.")
    return date(int(value[:4]), int(value[5:]), 1)


def expand(events: list[dict[str, Any]], first: date, last: date) -> dict[str, list[dict[str, Any]]]:
    """{day: [events]} for the days in [first, last]. Each day's list is sorted: all-day first, then by time, then title."""
    out: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        begin, finish = date.fromisoformat(event["date"]), date.fromisoformat(event["end_date"])
        day = max(begin, first)
        while day <= min(finish, last):
            out.setdefault(day.isoformat(), []).append(event)
            day += timedelta(days=1)
    for day_events in out.values():
        day_events.sort(key=lambda e: (not e["all_day"], e["start"] or "", e["title"].lower()))
    return out


class EventStore:
    """Reads events.json on each use. Writes are atomic and keep a .bak copy."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.backup = self.path.with_name(self.path.name + ".bak")
        self._lock = threading.Lock()

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            items = data["events"]
            if not isinstance(items, list) or not all(isinstance(e, dict) and "id" in e for e in items):
                raise ValueError("bad shape")
            return items
        except (OSError, ValueError, KeyError, TypeError):
            raise PeopleError(500, "events.json could not be read. Restore events.json.bak or fix the file. The other tabs are not affected.")

    def _write(self, items: list[dict[str, Any]]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "events": items}, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        if self.path.exists():
            shutil.copy2(self.path, self.backup)
        os.replace(tmp, self.path)

    def raw(self) -> list[dict[str, Any]]:
        return self._read()

    def in_range(self, first: date, last: date) -> list[dict[str, Any]]:
        """Events that touch the range, as stored."""
        return [e for e in self._read()
                if date.fromisoformat(e["end_date"]) >= first and date.fromisoformat(e["date"]) <= last]

    def add(self, fields: dict[str, Any], created_by: str) -> dict[str, Any]:
        with self._lock:
            items = self._read()
            event = {"id": secrets.token_hex(6), "created_by": created_by, **normalise(fields)}
            items.append(event)
            self._write(items)
            return event

    def edit(self, event_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            items = self._read()
            old = self._find(items, event_id)
            changes = {k: fields[k] for k in ("title", "person_id", "date", "end_date", "all_day", "start", "end") if k in fields}
            updated = {**old, **normalise(changes, old)}
            items[items.index(old)] = updated
            self._write(items)
            return updated

    def delete(self, event_id: str) -> None:
        with self._lock:
            items = self._read()
            items.remove(self._find(items, event_id))
            self._write(items)

    def find(self, event_id: str) -> dict[str, Any]:
        return self._find(self._read(), event_id)

    def _find(self, items: list[dict[str, Any]], event_id: str) -> dict[str, Any]:
        for e in items:
            if e["id"] == event_id:
                return e
        raise PeopleError(404, "No such event.")
