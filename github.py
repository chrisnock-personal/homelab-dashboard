"""GitHub card: merges, pull requests and issues across all the owner's repositories (issue #269).

The browser never talks to GitHub. The token is a read-only token (GITHUB_TOKEN), a write-only secret set under
Settings, Services. It is sent as a Bearer token, stays on the server, and is never logged or put in an error.

Reads, per refresh:
  GET /user/repos (the repos the token can see, owned by the account, up to MAX_REPOS)
  GET /repos/{full}/pulls?state=all&sort=updated (per repo, newest first, stops at the seven-day mark)
Merged today and merged in 7 days count merged pull requests by merged_at. Open pull requests come from the
same list; open issues are the repo's open_issues_count minus its open pull requests (GitHub counts both).
If GitHub cannot be read, the last good totals are shown and marked old.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

API = "https://api.github.com"
TIMEOUT = 4.0  # seconds
MAX_REPOS = 30  # more than this and the card reads only the first MAX_REPOS repos, and says so
PAGE_SIZE = 50


class GithubError(Exception):
    """A read failed. The message is safe to show: it never contains the token."""


def _empty() -> dict[str, Any]:
    return {"merged_today": None, "merged_7d": None, "open_prs": None, "open_issues": None,
            "repos": [], "repo_count": None, "truncated": False, "at": None}


class GithubReader:
    def __init__(self, token: str, transport: Optional[httpx.AsyncBaseTransport] = None,
                 clock: Callable[[], float] = time.time):
        self.token = token.strip()
        self.transport = transport
        self.clock = clock
        self.last_good: Optional[dict[str, Any]] = None

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def _failed(self, exc: GithubError) -> dict[str, Any]:
        log.warning("GitHub could not be read: %s", exc)
        if self.last_good is None:
            return {"ok": False, "stale": False, "state": "error", "error": str(exc), **_empty()}
        return {"ok": False, "stale": True, "state": "stale", "error": str(exc), **self.last_good}

    async def read(self) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False, "stale": False, "state": "unset", "error": "GitHub is not set up", **_empty()}
        now = self.clock()
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                repos = await self._repos(client)
                totals = await self._totals(client, repos, now)
        except GithubError as exc:
            return self._failed(exc)
        self.last_good = totals
        return {"ok": True, "stale": False, "state": "ok", "error": None, **totals}

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28"}

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict[str, Any]) -> Any:
        try:
            resp = await client.get(f"{API}{path}", params=params, headers=self._headers())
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

    async def _repos(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        body = await self._get(client, "/user/repos", {"per_page": PAGE_SIZE, "affiliation": "owner",
                                                        "sort": "updated"})
        if not isinstance(body, list):
            raise GithubError("the reply was not in the expected shape")
        repos = []
        for item in body:
            if isinstance(item, dict) and isinstance(item.get("full_name"), str) and not item.get("archived"):
                repos.append(item)
        return repos

    async def _totals(self, client: httpx.AsyncClient, repos: list[dict[str, Any]], now: float) -> dict[str, Any]:
        today_start = datetime.fromtimestamp(now, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = now - 7 * 24 * 3600
        rows = []
        truncated = len(repos) > MAX_REPOS
        for repo in repos[:MAX_REPOS]:
            full = repo["full_name"]
            pulls = await self._pulls(client, full)
            merged_today = merged_7d = open_prs = 0
            for pr in pulls:
                if pr.get("state") == "open":
                    open_prs += 1
                merged = _when(pr.get("merged_at"))
                if merged is None:
                    continue
                if merged >= week_start:
                    merged_7d += 1
                if merged >= today_start.timestamp():
                    merged_today += 1
            open_total = repo.get("open_issues_count")
            open_issues = max(0, open_total - open_prs) if isinstance(open_total, int) else None
            rows.append({"repo": full, "merged_today": merged_today, "merged_7d": merged_7d,
                         "open_prs": open_prs, "open_issues": open_issues})
        return {
            "merged_today": sum(r["merged_today"] for r in rows),
            "merged_7d": sum(r["merged_7d"] for r in rows),
            "open_prs": sum(r["open_prs"] for r in rows),
            "open_issues": sum(r["open_issues"] or 0 for r in rows),
            "repos": rows, "repo_count": len(repos), "truncated": truncated, "at": now,
        }

    async def _pulls(self, client: httpx.AsyncClient, full: str) -> list[dict[str, Any]]:
        body = await self._get(client, f"/repos/{full}/pulls",
                               {"state": "all", "sort": "updated", "direction": "desc", "per_page": PAGE_SIZE})
        if not isinstance(body, list):
            raise GithubError("the reply was not in the expected shape")
        return [pr for pr in body if isinstance(pr, dict)]


def _when(text: Any) -> Optional[float]:
    """GitHub's merged_at (ISO 8601, UTC, ending in Z). None when not merged or unreadable."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
