"""Plex card: read-only streams, viewers and library counts from a Plex Media Server.

The browser never talks to Plex. The address and token come from .env:
PLEX_URL and PLEX_TOKEN. The token is sent in the X-Plex-Token header, is
never put in a URL, never logged, and never shown on the page. A token from
the server owner's account can see wide account data.

Only GET requests are made. If the server cannot be read, the last good
figures are shown and marked old.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds per request


class PlexError(Exception):
    """A read failed. The message is safe to show: it never contains the token."""


class PlexReader:
    def __init__(self, url: str, token: str, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = url.strip().rstrip("/")
        self.token = token.strip()
        self.transport = transport
        self.last_good: Optional[dict[str, Any]] = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.token)

    async def read(self) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False, "stale": False, "error": "Plex is not set up", "streams": None,
                    "viewers": None, "paused": None, "libraries": None, "at": None}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                figures = await self._figures(client)
        except PlexError as exc:
            log.warning("Plex could not be read: %s", exc)
            base = self.last_good or {"streams": None, "viewers": None, "paused": None,
                                      "libraries": None, "at": None}
            return {"ok": False, "stale": self.last_good is not None, "error": str(exc), **base}
        self.last_good = {**figures, "at": time.time()}
        return {"ok": True, "stale": False, "error": None, **self.last_good}

    async def _figures(self, client: httpx.AsyncClient) -> dict[str, Any]:
        sessions = await self._get(client, "/status/sessions")
        items = _metadata(sessions)
        users = {(item.get("User") or {}).get("title") for item in items}
        users.discard(None)
        paused = sum(1 for item in items if (item.get("Player") or {}).get("state") == "paused")

        sections = await self._get(client, "/library/sections")
        directories = sections.get("Directory") if isinstance(sections, dict) else None
        if not isinstance(directories, list):
            raise PlexError("the libraries reply was not in the expected shape")
        libraries = []
        for directory in directories:
            key, title = directory.get("key"), directory.get("title")
            if not isinstance(key, (str, int)) or not isinstance(title, str):
                raise PlexError("the libraries reply was not in the expected shape")
            count = await self._get(client, f"/library/sections/{key}/all",
                                    {"X-Plex-Container-Start": "0", "X-Plex-Container-Size": "0"})
            total = count.get("totalSize") if isinstance(count, dict) else None
            if total is None:
                total = (count.get("size") if isinstance(count, dict) else None)
            if not _is_count(total):
                raise PlexError("the library count was not in the expected shape")
            libraries.append({"name": title, "items": total})

        return {"streams": len(items), "viewers": len(users), "paused": paused, "libraries": libraries}

    async def _get(self, client: httpx.AsyncClient, path: str, extra: Optional[dict[str, str]] = None) -> Any:
        headers = {"X-Plex-Token": self.token, "Accept": "application/json"}
        if extra:
            headers.update(extra)
        try:
            resp = await client.get(f"{self.url}{path}", headers=headers)
        except httpx.HTTPError:
            raise PlexError("could not reach the server")
        if resp.status_code in (401, 403):
            raise PlexError("the token was refused")
        if resp.status_code != 200:
            raise PlexError(f"{path} failed (HTTP {resp.status_code})")
        try:
            body = resp.json()
        except ValueError:
            raise PlexError("the reply was not JSON")
        container = body.get("MediaContainer") if isinstance(body, dict) else None
        if not isinstance(container, dict):
            raise PlexError("the reply had no MediaContainer")
        return container


def _metadata(container: dict[str, Any]) -> list[dict[str, Any]]:
    items = container.get("Metadata", [])
    if not isinstance(items, list):
        raise PlexError("the sessions reply was not in the expected shape")
    return [item for item in items if isinstance(item, dict)]


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
