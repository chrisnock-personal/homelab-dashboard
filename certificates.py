"""When the certificates of Proxmox and the https bookmarks run out, and who signed them.

Reading a certificate is not trusting it. Nothing but the TLS handshake is sent, to saved addresses only.
"""
from __future__ import annotations

import asyncio
import calendar
import hashlib
import ipaddress
import json
import logging
import re
import ssl
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from bookmarks import CHECK_TIMEOUT, CHECK_TLS, CHECKS_AT_ONCE, BookmarksError, _write_atomic

log = logging.getLogger("homelab.certificates")

DAY = 86400.0
CHECK_EVERY = DAY
RETRY_AFTER = 3600.0  # seconds, after a certificate could not be read
SHOW_CHANGE_FOR = 14 * DAY
OUT_OF_DATE = (9, 10)  # OpenSSL: not valid yet, expired. Said only once the signer has been found
SAN = bytes.fromhex("551d11")
COMMON_NAME, ORGANISATION = bytes.fromhex("550403"), bytes.fromhex("55040a")
NAME_LABELS = {bytes.fromhex("550406"): "C", ORGANISATION: "O", bytes.fromhex("55040b"): "OU", COMMON_NAME: "CN"}
KEY_TYPES = {"1.2.840.113549.1.1.1": "RSA", "1.2.840.10045.2.1": "ECDSA", "1.3.101.112": "Ed25519", "1.3.101.113": "Ed448"}
CURVES = {"1.2.840.10045.3.1.7": "P-256", "1.3.132.0.34": "P-384", "1.3.132.0.35": "P-521"}


class CertificateError(Exception):
    """The certificate could not be read. The message is shown on the page."""


# ---------- reading one certificate (DER) ----------


def _parts(data: bytes) -> list[tuple[int, bytes]]:
    """The (tag, content) pairs in a piece of DER. Raises ValueError if it does not add up."""
    found, at = [], 0
    while at < len(data):
        if at + 2 > len(data):
            raise ValueError("cut short")
        tag, size = data[at], data[at + 1]
        at += 2
        if size >= 0x80:
            count = size & 0x7F
            if not 1 <= count <= 4 or at + count > len(data):
                raise ValueError("bad length")
            size = int.from_bytes(data[at : at + count], "big")
            at += count
        if at + size > len(data):
            raise ValueError("cut short")
        found.append((tag, data[at : at + size]))
        at += size
    return found


