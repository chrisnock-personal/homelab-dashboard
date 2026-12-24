"""People, PINs and sign-in for the dashboard.

A PIN says WHO is using the dashboard, so chores and events can be credited to the right person.
It is not a lock: anyone on the home network can still open the page. Only Settings and People
are admin-only, and the server checks that on every request (see app.py).

Stored in people.json: name, colour, admin flag and a salted scrypt hash of the PIN. The PIN itself
and the hash are never returned by the API or written to the log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Optional

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
MAX_NAME = 30
COLOUR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
PIN_RE = re.compile(r"^[0-9]{4}$")
LOCK_AFTER = 5          # wrong PINs before a person is locked out for a while
LOCK_FIRST = 60         # seconds, then doubles on each further wrong PIN
LOCK_MAX = 900          # at most 15 minutes
SESSION_DAYS = 30       # lifetime of a "Stay logged in" sign-in, counted from sign-in (use does not extend it)
SETUP_TRIES = 10        # wrong setup codes before the code stops working


class PeopleError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------- PINs ----------

def hash_pin(pin: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(pin.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{salt.hex()}:{digest.hex()}"


def check_pin(pin: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split(":")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except (ValueError, TypeError):
        return False


# ---------- checks on what people type ----------

def clean_name(value: Any) -> str:
    if not isinstance(value, str):
        raise PeopleError(400, "The name must be text.")
    name = value.strip()
    if not 1 <= len(name) <= MAX_NAME:
        raise PeopleError(400, f"The name must be 1 to {MAX_NAME} characters.")
    if any(unicodedata.category(ch).startswith("C") for ch in name):
        raise PeopleError(400, "The name has a character that is not allowed.")
    return name


def clean_colour(value: Any) -> str:
    if not isinstance(value, str) or not COLOUR_RE.match(value):
        raise PeopleError(400, "The colour must look like #1f6fd1.")
    return value.lower()


def clean_pin(value: Any) -> str:
    if not isinstance(value, str) or not PIN_RE.match(value):
        raise PeopleError(400, "The PIN must be exactly 4 digits.")
    return value


def clean_admin(value: Any) -> bool:
    if not isinstance(value, bool):
        raise PeopleError(400, "Admin must be yes or no.")
    return value


# ---------- the store ----------

class PeopleStore:
    """Reads people.json on each use, so an edit needs no restart. Writes are atomic and keep a backup."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.backup = self.path.with_name(self.path.name + ".bak")
        self._lock = threading.Lock()

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            people = data["people"]
            if not isinstance(people, list) or not all(isinstance(p, dict) and "id" in p for p in people):
                raise ValueError("bad shape")
            return people
        except (OSError, ValueError, KeyError, TypeError):
            raise PeopleError(
                500,
                "people.json could not be read. Restore people.json.bak or fix the file. The other tabs are not affected.",
            )

    def _write(self, people: list[dict[str, Any]]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "people": people}, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        if self.path.exists():
            shutil.copy2(self.path, self.backup)
        os.replace(tmp, self.path)

    @staticmethod
    def public(person: dict[str, Any]) -> dict[str, Any]:
        return {"id": person["id"], "name": person["name"], "colour": person["colour"], "admin": bool(person["admin"])}

    def list(self) -> list[dict[str, Any]]:
        return [self.public(p) for p in self._read()]

    def get(self, person_id: str) -> Optional[dict[str, Any]]:
        for p in self._read():
            if p["id"] == person_id:
                return self.public(p)
        return None

    def has_admin(self) -> bool:
        return any(p.get("admin") for p in self._read())

    def verify(self, person_id: str, pin: str) -> bool:
        for p in self._read():
            if p["id"] == person_id:
                return check_pin(pin, p.get("pin_hash", ""))
        return False

    def add(self, name: Any, colour: Any, pin: Any, admin: Any = False) -> dict[str, Any]:
        with self._lock:
            people = self._read()
            person = {
                "id": secrets.token_hex(6),
                "name": clean_name(name),
                "colour": clean_colour(colour),
                "admin": clean_admin(admin),
                "pin_hash": hash_pin(clean_pin(pin)),
            }
            people.append(person)
            self._write(people)
            return self.public(person)

    def _find(self, people: list[dict[str, Any]], person_id: str) -> dict[str, Any]:
        for p in people:
            if p["id"] == person_id:
                return p
        raise PeopleError(404, "No such person.")

    def update(self, person_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            people = self._read()
            person = self._find(people, person_id)
            if "name" in changes:
                person["name"] = clean_name(changes["name"])
            if "colour" in changes:
                person["colour"] = clean_colour(changes["colour"])
            if "admin" in changes:
                admin = clean_admin(changes["admin"])
                if person["admin"] and not admin:
                    self._keep_an_admin(people, person_id)
                person["admin"] = admin
            self._write(people)
            return self.public(person)

    def set_pin(self, person_id: str, pin: Any) -> None:
        with self._lock:
            people = self._read()
            self._find(people, person_id)["pin_hash"] = hash_pin(clean_pin(pin))
            self._write(people)

    def remove(self, person_id: str) -> None:
        with self._lock:
            people = self._read()
            person = self._find(people, person_id)
            if person["admin"]:
                self._keep_an_admin(people, person_id)
            self._write([p for p in people if p["id"] != person_id])

    @staticmethod
    def _keep_an_admin(people: list[dict[str, Any]], person_id: str) -> None:
        others = [p for p in people if p.get("admin") and p["id"] != person_id]
        if not others:
            raise PeopleError(409, "At least one admin must stay. Make another person an admin first.")


# ---------- sessions and sign-in limits (kept in memory: a restart asks people to sign in again) ----------

class Sessions:
    """Sign-ins on devices. "Stay logged in" sessions are saved (as hashes) in sessions.json,
    so they survive a dashboard restart, for up to SESSION_DAYS. Other sessions live in memory
    only, end with the browser session (the cookie has no lifetime) and end at a restart."""

    BROWSER_HOURS = 12  # cap on a browser-only session on the server, even while the browser stays open

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path else None
        self._by_hash: dict[str, tuple[str, float, bool]] = {}  # hash -> (person, expires, kept)
        self._lock = threading.Lock()
        self._load()

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return  # a damaged file: nobody stays signed in, and the next save rewrites it
        now = time.time()
        for key, item in (data.get("sessions") or {}).items():
            try:
                person, expires = str(item["person"]), float(item["expires"])
            except (KeyError, TypeError, ValueError):
                continue
            if expires > now:
                self._by_hash[key] = (person, expires, True)

    def _save(self) -> None:
        if not self._path:
            return
        kept = {k: {"person": p, "expires": e} for k, (p, e, keep) in self._by_hash.items() if keep}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"sessions": kept}, f)
        os.replace(tmp, self._path)

    def create(self, person_id: str, stay: bool = False) -> str:
        token = secrets.token_urlsafe(32)
        if stay:
            expires = time.time() + SESSION_DAYS * 86400
        else:
            expires = time.time() + self.BROWSER_HOURS * 3600
        with self._lock:
            self._by_hash[self._key(token)] = (person_id, expires, stay)
            if stay:
                self._save()
        return token

    def lookup(self, token: Optional[str]) -> Optional[str]:
        if not token:
            return None
        with self._lock:
            found = self._by_hash.get(self._key(token))
            if not found or found[1] < time.time():
                return None
            return found[0]

    RENEW_BELOW_S = (SESSION_DAYS - 1) * 86400  # a kept session with less than this left is renewed (at most one save a day)

    def renew(self, token: Optional[str]) -> bool:
        """A kept session in use gets SESSION_DAYS again. True when the cookie should be set again."""
        if not token:
            return False
        with self._lock:
            found = self._by_hash.get(self._key(token))
            now = time.time()
            if not found or not found[2] or found[1] <= now or found[1] - now >= self.RENEW_BELOW_S:
                return False
            self._by_hash[self._key(token)] = (found[0], now + SESSION_DAYS * 86400, True)
            self._save()
            return True

    def drop(self, token: Optional[str]) -> None:
        if token:
            with self._lock:
                if self._by_hash.pop(self._key(token), (None, None, False))[2]:
                    self._save()

    def drop_person(self, person_id: str) -> None:
        with self._lock:
            gone = [k for k, (pid, _, _) in self._by_hash.items() if pid == person_id]
            kept_gone = any(self._by_hash[k][2] for k in gone)
            for key in gone:
                del self._by_hash[key]
            if kept_gone:
                self._save()


