"""Pi-hole card: read-only figures from one or more Pi-hole v6 servers.

The browser never talks to a Pi-hole. Each server is listed in PIHOLE_HOSTS
(name|https://address, comma separated) and its API token comes from
PIHOLE_TOKEN_<NAME> in .env. The token stays on the server: it is never sent
to the page, never logged, and never put in an error message.

Only reads are made (sign in, stats summary, blocking status). One session is
kept per server and reused; a new sign-in happens only when the server answers
401 (session ended or token refused). If a server cannot be read, its last good
figures are shown and marked old.

PIHOLE_CA_FILE (optional) is a PEM file with the CA that signed a Pi-hole's
https certificate. There is no switch that turns certificate checking off.
"""

from __future__ import annotations

import logging
import re
import ssl
import time
from dataclasses import dataclass
from typing import Any, Optional, Union

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds per request
HOST_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


@dataclass(frozen=True)
class PiholeHost:
    name: str
    address: str  # https://host or http://host, no trailing slash
    token: str


def host_entries(raw: str) -> list[tuple[str, str]]:
    """(name, address) for each valid PIHOLE_HOSTS entry, in order. Bad entries are skipped and logged.
    No token is read here: a token is kept apart from the list, per name."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) != 2 or not all(parts):
            log.warning("PIHOLE_HOSTS entry skipped: expected name|address")
            continue
        name, address = parts
        if not HOST_NAME_RE.match(name) or name in seen:
            log.warning("PIHOLE_HOSTS entry skipped: bad or repeated name")
            continue
        if not address.startswith(("https://", "http://")):
            log.warning("PIHOLE_HOSTS entry %s skipped: address must start with https:// or http://", name)
            continue
        seen.add(name)
        out.append((name, address.rstrip("/")))
    return out


def parse_pihole_hosts(raw: str, env: dict[str, str]) -> tuple[PiholeHost, ...]:
    """PIHOLE_HOSTS: name|https://address, comma separated. Bad entries are skipped and logged.
    The token for each host comes from PIHOLE_TOKEN_<NAME>, never from this list."""
    out: list[PiholeHost] = []
    for name, address in host_entries(raw):
        token = env.get("PIHOLE_TOKEN_" + name.upper().replace("-", "_"), "").strip()
        if not token:
            log.warning("PIHOLE_HOSTS entry %s skipped: PIHOLE_TOKEN_%s is not set", name, name.upper().replace("-", "_"))
            continue
        out.append(PiholeHost(name=name, address=address, token=token))
    return tuple(out)


class PiholeError(Exception):
    """A read failed. The message is safe to show: it never contains the token."""


class _SessionEnded(PiholeError):
    """The server answered 401 to a read: the session is gone."""


class PiholeReader:
    def __init__(self, hosts: tuple[PiholeHost, ...], transport: Optional[httpx.AsyncBaseTransport] = None,
                 ca_file: str = ""):
        self.hosts = hosts
        self.transport = transport
        self.ca_file = ca_file
        self.last_good: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, str] = {}  # host name -> session id, kept in memory only

    def _verify(self) -> Union[bool, ssl.SSLContext]:
        """Read on every call, so a corrected CA file needs no restart. Checking is always on."""
        if not self.ca_file:
            return True
        try:
            context = ssl.create_default_context(cafile=self.ca_file)
        except (OSError, ValueError):
            raise PiholeError("PIHOLE_CA_FILE could not be read as a certificate")
        # Private CA certificates often lack the key usage field that newer Python refuses in strict mode.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context

    def _failed_row(self, host: PiholeHost, exc: PiholeError) -> dict[str, Any]:
        log.warning("Pi-hole %s could not be read: %s", host.name, exc)
        good = self.last_good.get(host.name)
        base = good or {"blocked_today": None, "total_queries": None, "dns_up": None, "at": None}
        return {"name": host.name, "ok": False, "stale": good is not None, "error": str(exc), **base}

    async def read_all(self) -> list[dict[str, Any]]:
        try:
            verify = self._verify()
        except PiholeError as exc:
            return [self._failed_row(host, exc) for host in self.hosts]
        rows = []
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport, verify=verify) as client:
            for host in self.hosts:
                try:
                    figures = await self._read_host(client, host)
                    self.last_good[host.name] = {**figures, "at": time.time()}
                    rows.append({"name": host.name, "ok": True, "stale": False, "error": None, **figures, "at": self.last_good[host.name]["at"]})
                except PiholeError as exc:
                    rows.append(self._failed_row(host, exc))
        return rows

    async def _sign_in(self, client: httpx.AsyncClient, host: PiholeHost) -> str:
        try:
            auth = await client.post(f"{host.address}/api/auth", json={"password": host.token})
        except httpx.HTTPError:
            raise PiholeError("could not reach the server")
        if auth.status_code in (401, 403):
            self.sessions.pop(host.name, None)
            raise PiholeError("the token was refused")
        if auth.status_code != 200:
            raise PiholeError(f"sign-in failed (HTTP {auth.status_code})")
        body = _json(auth)
        session = body.get("session") if isinstance(body, dict) else None
        sid = session.get("sid") if isinstance(session, dict) else None
        if not sid:
            raise PiholeError("the sign-in reply had no session")
        self.sessions[host.name] = sid
        return sid

    async def _read_host(self, client: httpx.AsyncClient, host: PiholeHost) -> dict[str, Any]:
        sid = self.sessions.get(host.name) or await self._sign_in(client, host)
        try:
            return await self._read_figures(client, host, sid)
        except _SessionEnded:
            # The session expired or was ended on the server: sign in once more and read again.
            sid = await self._sign_in(client, host)
            return await self._read_figures(client, host, sid)

    async def _read_figures(self, client: httpx.AsyncClient, host: PiholeHost, sid: str) -> dict[str, Any]:
        headers = {"X-FTL-SID": sid}
        summary = await self._get(client, host, "/api/stats/summary", headers)
        blocking = await self._get(client, host, "/api/dns/blocking", headers)

        queries = summary.get("queries") if isinstance(summary, dict) else None
        total = queries.get("total") if isinstance(queries, dict) else None
        blocked = queries.get("blocked") if isinstance(queries, dict) else None
        if not _is_count(total) or not _is_count(blocked):
            raise PiholeError("the stats reply was not in the expected shape")
        status = blocking.get("blocking") if isinstance(blocking, dict) else None
        if status not in ("enabled", "disabled"):
            raise PiholeError("the blocking reply was not in the expected shape")
        return {"blocked_today": blocked, "total_queries": total, "dns_up": status == "enabled"}

    async def _get(self, client: httpx.AsyncClient, host: PiholeHost, path: str, headers: dict[str, str]) -> Any:
        try:
            resp = await client.get(f"{host.address}{path}", headers=headers)
        except httpx.HTTPError:
            raise PiholeError("could not reach the server")
        if resp.status_code == 401:
            self.sessions.pop(host.name, None)
            raise _SessionEnded("the session was refused")
        if resp.status_code != 200:
            raise PiholeError(f"{path} failed (HTTP {resp.status_code})")
        return _json(resp)


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        raise PiholeError("the reply was not JSON")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
