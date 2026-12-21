"""Turns a failed connection into one sentence about the cause and one about the fix.

The messages go to the page, so they never hold a token, a key path, a command or an
address. `describe` and `ssh_detail` give the fuller reason for the server log.
"""

from __future__ import annotations

import errno
import re
import socket
import ssl
from dataclasses import dataclass
from typing import Iterator, Optional

import httpx

EXPIRED, NOT_YET_VALID, WRONG_NAME, WRONG_ADDRESS = 10, 9, 62, 64  # OpenSSL verify codes


@dataclass(frozen=True)
class Cause:
    code: str
    text: str  # "Cause. Fix", without a full stop at the end: the page adds one


@dataclass(frozen=True)
class Source:
    """A web service the dashboard reads, and the names of its settings in .env."""

    name: str
    address: str
    token: str
    certificate_fix: str


PROXMOX = Source(
    "Proxmox", "PVE_HOST", "PVE_TOKEN_ID and PVE_TOKEN_SECRET",
    "Put its CA certificate in PVE_CA_FILE (see Certificates in the README). "
    "Switch the check off with PVE_VERIFY_SSL=false only if that is not possible",
)
HOME_ASSISTANT = Source(
    "Home Assistant", "HA_URL", "HA_TOKEN",
    "Give Home Assistant a certificate this server trusts (see Certificates in the README)",
)


def _chain(exc: Optional[BaseException]) -> Iterator[BaseException]:
    """The exception and everything that led to it, without looping."""
    todo, seen = [exc], set()
    while todo:
        item = todo.pop(0)
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        todo += [item.__cause__, item.__context__, *getattr(item, "exceptions", ())]


def describe(exc: BaseException) -> str:
    """For the log. Only system error texts are used: a library's own text can quote the token."""
    parts = []
    for item in _chain(exc):
        reason = getattr(item, "verify_message", None) or (item.strerror if isinstance(item, OSError) else None)
        parts.append(f"{type(item).__name__}: {reason}" if reason else type(item).__name__)
    return " < ".join(parts)


def http_cause(exc: BaseException, source: Source) -> Cause:
    """Why a request to `source` got no usable answer."""
    name, address = source.name, source.address
    chain = list(_chain(exc))

    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return Cause("settings", f"{address} is not a valid web address. It must start with http:// or https://. Check the address and port in .env")
    if isinstance(exc, (UnicodeError, httpx.LocalProtocolError)):
        return Cause("settings", f"The saved {name} token has a character that cannot be sent. Copy {source.token} into .env again")
    if isinstance(exc, httpx.ConnectTimeout):
        return Cause("timeout", f"{name} did not answer in time. Check that it is switched on, that {address} is right, and that no firewall blocks the port")
    if isinstance(exc, httpx.TimeoutException):
        return Cause("timeout", f"{name} did not answer in time. It accepted the connection, so it is probably busy. Try again in a minute")

    for item in chain:
        if isinstance(item, ssl.SSLCertVerificationError):
            code = getattr(item, "verify_code", 0)
            if code == EXPIRED:
                return Cause("certificate", f"{name}'s certificate has expired. Renew it on {name}, and check the date on both machines")
            if code == NOT_YET_VALID:
                return Cause("certificate", f"{name}'s certificate is not valid yet. Check the date and time on both machines")
            if code in (WRONG_NAME, WRONG_ADDRESS):
                return Cause("certificate", f"{name}'s certificate is for another name. Put a name or address that is on the certificate in {address}")
            return Cause("certificate", f"{name}'s certificate is not trusted by this server. {source.certificate_fix}")
    for item in chain:
        if isinstance(item, socket.gaierror):
            return Cause("name", f"The name in {address} was not found. Check the spelling and this server's DNS, or use the IP address")
        if isinstance(item, ConnectionRefusedError):
            return Cause("refused", f"{name} refused the connection. Check that it is running and that the port in {address} is right")
        if isinstance(item, OSError) and item.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            return Cause("no_route", f"This server cannot find a way to {name}. Check that it is switched on and on the same network, and that {address} is right")
    if isinstance(exc, (httpx.ProtocolError, httpx.ReadError)) or any(isinstance(item, ssl.SSLError) for item in chain):
        return unexpected_reply(source, f"Check the port in {address}, and whether it should start with http:// or https://")
    return Cause("unreachable", f"{name} cannot be reached. Check that it is running and that {address} is right")