class SignInGuard:
    """Slows down guessing: 10,000 PINs is few, so a person is locked out after repeated wrong PINs."""

    def __init__(self) -> None:
        self._fails: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def try_pin(self, person_id: str, check: Callable[[], bool]) -> bool:
        """Checks one PIN try. The lock covers the lockout test, the check and the record, so parallel tries cannot skip the limit."""
        with self._lock:
            count, until = self._fails.get(person_id, (0, 0.0))
            wait = max(0, int(until - time.time())) if count >= LOCK_AFTER else 0
            if wait:
                raise PeopleError(429, f"Too many wrong PINs. Try again in {wait} seconds.")
            if check():
                self._fails.pop(person_id, None)
                return True
            count += 1
            delay = min(LOCK_MAX, LOCK_FIRST * 2 ** (count - LOCK_AFTER)) if count >= LOCK_AFTER else 0
            self._fails[person_id] = (count, time.time() + delay)
            return False


class SetupCode:
    """The one-time code for the first admin. It is printed in the server log, so only someone who can read that log can use it."""

    def __init__(self) -> None:
        self.code = secrets.token_hex(4).upper()
        self.code = f"{self.code[:4]}-{self.code[4:]}"
        self.tries = 0
        self._lock = threading.Lock()

    def check(self, value: Any) -> bool:
        with self._lock:
            if self.code is None or self.tries >= SETUP_TRIES:
                return False
            if isinstance(value, str) and hmac.compare_digest(value.strip().upper().encode(), self.code.encode()):
                return True
            self.tries += 1
            return False

    def used(self) -> None:
        with self._lock:
            self.code = None
