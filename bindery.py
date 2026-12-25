"""Bindery card (#66): read-only figures from Bindery, the book manager that replaces Readarr.

The browser never talks to Bindery. Its address and API key come from the
settings: BINDERY_URL and BINDERY_API_KEY (or the card secret saved on the
Settings tab). The key is sent in the X-Api-Key header, never in a URL, never
logged, and never shown on the page. Bindery's key can control the app, so
the card only makes GET requests.

Reply shapes are taken from Bindery's documented REST API and are NOT yet
checked against a real Bindery install. Until they are, a reply in an
unexpected shape is reported as "could not be read" rather than guessed at.

If Bindery cannot be read, its last good figures are kept and marked old.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds per request
STUCK_STATES = ("warning", "error")  # tracked download status that needs a look
NAME = "Bindery"


class BinderyError(Exception):
    """A read failed. The message is safe to show: it never contains the API key."""


class BinderyReader:
    def __init__(self, url: str, api_key: str, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = url.strip().rstrip("/")
        self.api_key = api_key.strip()
        self.transport = transport
        self.last_good: Optional[dict[str, Any]] = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.api_key)

    async def read(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
            try:
                figures = await _figures(client, self)
            except BinderyError as exc:
                log.warning("%s could not be read: %s", NAME, exc)
                good = self.last_good
                base = good or {"queued": None, "stuck": None, "missing": None, "warnings": None, "at": None}
                return {"name": NAME, "ok": False, "stale": good is not None, "error": str(exc), **base}
        self.last_good = {**figures, "at": time.time()}
        return {"name": NAME, "ok": True, "stale": False, "error": None, **self.last_good}


async def _figures(client: httpx.AsyncClient, reader: BinderyReader) -> dict[str, Any]:
    queue = await _get(client, reader, "/api/v1/queue", {"page": 1, "pageSize": 200})
    records = _list_of(queue, ("records", "items"), "the queue reply was not in the expected shape")
    total = queue.get("totalRecords") if isinstance(queue, dict) else None
    if not _is_count(total):
        total = len(records)
    stuck = sum(1 for r in records if isinstance(r, dict) and r.get("trackedDownloadStatus") in STUCK_STATES)

    missing = await _get(client, reader, "/api/v1/wanted/missing", {"page": 1, "pageSize": 1})
    missing_total = missing.get("totalRecords") if isinstance(missing, dict) else None
    if not _is_count(missing_total):
        raise BinderyError("the missing reply was not in the expected shape")

    health = await _get(client, reader, "/api/v1/health", None)
    if not isinstance(health, list):
        raise BinderyError("the health reply was not in the expected shape")

    return {"queued": total, "stuck": stuck, "missing": missing_total, "warnings": len(health)}


def _list_of(body: Any, keys: tuple[str, ...], message: str) -> list[Any]:
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in keys:
            if isinstance(body.get(key), list):
                return body[key]
    raise BinderyError(message)


async def _get(client: httpx.AsyncClient, reader: BinderyReader, path: str, params: Optional[dict[str, Any]]) -> Any:
    try:
        resp = await client.get(f"{reader.url}{path}", params=params, headers={"X-Api-Key": reader.api_key})
    except httpx.TimeoutException:
        raise BinderyError("the address did not answer in time")
    except httpx.HTTPError:
        raise BinderyError("could not reach the server")
    if resp.status_code in (401, 403):
        raise BinderyError("the API key was refused")
    if resp.status_code != 200:
        raise BinderyError(f"{path} failed (HTTP {resp.status_code})")
    try:
        return resp.json()
    except ValueError:
        raise BinderyError("the reply was not JSON")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