def unexpected_reply(source: Source, fix: str = "") -> Cause:
    return Cause("reply", f"{source.name} gave an unexpected reply. " + (fix or f"Check that {source.address} points to {source.name} itself and not to another service"))


def token_refused(source: Source) -> Cause:
    return Cause("token", f"{source.name} refused the token. It may be wrong, expired or deleted. Check {source.token} in .env, then restart the dashboard")


# ---------- SSH ----------

_SSH_CAUSES = (
    # A changed key prints both lines, so it is looked for first.
    (r"REMOTE HOST IDENTIFICATION HAS CHANGED", "host_key",
     "This host's SSH key has changed since the last visit. Find out why first (a reinstall does this), then accept the new key for the user that runs the dashboard"),
    (r"Host key verification failed|host key is known", "host_key",
     "This server does not know the host's SSH key yet. Connect once by hand as the user that runs the dashboard, and accept the key after checking it"),
    (r"Could not resolve hostname", "name",
     "The host's name was not found. Check the spelling in PODMAN_HOSTS and this server's DNS, or use the IP address"),
    (r"Connection refused", "refused",
     "The host refused the SSH connection. Check that its SSH service is running"),
    (r"timed out", "timeout",
     "The host did not answer in time. Check that it is switched on, that its address in PODMAN_HOSTS is right, and that no firewall blocks SSH"),
    (r"No route to host|Network is unreachable", "no_route",
     "This server cannot find a way to the host. Check that it is switched on and that its address in PODMAN_HOSTS is right"),
    (r"Permission denied|Too many authentication failures", "token",
     "The host refused the SSH sign-in. Check the user name in PODMAN_HOSTS, and add the dashboard's public key to that user on the host"),
    (r"Connection (?:closed|reset)|kex_exchange_identification|banner", "reply",
     "The host closed the SSH connection. Check the SSH service's log on the host"),
)
NO_SSH_CLIENT = Cause("settings", "This server has no SSH client. Install the OpenSSH client on it")
SLOW_HOST = Cause("timeout", "The host did not answer in time. Check that it is switched on and not overloaded")
BAD_PODMAN_OUTPUT = Cause("reply", "The host gave an unexpected reply. Run \"podman ps\" there as the dashboard's user to see what it prints")
UNKNOWN = Cause("unknown", "Something unexpected went wrong. The server log has the details")


def ssh_detail(text: Optional[str]) -> str:
    """For the log: the output on one line, shortened."""
    return " | ".join(line.strip() for line in (text or "").splitlines() if line.strip())[:500]


def ssh_cause(returncode: int, text: Optional[str]) -> Cause:
    """`ssh` ends with 255 for its own faults. Any other code comes from the command on the host."""
    text = text or ""
    if returncode == 255:
        for pattern, code, message in _SSH_CAUSES:
            if re.search(pattern, text, re.IGNORECASE):
                return Cause(code, message)
        return Cause("unreachable", "The SSH connection failed. The server log has the details")
    # A container that fails to start can end with 126 or 127 too, and then Podman's own message says why.
    from_runtime = re.search(r"\bOCI\b|crun|runc", text)
    if returncode == 127 and not from_runtime and "podman" in text:
        return Cause("missing", "Podman was not found on the host. Install it there, or check that it is on the path of the user in PODMAN_HOSTS")
    if not from_runtime and re.search(r"(podman|/run/|containers/storage).*permission denied", text, re.IGNORECASE):
        return Cause("permission", "The host's user is not allowed to use Podman. Check that this user can run \"podman ps\" there")
    return Cause("command", "")  # Podman's own message is the useful one
