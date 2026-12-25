"""Read-only events from Home Assistant calendars, shown next to the family's own events (#29).

Each calendar is paired with the person it belongs to. The pairs are chosen in Settings > Services > Home Assistant
and saved in the settings database; HA_CALENDARS in .env is the first-start value. Events are read on the server with
the existing HA token, kept for 15 minutes, and shown only to signed-in people. When HA cannot be reached, the last
copy is shown with its age. Times are the wall-clock times Home Assistant reports; all-day ends are exclusive in HA
and are stored inclusive here."""
from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import OrderedDict
from datetime import date, datetime, time as clock_time, timedelta
from typing import Any, Callable, Optional, TypeVar

from smarthome import HomeAssistant, HomeAssistantError

log = logging.getLogger("homelab.outside_calendar")

CALENDAR_RE = re.compile(r"^calendar\.[a-z0-9_]{1,80}$")
PERSON_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
CACHE_SECONDS = 15 * 60   # a fresh copy is kept this long
RETRY_SECONDS = 60        # after a failure, wait this long before asking Home Assistant again
MAX_CACHE_ENTRIES = 64    # one entry per calendar per month viewed; the oldest is dropped first
MAX_HA_CALENDARS = 8      # the most calendars the family calendar reads
MAX_TITLE = 80
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

Pairs = tuple[tuple[str, str], ...]
K = TypeVar("K")
V = TypeVar("V")


def parse_calendars(text: str) -> Pairs:
    """calendar.entity=person-id pairs. A bad entry is logged and skipped; it never stops the dashboard from starting."""
    pairs: list[tuple[str, str]] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        entity, sep, person = (x.strip() for x in part.partition("="))
        if not sep or not CALENDAR_RE.match(entity) or not PERSON_RE.match(person):
            log.warning("HA_CALENDARS entry skipped (it must look like calendar.family=person-id): %r", part[:60])
            continue
        pairs.append((entity, person))
    return tuple(pairs[:MAX_HA_CALENDARS])


def format_calendars(pairs: Pairs) -> str:
    """The stored text form of the pairs: calendar.entity=person-id, comma separated."""
    return ",".join(f"{entity}={person}" for entity, person in pairs)


def calendar_label(entity: str) -> str:
    return "Home Assistant: " + entity[len("calendar."):].replace("_", " ")


def clean_title(value: Any) -> str:
    """Plain text only: control characters become spaces and the title is short."""
    if not isinstance(value, str):
        return "(no title)"
    text = CONTROL_CHARS.sub(" ", value).strip()
    return text[:MAX_TITLE] if text else "(no title)"


def _point(value: Any) -> Optional[tuple[date, Optional[str]]]:
    """A Home Assistant start or end: {"date": ...} for all day, or {"dateTime": ...} with a time."""
    if not isinstance(value, dict):
        return None
    try:
        if isinstance(value.get("dateTime"), str):
            moment = datetime.fromisoformat(value["dateTime"])
            return moment.date(), moment.strftime("%H:%M")
        if isinstance(value.get("date"), str):
            return date.fromisoformat(value["date"]), None
    except ValueError:
        return None
    return None


def to_event(raw: dict[str, Any], entity: str, person_id: str) -> Optional[dict[str, Any]]:
    """One Home Assistant event in the shape the calendar page uses. None when its times cannot be read."""
    begin, end = _point(raw.get("start")), _point(raw.get("end"))
    if begin is None:
        return None
    start_day, start_time = begin
    all_day = start_time is None
    if end is None:
        end_day, end_time = start_day, start_time
    else:
        end_day, end_time = end
    if all_day:
        # HA's end date for an all-day event is the day after the last day.
        end_day = end_day - timedelta(days=1)
    elif end_time == "00:00" and end_day > start_day:
        # A timed event that finishes at midnight ends on the day before.
        end_day = end_day - timedelta(days=1)
        end_time = None
    if end_day < start_day:
        end_day = start_day
    title = clean_title(raw.get("summary"))
    key = f"{entity}|{start_day.isoformat()}|{start_time or ''}|{title}"
    return {
        "id": "ha-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12],
        "title": title, "person_id": person_id, "date": start_day.isoformat(), "end_date": end_day.isoformat(),
        "all_day": all_day, "start": None if all_day else start_time, "end": None if all_day or end_time is None else end_time,
        "source": calendar_label(entity), "readonly": True, "created_by": None,
    }


def remember(store: "OrderedDict[K, V]", key: K, value: V) -> None:
    """Stores a value and drops the oldest entries beyond MAX_CACHE_ENTRIES, so the caches cannot grow without limit."""
    store[key] = value
    store.move_to_end(key)
    while len(store) > MAX_CACHE_ENTRIES:
        store.popitem(last=False)


class OutsideCalendars:
    """Reads the configured calendars for one month grid. `source()` returns the current Home Assistant client and the
    pairs on each call. Settings saves rebuild the pairs at once. A new HA token is used at once (the token change
    rebuilds the client). A new HA address needs a restart, like the other Smart home settings."""

    def __init__(self, source: Callable[[], tuple[Optional[HomeAssistant], Pairs]], clock: Callable[[], float] = time.monotonic):
        self._source = source
        self._clock = clock
        self._copies: OrderedDict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._failed: OrderedDict[tuple[str, str, str], tuple[float, str]] = OrderedDict()

    async def grid(self, first: date, last: date) -> dict[str, Any]:
        """{"events": [...], "calendars": [...]}. Events are plain dicts for the grid; calendars give each one's state."""
        client, pairs = self._source()
        if client is None or not pairs:
            return {"events": [], "calendars": []}
        start = datetime.combine(first, clock_time.min).astimezone().isoformat()
        end = datetime.combine(last + timedelta(days=1), clock_time.min).astimezone().isoformat()
        events: list[dict[str, Any]] = []
        calendars: list[dict[str, Any]] = []
        now = self._clock()
        for entity, person_id in pairs:
            key = (entity, first.isoformat(), last.isoformat())
            copy = self._copies.get(key)
            status: dict[str, Any] = {"entity": entity, "label": calendar_label(entity), "person_id": person_id}
            failure = self._failed.get(key)
            if copy and now - copy[0] < CACHE_SECONDS:
                items, age, state = copy[1], now - copy[0], "ok"
            elif failure and now - failure[0] < RETRY_SECONDS:
                # Home Assistant failed a moment ago: do not ask again yet; show the last copy, or say there is none.
                if copy:
                    items, age, state = copy[1], now - copy[0], "stale"
                else:
                    items, age, state = [], 0.0, "unreachable"
                    status["message"] = failure[1]
            else:
                try:
                    raw = await client.calendar_events(entity, start, end)
                    items = [e for e in (to_event(r, entity, person_id) for r in raw) if e is not None]
                    remember(self._copies, key, (now, items))
                    self._failed.pop(key, None)
                    age, state = 0.0, "ok"
                except HomeAssistantError as exc:
                    remember(self._failed, key, (now, str(exc)))
                    log.warning("Outside calendar %s could not be read: %s", entity, exc.kind)
                    if copy:
                        items, age, state = copy[1], now - copy[0], "stale"
                    else:
                        items, age, state = [], 0.0, "unreachable"
                        status["message"] = str(exc)
            status.update({"state": state, "age_minutes": int(age // 60) if state == "stale" else 0})
            calendars.append(status)
            events.extend(items)
        return {"events": events, "calendars": calendars}
