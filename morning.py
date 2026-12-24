"""Morning summary by ntfy (#166).

Once a day, at MORNING_SUMMARY_TIME (local time), one ntfy message lists what needs attention. Off unless
MORNING_SUMMARY is "attention" (send only when the list is not empty) or "always" (also send when all is clear).
The text has names and numbers only: no addresses and no secrets.

State is kept in a small JSON file, so a restart never sends a second message for the same day. A failed send
is retried every RETRY_S until the day ends; a day with no answer from ntfy is never sent twice.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("homelab-dashboard")

RETRY_S = 15 * 60
KEEP_LOG = 10
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
MODES = ("off", "attention", "always")


DEFAULT_ZONE = "Europe/London"


def parse_zone(text: str) -> Optional[str]:
    """An IANA zone name such as Europe/London, or None when it is not one. Blank means the default (#189)."""
    value = (text or "").strip() or DEFAULT_ZONE
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return value


def local_now(zone: str, instant: Optional[datetime] = None) -> datetime:
    """The wall-clock time in the zone, as a naive datetime, so 07:30 means 07:30 there (#189).
    instant is for tests; the default is now."""
    tz = ZoneInfo(parse_zone(zone) or DEFAULT_ZONE)
    return (instant.astimezone(tz) if instant else datetime.now(tz)).replace(tzinfo=None)


def parse_time(text: str) -> Optional[dtime]:
    match = TIME_RE.match((text or "").strip())
    return dtime(int(match.group(1)), int(match.group(2))) if match else None


def build(items: list[str], day: str) -> tuple[str, str]:
    """The title and the body. Items are plain lines already checked for addresses by the caller."""
    if not items:
        return f"Dashboard: all clear, {day}", "Nothing needs attention today."
    title = f"Dashboard: {len(items)} item{'' if len(items) == 1 else 's'}"
    return title, "\n".join(f"- {item}" for item in items)


def is_due(now: datetime, at: dtime, last_day: str) -> bool:
    return now.time() >= at and now.date().isoformat() != last_day


class SummaryState:
    """last_day: the day a message was sent or deliberately not sent. last_attempt: the last failed try (epoch s).
    The state is also kept in memory for this run, so a file that cannot be written never causes a second message."""

    def __init__(self, path: Path):
        self.path = path
        self.memory: Optional[dict[str, Any]] = None

    def _read_file(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {"last_day": str(data.get("last_day", "")), "last_attempt": float(data.get("last_attempt", 0) or 0),
                        "log": list(data.get("log", []))[-KEEP_LOG:]}
        except (OSError, ValueError, TypeError):
            pass
        return {"last_day": "", "last_attempt": 0.0, "log": []}

    def load(self) -> dict[str, Any]:
        if self.memory is None:
            self.memory = self._read_file()
        return json.loads(json.dumps(self.memory))

    def save(self, state: dict[str, Any]) -> None:
        self.memory = json.loads(json.dumps(state))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            log.warning("morning summary state could not be saved; this run still remembers the day")

    def record(self, state: dict[str, Any], at: datetime, outcome: str, final: bool, epoch: float) -> None:
        state["log"] = (state["log"] + [{"at": at.isoformat(timespec="minutes"), "outcome": outcome}])[-KEEP_LOG:]
        if final:
            state["last_day"] = at.date().isoformat()
        else:
            state["last_attempt"] = epoch
        self.save(state)


@dataclass
class Settings:
    mode: str
    at: dtime


Collect = Callable[[], Awaitable[list[str]]]
Deliver = Callable[[str, str], Awaitable[tuple[bool, str]]]


async def run_once(now: datetime, epoch: float, settings: Settings, collect: Collect, deliver: Deliver,
                   state: SummaryState) -> Optional[str]:
    """One check. Returns what happened (for the log and the tests), or None when nothing was due."""
    if settings.mode not in ("attention", "always"):
        return None
    data = state.load()
    if not is_due(now, settings.at, data["last_day"]):
        return None
    if data["last_attempt"] and epoch - data["last_attempt"] < RETRY_S:
        return None
    items = await collect()
    if not items and settings.mode == "attention":
        state_text = "not sent (list clear)"
        state.record(data, now, state_text, final=True, epoch=epoch)
        return state_text
    title, body = build(items, now.date().isoformat())
    sent, reason = await deliver(title, body)
    if sent:
        outcome = f"{len(items)} item{'' if len(items) == 1 else 's'} sent" if items else "all clear sent"
        state.record(data, now, outcome, final=True, epoch=epoch)
        return outcome
    outcome = f"send failed ({reason}), will retry"
    state.record(data, now, outcome, final=False, epoch=epoch)
    return outcome
