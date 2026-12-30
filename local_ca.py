"""The local certificate authority (CA) certificate that the dashboard offers for download (#370).

Only the public root certificate is accepted. Anything with a private key is refused, and nothing is connected to.
The certificate is kept as one PEM file next to the bookmarks file.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Optional

import certificates
from bookmarks import _write_atomic

FILE_NAME = "local-ca.pem"
DOWNLOAD_NAME = "local-ca.crt"
MAX_BYTES = 64 * 1024
BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----([^-]*)-----END \1-----")
KEY_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
BASIC_CONSTRAINTS = b"\x55\x1d\x13"  # the OID 2.5.29.19, as it appears inside an extension
log = logging.getLogger("homelab.local_ca")


class LocalCAError(Exception):
    """The certificate was refused. The message is shown on the page."""


def _is_ca(der: bytes) -> bool:
    """True when the certificate says it is an authority (basicConstraints cA TRUE)."""
    body = certificates._parts(certificates._parts(certificates._parts(der)[0][1])[0][1])
    if body[0][0] == 0xA0:  # version
        body = body[1:]
    for tag, content in body[6:]:
        if tag != 0xA3:  # extensions
            continue
        for _, extension in certificates._parts(certificates._parts(content)[0][1]):
            fields = certificates._parts(extension)
            if fields[0][1] == BASIC_CONSTRAINTS:
                inner = certificates._parts(fields[-1][1])
                seq = certificates._parts(inner[0][1]) if inner else []
                return bool(seq) and seq[0][0] == 0x01 and seq[0][1] == b"\xff"
    return False


def fingerprint(der: bytes) -> str:
    """SHA-256 of the certificate, as pairs of capital hex digits separated by colons."""
    pairs = re.findall(r"..", hashlib.sha256(der).hexdigest().upper())
    return ":".join(pairs)


def read_pem(text: str) -> tuple[bytes, dict[str, Any]]:
    """The certificate (DER) and what the page shows. Raises LocalCAError with a plain message."""
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise LocalCAError("That is too large for one certificate. Paste only the certificate.")
    if KEY_BLOCK.search(text):
        raise LocalCAError("This contains a private key. Paste only the public certificate. A private key is never accepted.")
    blocks = BLOCK.findall(text)
    if len(blocks) != 1 or blocks[0][0] != "CERTIFICATE":
        raise LocalCAError("Paste exactly one certificate, in PEM form (the text between BEGIN CERTIFICATE and END CERTIFICATE).")
    try:
        der = base64.b64decode(re.sub(r"\s", "", blocks[0][1]), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise LocalCAError("The certificate text is not valid PEM. Copy it again, including the BEGIN and END lines.") from exc
    try:
        if len(certificates._parts(der)) != 1:  # nothing may ride along after the certificate
            raise LocalCAError("The text holds more than the certificate. Copy only the certificate.")
        cert = certificates.parse(der)
        is_ca = _is_ca(der)
    except (ValueError, IndexError) as exc:
        raise LocalCAError("That is not a certificate that could be read.") from exc
    if not is_ca:
        raise LocalCAError("This is not an authority certificate. Use the root certificate of your local authority, which is marked as an authority.")
    return der, {"name": cert["subject"] or "Local certificate authority", "not_after": cert["not_after"], "fingerprint": fingerprint(der)}


def _pem(der: bytes) -> bytes:
    body = base64.b64encode(der).decode("ascii")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return ("-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n").encode("ascii")


def save(path: Path, text: str) -> dict[str, Any]:
    """Check the pasted certificate, then keep it as the public PEM. Nothing is written when it is refused."""
    der, info = read_pem(text)
    _write_atomic(path, _pem(der))
    return info


def load(path: Path) -> Optional[tuple[bytes, dict[str, Any]]]:
    """The saved certificate, or None when none is set or the file no longer reads as one."""
    try:
        text = path.read_text(encoding="ascii", errors="replace")
    except FileNotFoundError:
        return None
    except OSError:
        log.warning("The local certificate file could not be read")
        return None
    try:
        return read_pem(text)
    except LocalCAError:
        log.warning("The local certificate file is not a usable certificate")
        return None


def summary(path: Path) -> Optional[dict[str, Any]]:
    """What the Certificates section shows, or None when nothing is set."""
    found = load(path)
    if found is None:
        return None
    _, info = found
    return {**info, "download_name": DOWNLOAD_NAME}


def download(path: Path) -> Optional[bytes]:
    """The certificate in DER form, which phones and Windows open directly as a .crt file."""
    found = load(path)
    return None if found is None else found[0]
