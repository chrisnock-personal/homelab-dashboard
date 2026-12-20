"""Chores on the Family tab: a file-backed store, the Monday-to-Sunday week, repeats, and safe edits.

Rules (owner's starting choices, see issue #14):
- Points are only points.
- Members tick only their own chores; admins tick any. Only admins add, edit, delete or set points.
- Ticking and undoing work on the day the chore is due, so a missed chore stays missed.
- Changing a chore or deleting it affects this week onwards; past weeks never change.
"""
import json
import os
import re
import secrets
import shutil
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from people import PeopleError

REPEATS = ("once", "daily", "weekly")
MAX_POINTS = 100
MAX_TITLE = 60
MAX_DUE = 20
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def parse_day(value: Any, name: str) -> date:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise PeopleError(400, f"{name} must be a date like 2026-12-21.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise PeopleError(400, f"{name} is not a real date.")


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def week_days(monday: date) -> list[date]:
    return [monday + timedelta(days=i) for i in range(7)]


def clean_title(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PeopleError(400, "A chore needs a title.")
    text = value.strip()
    if len(text) > MAX_TITLE or CONTROL_RE.search(text):
        raise PeopleError(400, f"The title must be up to {MAX_TITLE} characters, with no control characters.")
    return text


def clean_points(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_POINTS:
        raise PeopleError(400, f"Points must be a whole number from 0 to {MAX_POINTS}.")
    return value


def clean_due(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value.strip()) > MAX_DUE or CONTROL_RE.search(value):
        raise PeopleError(400, f"The due tag must be up to {MAX_DUE} characters, such as \"by Tue\" or \"by 8pm\".")
    return value.strip()


def clean_repeat(value: Any) -> str:
    if value not in REPEATS:
        raise PeopleError(400, "Repeat must be once, daily or weekly.")
    return value


def occurs_on(chore: dict[str, Any], day: date) -> bool:
    start = date.fromisoformat(chore["start"])
    until = date.fromisoformat(chore["until"]) if chore.get("until") else None
    if day < start or (until is not None and day > until):
        return False
    if chore["repeat"] == "once":
        return day == start
    if chore["repeat"] == "weekly":
        anchor = date.fromisoformat(chore.get("anchor") or chore["start"])  # the weekday never changes on edit
        return day.weekday() == anchor.weekday()
    return True


class ChoreStore:
    """Reads chores.json on each use. Writes are atomic and keep a .bak copy. Edits are serialised by a lock."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.backup = self.path.with_name(self.path.name + ".bak")
        self._lock = threading.Lock()

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            items = data["chores"]
            if not isinstance(items, list) or not all(isinstance(c, dict) and "id" in c for c in items):
                raise ValueError("bad shape")
            return items
        except (OSError, ValueError, KeyError, TypeError):
            raise PeopleError(500, "chores.json could not be read. Restore chores.json.bak or fix the file. The other tabs are not affected.")

    def _write(self, items: list[dict[str, Any]]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "chores": items}, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        if self.path.exists():
            shutil.copy2(self.path, self.backup)
        os.replace(tmp, self.path)

    def raw(self) -> list[dict[str, Any]]:
        return self._read()

    def _find(self, items: list[dict[str, Any]], chore_id: str) -> dict[str, Any]:
        for c in items:
            if c["id"] == chore_id:
                return c
        raise PeopleError(404, "No such chore.")

    def add(self, fields: dict[str, Any], today: date) -> dict[str, Any]:
        with self._lock:
            items = self._read()
            chore = {
                "id": secrets.token_hex(6),
                "title": clean_title(fields.get("title")),
                "person_id": str(fields.get("person_id") or ""),
                "points": clean_points(fields.get("points", 0)),
                "due": clean_due(fields.get("due")),
                "repeat": clean_repeat(fields.get("repeat", "once")),
                "start": parse_day(fields.get("start") or today.isoformat(), "Start").isoformat(),
                "anchor": None,
                "until": None,
                "done": {},
            }
            if not chore["person_id"]:
                raise PeopleError(400, "Pick who the chore is for.")
            chore["anchor"] = chore["start"]
            items.append(chore)
            self._write(items)
            return chore

    def edit(self, chore_id: str, fields: dict[str, Any], today: date) -> dict[str, Any]:
        """Changes the chore from this week onwards. The old version ends the day before this week; its past ticks stay with it."""
        with self._lock:
            items = self._read()
            old = self._find(items, chore_id)
            this_monday = monday_of(today)
            if old.get("until") and date.fromisoformat(old["until"]) < this_monday:
                raise PeopleError(409, "This chore has already ended, so it cannot be changed. Add a new one instead.")
            anchor = date.fromisoformat(old.get("anchor") or old["start"])
            if old["repeat"] == "once" and date.fromisoformat(old["start"]) < this_monday:
                raise PeopleError(400, "A one-off chore from a past week can't be changed. Add a new one instead.")
            new = {**old, "done": {}, "anchor": anchor.isoformat()}
            for key in ("title", "person_id", "points", "due", "repeat"):
                if key in fields:
                    new[key] = fields[key]
            new["title"] = clean_title(new["title"])
            new["points"] = clean_points(new["points"])
            new["due"] = clean_due(new["due"])
            new["repeat"] = clean_repeat(new["repeat"])
            if not new["person_id"]:
                raise PeopleError(400, "Pick who the chore is for.")
            # The new version starts this Monday (or at the anchor if that is later). A once-chore keeps its weekday this week.
            new["id"] = secrets.token_hex(6)
            if new["repeat"] == "once" and old["repeat"] != "once":
                new["start"] = (this_monday + timedelta(days=anchor.weekday())).isoformat()  # switched to once: keep its weekday
            elif new["repeat"] == "once":
                new["start"] = old["start"]  # already a one-off: keep its date, even in the future
            else:
                new["start"] = max(this_monday, anchor).isoformat()
            new["until"] = None
            # Ticks from this week onwards move to the new version; earlier ticks stay on the old one.
            moved = {d: v for d, v in old.get("done", {}).items() if date.fromisoformat(d) >= this_monday}
            old["done"] = {d: v for d, v in old.get("done", {}).items() if d not in moved}
            new["done"] = moved
            end = this_monday - timedelta(days=1)
            if date.fromisoformat(old["start"]) > end:
                items.remove(old)  # it never showed in a past week, so nothing to keep
            else:
                old["until"] = end.isoformat()
            items.append(new)
            self._write(items)
            return new

    def delete(self, chore_id: str, today: date) -> None:
        """Removes it from this week onwards. Past weeks keep their ticks and still show the chore."""
        with self._lock:
            items = self._read()
            chore = self._find(items, chore_id)
            end = monday_of(today) - timedelta(days=1)
            if date.fromisoformat(chore["start"]) > end:
                items.remove(chore)
            else:
                chore["until"] = end.isoformat()
            self._write(items)

    def week(self, monday: date, today: date) -> list[dict[str, Any]]:
        """The chores due in the week, one entry per due day, with who ticked and when."""
        out = []
        for chore in self._read():
            for day in week_days(monday):
                if occurs_on(chore, day):
                    out.append({"chore_id": chore["id"], "date": day.isoformat(), "title": chore["title"], "person_id": chore["person_id"],
                                "points": chore["points"], "due": chore["due"], "repeat": chore["repeat"],
                                "done": chore.get("done", {}).get(day.isoformat()),
                                "editable_today": day == today})
        return out

    def tick(self, chore_id: str, day: date, by: str, now_iso: str, today: date) -> dict[str, Any]:
        """Marks it done on its due day. Ticking twice keeps the first record (two devices can tick at once)."""
        with self._lock:
            items = self._read()
            chore = self._find(items, chore_id)
            self._check_day(chore, day, today)
            chore.setdefault("done", {})
            if day.isoformat() not in chore["done"]:
                chore["done"][day.isoformat()] = {"by": by, "at": now_iso}
            self._write(items)
            return chore["done"][day.isoformat()]

    def untick(self, chore_id: str, day: date, today: date) -> None:
        with self._lock:
            items = self._read()
            chore = self._find(items, chore_id)
            self._check_day(chore, day, today)
            chore.get("done", {}).pop(day.isoformat(), None)
            self._write(items)

    @staticmethod
    def _check_day(chore: dict[str, Any], day: date, today: date) -> None:
        if not occurs_on(chore, day):
            raise PeopleError(400, "That chore is not due on that day.")
        if day != today:
            raise PeopleError(409, "A chore can only be ticked or undone on the day it is due.")


def total_by_person(week: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """{person_id: {"due": n, "done": n, "points": earned}} for the week."""
    summary: dict[str, dict[str, int]] = {}
    for item in week:
        s = summary.setdefault(item["person_id"], {"due": 0, "done": 0, "points": 0, "points_due": 0})
        s["due"] += 1
        s["points_due"] += item["points"]
        if item["done"]:
            s["done"] += 1
            s["points"] += item["points"]
    return summary
