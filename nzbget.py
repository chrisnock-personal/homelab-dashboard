"""NZBGet card: read-only download figures from an NZBGet server.

The browser never talks to NZBGet. The address and login come from .env:
NZBGET_URL (for example https://192.0.2.60:6789) and NZBGET_USERNAME and
NZBGET_PASSWORD. The password stays on the server: it is never sent to the
page, never logged, and never put in an error message.

Only two reads are made over JSON-RPC (status and listgroups). If the server
cannot be read, the last good figures are shown and marked old.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds per request
MB = 1024 * 1024


class NzbgetError(Exception):
    """A read failed. The message is safe to show: it never contains the password."""


class NzbgetReader:
    def __init__(self, url: str, username: str, password: str,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = url.strip().rstrip("/")
        self.username = username
        self.password = password
        self.transport = transport
        self.last_good: Optional[dict[str, Any]] = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.password)

    def _failed(self, exc: NzbgetError) -> dict[str, Any]:
        log.warning("NZBGet could not be read: %s", exc)
        base = self.last_good or {"download_mbps": None, "queue_items": None, "remaining_mb": None, "total_mb": None,
                                  "time_left_s": None, "paused": None, "at": None}
        return {"ok": False, "stale": self.last_good is not None, "error": str(exc), **base}

    async def read(self) -> dict[str, Any]:
        """One reading of the server. Returns a row for the card."""
        if not self.configured:
            return {"ok": False, "stale": False, "error": "NZBGet is not set up", "download_mbps": None,
                    "queue_items": None, "remaining_mb": None, "total_mb": None, "time_left_s": None, "paused": None, "at": None}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                status = await self._call(client, "status")
                groups = await self._call(client, "listgroups")
            figures = _figures(status, groups)
        except NzbgetError as exc:
            return self._failed(exc)
        self.last_good = {**figures, "at": time.time()}
        return {"ok": True, "stale": False, "error": None, **self.last_good}

    async def _call(self, client: httpx.AsyncClient, method: str) -> Any:
        try:
            resp = await client.post(f"{self.url}/jsonrpc", json={"method": method, "params": [], "id": 1},
                                     auth=(self.username, self.password))
        except httpx.HTTPError:
            raise NzbgetError("could not reach the server")
        if resp.status_code in (401, 403):
            raise NzbgetError("the login was refused")
        if resp.status_code != 200:
            raise NzbgetError(f"{method} failed (HTTP {resp.status_code})")
        try:
            body = resp.json()
        except ValueError:
            raise NzbgetError("the reply was not JSON")
        if not isinstance(body, dict) or "result" not in body:
            raise NzbgetError("the reply had no result")
        return body["result"]


def _figures(status: Any, groups: Any) -> dict[str, Any]:
    if not isinstance(status, dict) or not isinstance(groups, list):
        raise NzbgetError("the reply was not in the expected shape")
    rate = status.get("DownloadRate")
    remaining = status.get("RemainingSizeMB")
    paused = status.get("DownloadPaused")
    if not _is_number(rate) or rate < 0 or not _is_number(remaining) or remaining < 0 or not isinstance(paused, bool):
        raise NzbgetError("the status reply was not in the expected shape")
    # NZBGet reports the rate in bytes per second; time left is remaining data divided by that rate.
    mbps = round(rate / MB, 2)
    # The whole queue's size, so the card can show how much is done. None when NZBGet does not send the sizes.
    sizes = [g.get("FileSizeMB") for g in groups if isinstance(g, dict)]
    total = round(sum(sizes)) if sizes and all(_is_number(s) and s >= 0 for s in sizes) else None
    time_left = round(remaining * MB / rate) if rate > 0 and remaining > 0 else None
    return {
        "download_mbps": mbps,
        "queue_items": len(groups),
        "remaining_mb": round(remaining),
        "total_mb": total,
        "time_left_s": time_left,
        "paused": paused,
    }


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
