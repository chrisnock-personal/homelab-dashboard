"""Sonarr and Radarr card: read-only figures from the Arr apps.

The browser never talks to Sonarr or Radarr. Each app's address and API key
come from .env: SONARR_URL and SONARR_API_KEY, RADARR_URL and RADARR_API_KEY.
The key is sent in the X-Api-Key header and is never put in a URL, never
logged, and never shown on the page. Each key can control the app; the
Arr APIs have no read-only key.

Only GET requests are made. If an app cannot be read, its last good figures
are shown and marked old.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

import job_logs

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds per request
IMPORT_EVENT = 3  # history event type for a finished import (downloadFolderImported)
RECENT_DAYS = 7
STUCK_STATES = ("warning", "error")  # tracked download status that needs a look


class ArrError(Exception):
    """A read failed. The message is safe to show: it never contains the API key."""


class ArrApp:
    def __init__(self, name: str, url: str, api_key: str):
        self.name = name
        self.url = url.strip().rstrip("/")
        self.api_key = api_key.strip()

    @property
    def configured(self) -> bool:
        return bool(self.url and self.api_key)


class ArrReader:
    def __init__(self, apps: tuple[ArrApp, ...], transport: Optional[httpx.AsyncBaseTransport] = None):
        self.apps = apps
        self.transport = transport
        self.last_good: dict[str, dict[str, Any]] = {}

    @property
    def configured(self) -> bool:
        return any(app.configured for app in self.apps)

    async def read_all(self) -> list[dict[str, Any]]:
        rows = []
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
            for app in self.apps:
                if not app.configured:
                    continue
                rows.append(await self._read_app(client, app))
        return rows

    async def _read_app(self, client: httpx.AsyncClient, app: ArrApp) -> dict[str, Any]:
        try:
            figures = await _figures(client, app)
        except ArrError as exc:
            log.warning("%s could not be read: %s", app.name, exc)
            good = self.last_good.get(app.name)
            base = good or {"queued": None, "stuck": None, "imported_recent": None, "missing": None,
                            "warnings": None, "at": None}
            return {"name": app.name, "ok": False, "stale": good is not None, "error": str(exc), **base}
        self.last_good[app.name] = {**figures, "at": time.time()}
        return {"name": app.name, "ok": True, "stale": False, "error": None, **self.last_good[app.name]}


async def _figures(client: httpx.AsyncClient, app: ArrApp) -> dict[str, Any]:
    queue = await _get(client, app, "/api/v3/queue", {"page": 1, "pageSize": 200})
    records = _records(queue)
    total = queue.get("totalRecords") if isinstance(queue, dict) else None
    if not _is_count(total):
        total = len(records)
    stuck = sum(1 for r in records if isinstance(r, dict) and r.get("trackedDownloadStatus") in STUCK_STATES)

    since = (datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    history = await _get(client, app, "/api/v3/history/since", {"date": since, "eventType": IMPORT_EVENT})
    if not isinstance(history, list):
        raise ArrError("the history reply was not in the expected shape")

    missing = await _get(client, app, "/api/v3/wanted/missing", {"page": 1, "pageSize": 1})
    missing_total = missing.get("totalRecords") if isinstance(missing, dict) else None
    if not _is_count(missing_total):
        raise ArrError("the missing reply was not in the expected shape")

    health = await _get(client, app, "/api/v3/health", None)
    if not isinstance(health, list):
        raise ArrError("the health reply was not in the expected shape")

    return {"queued": total, "stuck": stuck, "imported_recent": len(history),
            "missing": missing_total, "warnings": len(health), "warning_list": health_list(health)}


MAX_WARNINGS = 50  # warnings kept for the pop-up; the count is always the full number
MAX_MESSAGE = 300  # longest message shown, the rest is cut
LEVELS = {"error": "error", "warning": "warning", "notice": "notice"}
REMOVED = "[line removed: it may hold a secret]"
# A private or local address in a message is replaced, never shown: the page may be seen by others.
PRIVATE = re.compile(r"(?i)\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
                     r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|127\.\d{1,3}\.\d{1,3}\.\d{1,3}|localhost)\b")
ADDRESS = "[address removed]"


def health_list(health: list[Any]) -> list[dict[str, str]]:
    """The app's own health warnings, cleaned: level, message as plain text, and a help link only when it is http(s).
    A message that looks like it holds a secret is replaced by a placeholder; a private address is removed."""
    out = []
    for item in health[:MAX_WARNINGS]:
        if not isinstance(item, dict):
            continue
        out.append({"level": LEVELS.get(str(item.get("type", "")).lower(), "notice"),
                    "message": clean_message(item.get("message")), "help": help_link(item.get("wikiUrl"))})
    return out


def clean_message(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    plain = "".join(ch for ch in text if ch.isprintable() or ch == " ")
    if job_logs.SECRET.search(plain) or job_logs.KEY_BEGIN in plain:
        return REMOVED
    return PRIVATE.sub(ADDRESS, plain)[:MAX_MESSAGE]


def help_link(url: Any) -> str:
    """Only a plain http or https link with no login part, no secret words and no private address."""
    if not isinstance(url, str) or not re.fullmatch(r"https?://[^\s\"'<>@]{1,300}", url):
        return ""
    if job_logs.SECRET.search(url) or PRIVATE.search(url):
        return ""
    return url


def _records(queue: Any) -> list[Any]:
    if isinstance(queue, dict) and isinstance(queue.get("records"), list):
        return queue["records"]
    raise ArrError("the queue reply was not in the expected shape")


async def _get(client: httpx.AsyncClient, app: ArrApp, path: str, params: Optional[dict[str, Any]]) -> Any:
    try:
        resp = await client.get(f"{app.url}{path}", params=params, headers={"X-Api-Key": app.api_key})
    except httpx.HTTPError:
        raise ArrError("could not reach the server")
    if resp.status_code in (401, 403):
        raise ArrError("the API key was refused")
    if resp.status_code != 200:
        raise ArrError(f"{path} failed (HTTP {resp.status_code})")
    try:
        return resp.json()
    except ValueError:
        raise ArrError("the reply was not JSON")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def apps_from_env(env: dict[str, str]) -> tuple[ArrApp, ...]:
    return (
        ArrApp("Sonarr", env.get("SONARR_URL", ""), env.get("SONARR_API_KEY", "")),
        ArrApp("Radarr", env.get("RADARR_URL", ""), env.get("RADARR_API_KEY", "")),
    )
