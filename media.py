"""Media cards: read-only figures from Jellyfin, qBittorrent, Calibre and Music Assistant.

The browser never talks to these services. Addresses and credentials come from Settings or .env.
Credentials are sent in headers or a login form, never in a URL, never logged, never shown.
Nothing is changed on any of them: the only POSTs are qBittorrent's login and Music Assistant's
read commands. If a service cannot be read, the last good figures are shown and marked old.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds per request
BAD_SHAPE = "the reply was not in the expected shape"
# After a refused qBittorrent login, wait before trying again: it bans an address after a few failures.
LOGIN_PAUSE = 600.0


class MediaError(Exception):
    """A read failed. The message is safe to show: it never contains a credential."""


class Reader:
    """One service. Subclasses give `name`, `empty` and `_figures`."""

    name = ""
    empty: tuple[str, ...] = ()

    def __init__(self, url: str, secret: str = "", username: str = "",
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = url.strip().rstrip("/")
        self.secret = secret
        self.username = username.strip()
        self.transport = transport
        self.last_good: Optional[dict[str, Any]] = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.secret)

    async def read(self) -> dict[str, Any]:
        blank = {**dict.fromkeys(self.empty), "at": None}
        if not self.configured:
            return {"ok": False, "stale": False, "error": f"{self.name} is not set up", **blank}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                figures = await self._figures(client)
        except MediaError as exc:
            log.warning("%s could not be read: %s", self.name, exc)
            return {"ok": False, "stale": self.last_good is not None, "error": str(exc), **(self.last_good or blank)}
        self.last_good = {**figures, "at": time.time()}
        return {"ok": True, "stale": False, "error": None, **self.last_good}

    async def _figures(self, client: httpx.AsyncClient) -> dict[str, Any]:
        raise NotImplementedError

    async def _send(self, client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await client.request(method, f"{self.url}{path}", **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL):
            raise MediaError("could not reach the server")

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        if resp.status_code != 200:
            raise MediaError(f"the request failed (HTTP {resp.status_code})")
        try:
            return resp.json()
        except ValueError:
            raise MediaError("the reply was not JSON")


def _dicts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise MediaError(BAD_SHAPE)
    return value


def _count(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise MediaError(BAD_SHAPE)
    return value


def _text(value: Any) -> str:
    return value[:200] if isinstance(value, str) else ""


class JellyfinReader(Reader):
    name = "Jellyfin"
    empty = ("streams", "watching", "paused", "libraries")
    COUNTS = (("MovieCount", "Films"), ("SeriesCount", "Shows"), ("EpisodeCount", "Episodes"),
              ("AlbumCount", "Albums"), ("SongCount", "Songs"), ("BookCount", "Books"))

    async def _get(self, client: httpx.AsyncClient, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f'MediaBrowser Token="{self.secret}"', "Accept": "application/json"}
        resp = await self._send(client, "GET", path, headers=headers, **kwargs)
        if resp.status_code in (401, 403):
            raise MediaError("the API key was refused")
        return self._json(resp)

    async def _figures(self, client):
        sessions = _dicts(await self._get(client, "/Sessions", params={"activeWithinSeconds": "300"}))
        playing = [s for s in sessions if isinstance(s.get("NowPlayingItem"), dict)]
        counts = await self._get(client, "/Items/Counts")
        if not isinstance(counts, dict):
            raise MediaError(BAD_SHAPE)
        paused = sum(1 for s in playing if isinstance(s.get("PlayState"), dict) and s["PlayState"].get("IsPaused"))
        libraries = [{"name": label, "items": _count(counts[key])} for key, label in self.COUNTS if counts.get(key)]
        return {"streams": len(playing), "watching": sorted({_text(s.get("UserName")) for s in playing} - {""}),
                "paused": paused, "libraries": libraries}


class QbittorrentReader(Reader):
    name = "qBittorrent"
    empty = ("down_mbps", "up_mbps", "connection", "downloading", "waiting", "eta_s")

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.cookies: dict[str, str] = {}
        self.refused_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.url and self.username and self.secret)

    async def _login(self, client: httpx.AsyncClient) -> None:
        if time.monotonic() < self.refused_until:
            raise MediaError("the login was refused; trying again later")
        resp = await self._send(client, "POST", "/api/v2/auth/login", headers={"Referer": self.url},
                                data={"username": self.username, "password": self.secret})
        # 204 on 5.2 and later; 200 before that, where the text "Fails." means a wrong password.
        if resp.status_code not in (200, 204) or resp.text.strip() == "Fails.":
            self.refused_until = time.monotonic() + LOGIN_PAUSE
            raise MediaError("the login was refused")
        self.cookies = dict(resp.cookies)

    async def _get(self, client: httpx.AsyncClient, path: str) -> Any:
        for attempt in (1, 2):
            if not self.cookies:
                await self._login(client)
            cookie = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            resp = await self._send(client, "GET", path, headers={"Referer": self.url, "Cookie": cookie})
            if resp.status_code not in (401, 403):
                return self._json(resp)
            self.cookies = {}  # the session ended: log in once more
        self.refused_until = time.monotonic() + LOGIN_PAUSE
        raise MediaError("the login was refused")

    async def _figures(self, client):
        info = await self._get(client, "/api/v2/transfer/info")
        if not isinstance(info, dict):
            raise MediaError(BAD_SHAPE)
        torrents = _dicts(await self._get(client, "/api/v2/torrents/info"))
        states = [_text(t.get("state")) for t in torrents]
        active = [t for t, state in zip(torrents, states) if state in ("downloading", "forcedDL", "metaDL")]
        waiting = sum(1 for state in states if state in ("queuedDL", "stalledDL"))
        # 8640000 is qBittorrent's "unknown".
        etas = [t["eta"] for t in active if isinstance(t.get("eta"), int) and 0 <= t["eta"] < 8_640_000]
        return {"down_mbps": round(_count(info.get("dl_info_speed")) / 1_000_000, 1),
                "up_mbps": round(_count(info.get("up_info_speed")) / 1_000_000, 1),
                "connection": _text(info.get("connection_status")), "downloading": len(active),
                "waiting": waiting, "eta_s": max(etas) if etas else None}


class CalibreReader(Reader):
    name = "Calibre"
    empty = ("books", "recent")

    @property
    def configured(self) -> bool:
        return bool(self.url)  # accounts are off by default on the Content server

    async def _get(self, client: httpx.AsyncClient, path: str, **kwargs: Any) -> Any:
        auth: Optional[httpx.Auth] = None
        if self.username and self.secret:
            auth = httpx.DigestAuth(self.username, self.secret)
        resp = await self._send(client, "GET", path, auth=auth, **kwargs)
        if auth and resp.status_code == 401 and resp.headers.get("WWW-Authenticate", "").lower().startswith("basic"):
            resp = await self._send(client, "GET", path, auth=httpx.BasicAuth(self.username, self.secret), **kwargs)
        if resp.status_code in (401, 403):
            raise MediaError("the user name or password was refused")
        return self._json(resp)

    async def _figures(self, client):
        info = await self._get(client, "/ajax/library-info")
        library = info.get("default_library") if isinstance(info, dict) else None
        if not isinstance(library, str) or not library.replace("_", "").replace("-", "").isalnum():
            raise MediaError(BAD_SHAPE)
        found = await self._get(client, f"/ajax/search/{library}",
                                params={"sort": "timestamp", "sort_order": "desc", "num": "5"})
        if not isinstance(found, dict) or not isinstance(found.get("book_ids"), list):
            raise MediaError(BAD_SHAPE)
        ids = [_count(i) for i in found["book_ids"][:5]]
        recent = []
        if ids:
            books = await self._get(client, f"/ajax/books/{library}", params={"ids": ",".join(map(str, ids))})
            if not isinstance(books, dict):
                raise MediaError(BAD_SHAPE)
            for book_id in ids:
                book = books.get(str(book_id))
                if isinstance(book, dict):
                    authors = book.get("authors") if isinstance(book.get("authors"), list) else []
                    recent.append({"title": _text(book.get("title")),
                                   "authors": ", ".join(_text(a) for a in authors[:3])})
        return {"books": _count(found.get("total_num")), "recent": recent}


class MusicAssistantReader(Reader):
    name = "Music Assistant"
    empty = ("players", "playing")

    async def _command(self, client: httpx.AsyncClient, command: str) -> list[dict[str, Any]]:
        resp = await self._send(client, "POST", "/api", json={"command": command, "args": {}},
                                headers={"Authorization": f"Bearer {self.secret}"})
        if resp.status_code in (401, 403):
            raise MediaError("the token was refused; it may have expired (long-lived tokens last a year)")
        body = self._json(resp)
        return _dicts(body.get("result") if isinstance(body, dict) else body)

    async def _figures(self, client):
        players = [p for p in await self._command(client, "players/all") if p.get("available", True)]
        queues = {q.get("queue_id"): q for q in await self._command(client, "player_queues/all")
                  if isinstance(q.get("queue_id"), str)}
        playing = []
        for player in players:
            if (player.get("playback_state") or player.get("state")) != "playing":
                continue
            media = player.get("current_media") if isinstance(player.get("current_media"), dict) else {}
            queue = queues.get(player.get("active_source")) or queues.get(player.get("player_id")) or {}
            size = queue.get("items")
            playing.append({
                "player": _text(player.get("display_name") or player.get("name")),
                "title": _text(media.get("title")), "artist": _text(media.get("artist")),
                "queued": size if isinstance(size, int) and not isinstance(size, bool) else None,
            })
        return {"players": len(players), "playing": playing}


# id -> (reader, address setting, secret, user name setting or None)
SERVICES: dict[str, tuple[type[Reader], str, str, Optional[str]]] = {
    "jellyfin": (JellyfinReader, "JELLYFIN_URL", "JELLYFIN_API_KEY", None),
    "qbittorrent": (QbittorrentReader, "QBITTORRENT_URL", "QBITTORRENT_PASSWORD", "QBITTORRENT_USERNAME"),
    "calibre": (CalibreReader, "CALIBRE_URL", "CALIBRE_PASSWORD", "CALIBRE_USERNAME"),
    "music": (MusicAssistantReader, "MUSICASSISTANT_URL", "MUSICASSISTANT_TOKEN", None),
}
