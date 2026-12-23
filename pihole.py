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

import asyncio
import logging
import re
import secrets
import socket
import ssl
import struct
import time
from dataclasses import dataclass
from typing import Any, Optional, Union
from urllib.parse import urlsplit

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
        gravity = summary.get("gravity") if isinstance(summary, dict) else None
        domains = gravity.get("domains_being_blocked") if isinstance(gravity, dict) else None
        version = _version_of(await self._optional_get(client, host, "/api/info/version", headers))
        local = _find_hosts_list(await self._optional_get(client, host, "/api/config/dns/hosts", headers))
        return {"blocked_today": blocked, "total_queries": total, "dns_up": status == "enabled",
                "gravity": domains if _is_count(domains) else None, "version": version,
                "local_records": len(local) if local is not None else None}

    async def _optional_get(self, client: httpx.AsyncClient, host: PiholeHost, path: str, headers: dict[str, str]) -> Any:
        """Extra figures for the pair check. A reply that fails or has another shape gives None ('not read'),
        but an ended session still goes back to the sign-in retry."""
        try:
            return await self._get(client, host, path, headers)
        except _SessionEnded:
            raise
        except PiholeError:
            return None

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


# ---- Pair check (read only): does each Pi-hole answer DNS, and do the pair agree? ----

DNS_QUESTION_NAME = "example.com"  # a sample name; the answer is not used, only that a reply came back
DNS_PORT = 53
PAIR_ITEMS = (("blocklist", "Blocklist size"), ("version", "Version"), ("local_records", "Local DNS records"))


def dns_question(name: str, txid: int) -> bytes:
    """A plain DNS A question (RFC 1035) for name."""
    header = struct.pack(">HHHHHH", txid, 0x0100, 1, 0, 0, 0)  # recursion desired, one question
    qname = b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split(".")) + b"\x00"
    return header + qname + struct.pack(">HH", 1, 1)  # type A, class IN


def _dns_answered(address: str, txid: int) -> bool:
    host = urlsplit(address).hostname or ""
    try:
        family, kind, proto, _, target = socket.getaddrinfo(host, DNS_PORT, type=socket.SOCK_DGRAM)[0]
    except (OSError, IndexError):
        return False
    with socket.socket(family, kind, proto) as sock:
        sock.settimeout(TIMEOUT)
        try:
            sock.sendto(dns_question(DNS_QUESTION_NAME, txid), target)
            reply, _ = sock.recvfrom(512)
        except OSError:
            return False
    return len(reply) >= 12 and reply[:2] == struct.pack(">H", txid) and bool(reply[2] & 0x80)


async def dns_answers(address: str) -> bool:
    """True when the Pi-hole at this address sent back any DNS reply to one question within the timeout."""
    return await asyncio.to_thread(_dns_answered, address, secrets.randbelow(65535))


def _find_hosts_list(body: Any, depth: int = 0) -> Optional[list]:
    """The list of local DNS records, wherever the reply nests it (the reply shape is checked on a live Pi-hole)."""
    if depth > 3:
        return None
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        if isinstance(body.get("hosts"), list):
            return body["hosts"]
        for value in body.values():
            found = _find_hosts_list(value, depth + 1)
            if found is not None:
                return found
    return None


def _version_of(body: Any) -> Optional[str]:
    try:
        version = body["version"]["core"]["local"]["version"]
    except (KeyError, TypeError):
        return None
    return version if isinstance(version, str) and version else None


def pair_report(entries: list[tuple[str, str]], answers: dict[str, bool], rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare the configured Pi-holes. A host with no figures this round is 'not checked', never as agreeing.
    Differences are listed only when two or more hosts are configured. Figures a host did not give are 'not read'."""
    hosts = []
    for name, address in entries:
        row = rows.get(name) or {}
        checked = bool(row.get("ok"))
        figures = {"blocklist": row.get("gravity"), "version": row.get("version"), "local_records": row.get("local_records")}
        hosts.append({"name": name, "address": address, "answers": bool(answers.get(name)),
                      "checked": checked, "figures": figures if checked else None})
    differences = []
    if len(hosts) >= 2:
        for key, label in PAIR_ITEMS:
            values = {h["name"]: ("not checked" if not h["checked"] else ("not read" if h["figures"][key] is None else h["figures"][key]))
                      for h in hosts}
            comparable = [v for v in values.values() if v not in ("not checked", "not read")]
            if len(values) != len(comparable) or len(set(comparable)) > 1:
                differences.append({"item": label, "values": values})
        if len({h["answers"] for h in hosts}) > 1:
            differences.append({"item": "DNS question", "values": {h["name"]: ("Answering" if h["answers"] else "Not answering") for h in hosts}})
    return {"hosts": hosts, "differences": differences}
