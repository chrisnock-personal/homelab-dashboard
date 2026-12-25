"""GitHub card: merges, pull requests and issues across all the owner's repositories (issue #269).

The browser never talks to GitHub. The token is a read-only token (GITHUB_TOKEN), a write-only secret set under
Settings, Services. Its scope is Pull requests (read) and Metadata (read). It is sent as a Bearer token, stays on
the server, and is never logged or put in an error.

Reads, paged (100 per page, GitHub's largest):
  GET /user/repos (the owner's repos, not archived, up to MAX_REPOS)
  GET /repos/{full}/pulls?state=closed&sort=updated (newest first; paging stops once a page is older than the
      seven-day mark, since a pull request is updated no earlier than it was merged)
  GET /repos/{full}/pulls?state=open (every open pull request, no cut-off)
Merged today is counted from the local day of the dashboard's time zone (MORNING_SUMMARY_TZ). Open issues are the
repo's open_issues_count minus its open pull requests, because GitHub counts both in that number.

The server keeps one read for CACHE_S seconds, so a page refresh every few seconds does not reach GitHub again,
and concurrent requests share one read. After a failed read, no new read is tried for RETRY_AFTER_FAILURE_S seconds.
A changed token gives a new reader, so the cache is dropped.
If GitHub cannot be read, the last good totals are shown and marked old.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import httpx

import morning

log = logging.getLogger("homelab-dashboard")

API = "https://api.github.com"
TIMEOUT = 4.0  # seconds per request
PAGE = 100  # GitHub's largest page
MAX_REPOS = 60  # the card counts the first MAX_REPOS repos, and says so when there are more
MAX_REPO_PAGES = 5  # up to 500 repos are listed
MAX_PULL_PAGES = 10  # up to 1000 pull requests per repo and state
CACHE_S = 300  # one read of GitHub serves five minutes
RETRY_AFTER_FAILURE_S = 60  # after a failed read, no new read for a minute
CONCURRENCY = 4  # repos read at the same time
WEEK_S = 7 * 24 * 3600


class GithubError(Exception):
    """A read failed. The message is safe to show: it never contains the token."""


def _empty() -> dict[str, Any]:
    return {"merged_today": None, "merged_7d": None, "open_prs": None, "open_issues": None,
            "repos": [], "repo_count": None, "truncated": False, "at": None}


class GithubReader:
    def __init__(self, token: str, transport: Optional[httpx.AsyncBaseTransport] = None,
                 clock: Callable[[], float] = time.time, zone: str = ""):
        self.token = token.strip()
        self.transport = transport
        self.clock = clock
        self.zone = zone
        self.last_good: Optional[dict[str, Any]] = None
        self.requests = 0  # GitHub requests made by this reader (for tests; never shown)
        self._cache: Optional[dict[str, Any]] = None
        self._cache_until = 0.0
        self._last_error: Optional[GithubError] = None
        self._retry_at = 0.0
        self._lock: Optional[asyncio.Lock] = None

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def _failed(self, exc: GithubError) -> dict[str, Any]:
        log.warning("GitHub could not be read: %s", exc)
        if self.last_good is None:
            return {"ok": False, "stale": False, "state": "error", "error": str(exc), **_empty()}
        return {"ok": False, "stale": True, "state": "stale", "error": str(exc), **self.last_good}

    @staticmethod
    def _ok(totals: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "stale": False, "state": "ok", "error": None, **totals}

    def _cached(self, now: float) -> Optional[dict[str, Any]]:
        if self._cache is not None and now < self._cache_until:
            return self._ok(self._cache)
        if self._last_error is not None and now < self._retry_at:
            return self._failed(self._last_error)
        return None

    async def read(self) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False, "stale": False, "state": "unset", "error": "GitHub is not set up", **_empty()}
        hit = self._cached(self.clock())
        if hit is not None:
            return hit
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            now = self.clock()
            hit = self._cached(now)  # another request may have read GitHub while this one waited
            if hit is not None:
                return hit
            try:
                async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                    totals = await self._read_all(client, now)
            except GithubError as exc:
                self._last_error = exc
                self._retry_at = now + RETRY_AFTER_FAILURE_S
                return self._failed(exc)
            self._cache = totals
            self._cache_until = now + CACHE_S
            self._last_error = None
            self.last_good = totals
            return self._ok(totals)

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict[str, Any]) -> Any:
        self.requests += 1
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
                   "X-GitHub-Api-Version": "2022-11-28"}
        try:
            resp = await client.get(f"{API}{path}", params=params, headers=headers)
        except httpx.HTTPError:
            raise GithubError("could not reach GitHub")
        if resp.status_code in (401, 403):
            raise GithubError("the token was refused")
        if resp.status_code != 200:
            raise GithubError(f"GitHub replied HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise GithubError("the reply was not JSON")

    async def _pages(self, client: httpx.AsyncClient, path: str, params: dict[str, Any], max_pages: int,
                     stop: Optional[Callable[[list[dict[str, Any]]], bool]] = None) -> list[dict[str, Any]]:
        """Every page, up to max_pages. stop(page) ends paging after that page."""
        out: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            body = await self._get(client, path, {**params, "per_page": PAGE, "page": page})
            if not isinstance(body, list):
                raise GithubError("the reply was not in the expected shape")
            items = [item for item in body if isinstance(item, dict)]
            out.extend(items)
            if len(body) < PAGE or (stop is not None and stop(items)):
                break
        return out

    async def _read_all(self, client: httpx.AsyncClient, now: float) -> dict[str, Any]:
        zone = ZoneInfo(morning.parse_zone(self.zone) or morning.DEFAULT_ZONE)
        local_today = datetime.fromtimestamp(now, zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        week_start = now - WEEK_S
        repos = await self._repos(client)
        sem = asyncio.Semaphore(CONCURRENCY)

        async def one(repo: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                return await self._repo_row(client, repo, local_today, week_start)

        rows = await asyncio.gather(*(one(repo) for repo in repos[:MAX_REPOS]))
        return {
            "merged_today": sum(r["merged_today"] for r in rows),
            "merged_7d": sum(r["merged_7d"] for r in rows),
            "open_prs": sum(r["open_prs"] for r in rows),
            "open_issues": sum(r["open_issues"] or 0 for r in rows),
            "repos": rows, "repo_count": len(repos), "truncated": len(repos) > MAX_REPOS, "at": now,
        }

    async def _repos(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        repos = await self._pages(client, "/user/repos", {"affiliation": "owner", "sort": "updated"}, MAX_REPO_PAGES)
        return [r for r in repos if isinstance(r.get("full_name"), str) and not r.get("archived")]

    async def _repo_row(self, client: httpx.AsyncClient, repo: dict[str, Any], local_today: float,
                        week_start: float) -> dict[str, Any]:
        full = repo["full_name"]
        closed = await self._pages(client, f"/repos/{full}/pulls",
                                   {"state": "closed", "sort": "updated", "direction": "desc"}, MAX_PULL_PAGES,
                                   stop=lambda items: bool(items) and _older(items[-1], week_start))
        open_prs = await self._pages(client, f"/repos/{full}/pulls", {"state": "open"}, MAX_PULL_PAGES)
        merged_today = merged_7d = 0
        for pr in closed:
            done = _when(pr.get("merged_at"))
            if done is None:
                continue
            if done >= week_start:
                merged_7d += 1
            if done >= local_today:
                merged_today += 1
        total_open = repo.get("open_issues_count")
        open_issues = max(0, total_open - len(open_prs)) if isinstance(total_open, int) else None
        return {"repo": full, "merged_today": merged_today, "merged_7d": merged_7d,
                "open_prs": len(open_prs), "open_issues": open_issues}


def _older(pr: dict[str, Any], cutoff: float) -> bool:
    """True when the pull request was last updated before the cut-off. An unreadable date never ends paging early."""
    when = _when(pr.get("updated_at"))
    return when is not None and when < cutoff


def _when(text: Any) -> Optional[float]:
    """A GitHub timestamp (ISO 8601, UTC, ending in Z). None when missing or unreadable."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None
