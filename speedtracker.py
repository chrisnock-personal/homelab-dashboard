"""Speedtest Tracker card: the latest internet speed test, read from a Speedtest Tracker server.

The browser never talks to the tracker. The address comes from .env or Settings (SPEEDTEST_TRACKER_URL, for
example https://192.0.2.70); the API token is a write-only secret (SPEEDTEST_TRACKER_TOKEN), sent as a Bearer token.
The token stays on the server: it is never sent to the page, never logged, and never put in an error message.

One read is made: GET /api/v1/results?page[size]=1&sort=-created_at (the newest result). Units, from the tracker's
source: download and upload arrive in bytes per second (converted here to megabits per second, Mbps), and ping
arrives in milliseconds. A field the tracker leaves empty stays None, so the card shows "not measured", never 0.
If the tracker cannot be read, the last good figures are shown and marked old.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds
OLD_AFTER_S = 2 * 24 * 3600  # a result older than two days is marked old
RESULT_PATH = "/api/v1/results"


class SpeedtestTrackerError(Exception):
    """A read failed. The message is safe to show: it never contains the token."""


def _empty_row() -> dict[str, Any]:
    return {"download_mbps": None, "upload_mbps": None, "ping_ms": None, "ran_at": None, "status": None,
            "old": False, "at": None}


class SpeedtestTrackerReader:
    def __init__(self, url: str, token: str, transport: Optional[httpx.AsyncBaseTransport] = None,
                 clock: Callable[[], float] = time.time):
        self.url = url.strip().rstrip("/")
        self.token = token
        self.transport = transport
        self.clock = clock
        self.last_good: Optional[dict[str, Any]] = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.token)

    def _failed(self, exc: SpeedtestTrackerError) -> dict[str, Any]:
        log.warning("Speedtest Tracker could not be read: %s", exc)
        if self.last_good is None:
            return {"ok": False, "stale": False, "state": "error", "error": str(exc), **_empty_row()}
        return {"ok": False, "stale": True, "state": "stale", "error": str(exc), **self.last_good}

    async def read(self) -> dict[str, Any]:
        """One reading of the tracker. Returns the row for the card."""
        if not self.configured:
            return {"ok": False, "stale": False, "state": "unset", "error": "Speedtest Tracker is not set up", **_empty_row()}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                body = await self._get(client)
            row = _row(body, self.clock())
        except SpeedtestTrackerError as exc:
            return self._failed(exc)
        self.last_good = row
        return {"ok": True, "stale": False, "error": None, **row}

    async def _get(self, client: httpx.AsyncClient) -> Any:
        try:
            resp = await client.get(f"{self.url}{RESULT_PATH}", params={"page[size]": 1, "sort": "-created_at"},
                                    headers={"Accept": "application/json", "Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError:
            raise SpeedtestTrackerError("could not reach the tracker")
        if resp.status_code in (401, 403):
            raise SpeedtestTrackerError("the token was refused")
        if resp.status_code != 200:
            raise SpeedtestTrackerError(f"the tracker replied HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise SpeedtestTrackerError("the reply was not JSON")


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def _row(body: Any, now: float) -> dict[str, Any]:
    """The newest result as a card row. state: "ok" (figures), "none" (no test yet), "not-measured" (a run with no speeds),
    "not-finished" (the last run failed, was skipped or is still going)."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        raise SpeedtestTrackerError("the reply was not in the expected shape")
    if not data:
        return {"state": "none", **_empty_row(), "at": now}
    result = data[0]
    if not isinstance(result, dict):
        raise SpeedtestTrackerError("the reply was not in the expected shape")
    status = result.get("status") if isinstance(result.get("status"), str) else None
    download = _number(result.get("download"))
    upload = _number(result.get("upload"))
    ping = _number(result.get("ping"))
    ran_at, ran_epoch = _when(result.get("created_at"))
    old = ran_epoch is not None and now - ran_epoch > OLD_AFTER_S
    if status not in (None, "completed"):
        state = "not-finished"  # failed, skipped or still running: shown as such, never as a speed
    elif download is None and upload is None:
        state = "not-measured"  # a run with no speeds: shown as not measured, never as 0
    else:
        state = "ok"
    return {
        "state": state,
        "download_mbps": round(download * 8 / 1_000_000, 1) if download is not None else None,
        "upload_mbps": round(upload * 8 / 1_000_000, 1) if upload is not None else None,
        "ping_ms": round(ping, 1) if ping is not None else None,
        "ran_at": ran_at,
        "status": status,
        "old": old,
        "at": now,
    }


def _when(text: Any) -> tuple[Optional[str], Optional[float]]:
    """The tracker's created_at ("YYYY-MM-DD HH:MM:SS"). It is read as UTC; a few hours' difference does not matter for the two-day mark."""
    if not isinstance(text, str):
        return None, None
    try:
        when = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return text[:40], None
    return text, when.timestamp()