def _oid(data: bytes) -> str:
    """An object identifier as dots, such as 1.2.840.113549.1.1.1."""
    arcs, value = [], 0
    for byte in data:
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            arcs.append(value)
            value = 0
    first = min(arcs[0] // 40, 2)
    return ".".join(str(x) for x in [first, arcs[0] - 40 * first, *arcs[1:]])


def _name_text(name: bytes) -> str:
    """Readable parts of a name, such as CN=example.com, O=Example. Only the common ones."""
    out = []
    for _, group in _parts(name):
        for _, pair in _parts(group):
            (_, oid), (tag, value) = _parts(pair)[:2]
            label = NAME_LABELS.get(oid)
            if label:
                text = value.decode("utf-16-be" if tag == 0x1E else "utf-8", "replace")
                out.append(f"{label}={''.join(c for c in text if c.isprintable()).strip()[:80]}")
    return ", ".join(out)


def _key(spki: bytes) -> str:
    """The key type and size, where it can be read. Never the key itself."""
    try:
        (_, algorithm), (_, bits) = _parts(spki)[:2]
        kind = KEY_TYPES.get(_oid(_parts(algorithm)[0][1]))
        if kind == "RSA":
            modulus = _parts(_parts(bits[1:])[0][1])[0][1]
            return f"RSA {int.from_bytes(modulus, 'big').bit_length()} bits"
        if kind == "ECDSA":
            return f"ECDSA {CURVES.get(_oid(_parts(algorithm)[1][1]), 'other curve')}"
        return kind or "Other"
    except (IndexError, ValueError, TypeError):
        return "Not readable"


def _time(tag: int, value: bytes) -> int:
    text = value.decode("ascii")
    if tag == 0x17 and re.fullmatch(r"\d{12}Z", text):
        text = ("19" if text[:2] >= "50" else "20") + text
    elif tag != 0x18 or not re.fullmatch(r"\d{14}Z", text):
        raise ValueError("bad date")
    return calendar.timegm(time.strptime(text, "%Y%m%d%H%M%SZ"))


def _signer(name: bytes) -> Optional[str]:
    """A short readable name: the common name, else the organisation."""
    found: dict[bytes, str] = {}
    for _, group in _parts(name):
        for _, pair in _parts(group):
            (_, oid), (tag, value) = _parts(pair)[:2]
            text = value.decode("utf-16-be" if tag == 0x1E else "utf-8", "replace")
            found.setdefault(oid, "".join(c for c in text if c.isprintable()).strip()[:80])
    return found.get(COMMON_NAME) or found.get(ORGANISATION) or None


def parse(der: bytes) -> dict[str, Any]:
    """Dates, signer and names of a certificate. Raises ValueError if it cannot be understood."""
    try:
        body = _parts(_parts(_parts(der)[0][1])[0][1])
        if body[0][0] == 0xA0:  # version
            body = body[1:]
        issuer, dates, subject = body[2][1], _parts(body[3][1]), body[4][1]
        dns: list[str] = []
        ips: list[bytes] = []
        for tag, content in body[6:]:
            if tag != 0xA3:  # extensions
                continue
            for _, extension in _parts(_parts(content)[0][1]):
                fields = _parts(extension)
                if fields[0][1] == SAN:
                    for kind, value in _parts(_parts(fields[-1][1])[0][1]):
                        if kind == 0x82:
                            dns.append(value.decode("ascii", "replace").lower())
                        elif kind == 0x87:
                            ips.append(value)
        return {"not_before": _time(*dates[0]), "not_after": _time(*dates[1]), "signer": _signer(issuer),
                "own_signer": issuer == subject, "dns": dns, "ips": ips,
                "subject": _name_text(subject), "issuer": _name_text(issuer), "key": _key(body[5][1]),
                "names": [*dns, *(str(ipaddress.ip_address(ip)) for ip in ips)]}
    except (IndexError, UnicodeDecodeError) as exc:
        raise ValueError("not a certificate") from exc


def covers(cert: dict[str, Any], host: str) -> bool:
    """Whether a browser would find this name or address in the certificate. The common name does not count."""
    try:
        return ipaddress.ip_address(host).packed in cert["ips"]
    except ValueError:
        pass
    try:
        name = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return False
    # A star stands for exactly one label, and never for a whole ending such as *.com.
    _, _, rest = name.partition(".")
    return name in cert["dns"] or ("." in rest and f"*.{rest}" in cert["dns"])


# ---------- fetching ----------


def _known_authorities() -> ssl.SSLContext:
    """Accepts only certificates signed by an authority this server knows. Names are compared in covers()."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)  # stricter than browsers are
    context.minimum_version = CHECK_TLS.minimum_version
    context.set_ciphers("DEFAULT:@SECLEVEL=0")
    return context


async def _handshake(host: str, port: int, context: ssl.SSLContext) -> tuple[bytes, list[bytes]]:
    """The server's certificate, and the chain it sent with it (leaf first, as DER). The chain is empty where Python cannot say."""
    _, writer = await asyncio.open_connection(host, port, ssl=context, server_hostname=host)
    try:
        tls = writer.get_extra_info("ssl_object")
        chain = tls.get_unverified_chain() if hasattr(tls, "get_unverified_chain") else []
        return tls.getpeercert(binary_form=True), list(chain)
    finally:
        writer.transport.abort()


async def fetch(host: str, port: int, authorities: ssl.SSLContext) -> dict[str, Any]:
    """Read one certificate, then ask in a second handshake whether a known authority signed it."""
    try:
        der, chain = await _handshake(host, port, CHECK_TLS)
        try:
            (der, chain), known = await _handshake(host, port, authorities), True
        except ssl.SSLCertVerificationError as exc:
            seen = parse(der)
            late = not seen["not_before"] <= time.time() <= seen["not_after"]
            known = exc.verify_code in OUT_OF_DATE and late and not seen["own_signer"]
        cert = parse(der)
    except (ssl.SSLError, ValueError):
        raise CertificateError("It answers, but no certificate could be read") from None
    fingerprint = hashlib.sha256(der).hexdigest()
    return {
        "kind": "known" if known else "self" if cert["own_signer"] else "private",
        "signer": cert["signer"], "not_before": cert["not_before"], "not_after": cert["not_after"],
        "name_ok": covers(cert, host), "fingerprint": fingerprint,
        # Kept in memory only, for the downloads on the page. Never written to the memory file.
        "der": der, "chain": [der, *(c for c in chain if c != der)],
        "details": {
            "subject": cert["subject"], "issuer": cert["issuer"], "names": cert["names"], "key": cert["key"],
            "not_before": cert["not_before"],
            "fingerprint": ":".join(fingerprint[i:i + 2].upper() for i in range(0, len(fingerprint), 2)),
            "chain_count": 1 + len([c for c in chain if c != der]),
        },
    }


def address(url: str) -> Optional[tuple[str, int]]:
    """Host and port of an https address. None for anything else."""
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() == "https" and parts.hostname:
            return parts.hostname, parts.port or 443
    except ValueError:
        pass
    return None


# ---------- the daily check ----------


class CertificateChecker:
    """Reads every certificate about once a day in the background. Pages only read the last result."""

    def __init__(
        self,
        targets: Callable[[], Iterable[tuple[str, str]]],
        memory: Path,
        fetch: Optional[Callable[[str, int], Any]] = None,
        timeout: float = CHECK_TIMEOUT,
        clock: Callable[[], float] = time.time,
    ):
        """targets gives (name, url) pairs. memory is the file that remembers which certificate was seen last."""
        self._targets, self._memory, self._fetch, self._timeout, self._clock = targets, memory, fetch, timeout, clock
        self._names: dict[tuple[str, int], list[str]] = {}
        self._results: dict[tuple[str, int], dict[str, Any]] = {}
        self._due: dict[tuple[str, int], float] = {}
        self._read_at: dict[tuple[str, int], float] = {}
        self._seen: Optional[dict[str, dict[str, Any]]] = None
        self._changed: Optional[asyncio.Event] = None

    def bookmarks_changed(self) -> None:
        """Check new addresses now instead of tomorrow. Call from the event loop."""
        if self._changed:
            self._changed.set()

    def _load_seen(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self._memory.read_text(encoding="utf-8"))
            return {k: {"fingerprint": str(v["fingerprint"]), "changed_at": None if v["changed_at"] is None else float(v["changed_at"]),
                        "signer": None if v.get("signer") is None else str(v["signer"]), "unexpected": bool(v.get("unexpected", False))}
                    for k, v in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            log.warning("%s cannot be read; starting again, so a change since the last check is not noticed", self._memory.name)
            return {}

    async def check(self) -> None:
        """Read the certificates that are due."""
        names: dict[tuple[str, int], list[str]] = {}
        for name, url in await asyncio.to_thread(lambda: list(self._targets())):
            where = address(url)
            if where and name not in names.setdefault(where, []):
                names[where].append(name)
        if self._seen is None:
            self._seen = await asyncio.to_thread(self._load_seen)
        before = json.dumps(self._seen, sort_keys=True)
        self._names = names
        for gone in self._due.keys() - names.keys():
            del self._due[gone]
            self._results.pop(gone, None)
            self._read_at.pop(gone, None)
        labels = {self._label(where) for where in names}
        self._seen = {k: v for k, v in self._seen.items() if k in labels}
        if self._fetch is None:
            authorities = await asyncio.to_thread(_known_authorities)
            read = lambda host, port: fetch(host, port, authorities)
        else:
            read = self._fetch
        slots = asyncio.Semaphore(CHECKS_AT_ONCE)

        async def one(where: tuple[str, int]) -> None:
            async with slots:
                try:
                    result = await asyncio.wait_for(read(*where), self._timeout)
                except CertificateError as exc:
                    result = {"problem": str(exc)}
                except Exception:  # refused, timed out, unknown name
                    result = {"problem": "No answer on the last check"}
            now = self._clock()
            self._due[where] = now + (RETRY_AFTER if "problem" in result else CHECK_EVERY)
            if "problem" not in result:
                self._remember(where, result, now)
            self._results[where], self._read_at[where] = result, now

        now = self._clock()
        await asyncio.gather(*(one(where) for where in names if self._due.get(where, 0) <= now))
        after = json.dumps(self._seen, sort_keys=True)
        if after != before:
            try:
                await asyncio.to_thread(_write_atomic, self._memory, after.encode())
            except OSError:
                log.warning("%s cannot be saved, so a change during a restart will not be noticed", self._memory.name)

    @staticmethod
    def _label(where: tuple[str, int]) -> str:
        host, port = where
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

    def _remember(self, where: tuple[str, int], result: dict[str, Any], now: float) -> None:
        """Note a new certificate. A known authority vouches for its own renewals, so those are not pointed out."""
        label = self._label(where)
        old = self._seen.get(label)
        changed_at = old["changed_at"] if old else None
        unexpected = bool(old and old.get("unexpected"))
        if result["kind"] == "known":
            changed_at, unexpected = None, False
        elif old and old["fingerprint"] != result["fingerprint"]:
            changed_at = now
            # A change to a different authority is "unexpected"; a renewal by the same one is not.
            unexpected = bool(old.get("signer")) and old.get("signer") != result.get("signer")
        self._seen[label] = {"fingerprint": result["fingerprint"], "changed_at": changed_at,
                             "signer": result.get("signer"), "unexpected": unexpected}
        result["changed_at"] = changed_at
        result["changed_unexpected"] = unexpected

    def download(self, address: str, chain: bool) -> Optional[tuple[str, bytes]]:
        """The public certificate of a page on the list, as PEM (with the chain the server sent, if chain is True).
        The address only picks one of the pages already checked; nothing is connected to."""
        for where in self._names:
            if self._label(where) != address:
                continue
            result = self._results.get(where)
            if not result or "problem" in result or not result.get("der"):
                return None
            certs = result["chain"] if chain else [result["der"]]
            body = "".join(ssl.DER_cert_to_PEM_cert(c) for c in certs).encode("ascii")
            slug = re.sub(r"[^A-Za-z0-9]+", "-", address).strip("-")
            return f"certificate-{slug}{'-with-chain' if chain else ''}.pem", body
        return None

    def checked_age(self) -> Optional[float]:
        """Seconds since the check that is longest ago, or None before the first one."""
        return max(0.0, self._clock() - min(self._read_at.values())) if self._read_at else None

    def rows(self, warn_days: float, bad_days: float) -> list[dict[str, Any]]:
        """What the page shows, soonest end first. Days are counted now, not when the certificate was read."""
        now, rows = self._clock(), []
        for where, names in self._names.items():
            row: dict[str, Any] = {"names": names, "address": self._label(where), "state": "pending", "problem": None, "kind": None,
                                   "signer": None, "not_after": None, "days_left": None, "early": False, "name_ok": None, "changed_at": None, "changed_unexpected": False,
                                   "details": None, "downloads": False}
            result = self._results.get(where)
            if result and "problem" in result:
                row.update(state="unknown", problem=result["problem"])
            elif result:
                left, early = result["not_after"] - now, result["not_before"] > now
                changed = result["changed_at"]
                row.update({k: result[k] for k in ("kind", "signer", "not_after", "name_ok")}, days_left=int(left // DAY), early=early,
                           changed_at=changed if changed is not None and now - changed < SHOW_CHANGE_FOR else None,
                           changed_unexpected=bool(result.get("changed_unexpected")),
                           state="bad" if early or left < bad_days * DAY else "warn" if left < warn_days * DAY else "ok",
                           details=result.get("details"), downloads=bool(result.get("der")))
            rows.append(row)
        return sorted(rows, key=lambda r: (r["not_after"] is None, r["not_after"] or 0, r["names"]))

    async def run(self) -> None:
        self._changed = asyncio.Event()
        while True:
            self._changed.clear()
            try:
                await self.check()
            except BookmarksError:
                pass  # the page reports a damaged file; keep the last results
            except Exception:
                log.exception("The certificate check failed; trying again later")
            # Never sleep long: the clock may be set, or the computer may have been asleep.
            wait = min([RETRY_AFTER, *(due - self._clock() for due in self._due.values())])
            try:
                await asyncio.wait_for(self._changed.wait(), max(60.0, wait))
            except asyncio.TimeoutError:
                pass
