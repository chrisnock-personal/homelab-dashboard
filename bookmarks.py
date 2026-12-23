"""Bookmarks: the file format, safe saving, icons, backups and the online status check.

Everything lives next to the app: bookmarks.json, bookmarks.previous.json (the version before the
last save), bookmarks.damaged.json (a broken file that was replaced from Settings) and icons/.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import logging
import os
import re
import ssl
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Optional
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("homelab-dashboard")

KB = 1024
MAX_ICON_BYTES = 256 * KB
MAX_ICON_PIXELS = 4096  # per side: a tiny file can still unpack to a huge picture
MAX_BOOKMARKS_BYTES = 512 * KB
# All icons in use. Keeps every backup small enough to be restored.
MAX_ICON_TOTAL = 5 * KB * KB
MAX_BACKUP_BYTES = 8 * KB * KB
MAX_ICON_FILES = 200
# An uploaded icon is not in the file until the form is saved, so young files are never cleaned up.
UNUSED_ICON_AGE = 3600.0  # seconds

BUILTIN_ICONS = (
    "games", "home", "music", "play", "tv", "film", "book", "download", "library", "pulse",
    "phone", "server", "router", "terminal", "dashboard", "homelab",
)
DISPLAYS = ("comfortable", "compact")
SORTS = ("defined", "az")
BACKINGS = ("light", "dark", "fill")
ICON_FILE_RE = re.compile(r"[0-9a-f]{32}\.(?:png|jpg|webp)")
ICON_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
BACKUP_FORMAT = "homelab-dashboard-backup"
NO_FILE = "new"  # the revision while there is no bookmarks.json

CHECK_INTERVAL = 60.0  # seconds
CHECK_TIMEOUT = 5.0  # seconds, for one whole check
CHECKS_AT_ONCE = 20
FAILS_BEFORE_DOWN = 2


# ---------- the file format ----------


class BookmarksError(Exception):
    """The bookmarks have a mistake. The message is shown on the page after the file name."""


def _mistake(where: str, problem: str) -> BookmarksError:
    return BookmarksError(f"has a mistake in {where}: {problem}")


def _text(item: dict[str, Any], key: str, where: str, required: bool = True) -> str:
    value = item.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise _mistake(where, f'"{key}" must be text')
    return value.strip()


def _objects(parent: dict[str, Any], key: str, where: str, required: bool = True) -> list[dict[str, Any]]:
    value = parent.get(key)
    if value is None and not required:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise _mistake(where, f'"{key}" must be a list of {{ }} items')
    return value


def _fill_hosts(text: str, hosts: dict[str, str], where: str) -> str:
    def lookup(match: re.Match[str]) -> str:
        if match[1] not in hosts:
            raise _mistake(where, f'"{match[1][:60]}" is not listed under "hosts"')
        return hosts[match[1]]

    return re.sub(r"\{([^{}]*)\}", lookup, text)


def _check_link_url(url: str, where: str) -> None:
    try:
        parts = urlsplit(url)
        valid = bool(parts.hostname) and (parts.port is None or parts.port > 0)
    except ValueError:
        valid = False
    # Browsers read a backslash as a slash and drop tabs, so neither may hide where a link goes.
    if not valid or parts.scheme not in ("http", "https") or re.search(r"[\s\\{}\x00-\x1f\x7f]", url):
        raise _mistake(where, "the address must be a full http:// or https:// address")
    if "@" in parts.netloc:
        raise _mistake(where, "the address must not contain a user name or password")


def _default_mark(name: str) -> str:
    words = re.findall(r"\w+", name)
    if len(words) > 1:
        return (words[0][0] + words[1][0]).upper()
    word = words[0] if words else name
    return word[0].upper() + word[1:2]


def _check_flag(item: dict[str, Any], where: str) -> bool:
    value = item.get("check")
    if value is not None and not isinstance(value, bool):
        raise _mistake(where, '"check" must be true or false')
    return value is not False


def _icon(item: dict[str, Any], key: str, where: str) -> Optional[str]:
    value = _text(item, key, where, required=False)
    if value and value not in BUILTIN_ICONS and not ICON_FILE_RE.fullmatch(value):
        raise _mistake(where, f'"{key}" must be a built-in icon name or an icon uploaded in Settings')
    return value or None


def parse_json(raw: bytes) -> Any:
    """JSON that can also be written back: no NaN and no broken characters."""
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return data
    except json.JSONDecodeError as exc:
        raise BookmarksError(f"is not valid JSON (line {exc.lineno})")
    except (ValueError, RecursionError):
        raise BookmarksError("is not valid JSON")


def check_bookmarks(data: Any) -> dict[str, Any]:
    """The one set of rules, for loading, saving and restoring. Returns what the page shows."""
    if not isinstance(data, dict):
        raise BookmarksError('must be one { } object with a "groups" list')

    hosts = data.get("hosts") or {}
    if not isinstance(hosts, dict) or not all(isinstance(v, str) and v.strip() for v in hosts.values()):
        raise _mistake('"hosts"', "it must be a { } object of names and addresses")
    hosts = {name: address.strip() for name, address in hosts.items()}
    display = data.get("display", "comfortable")
    if display not in DISPLAYS:
        raise _mistake('"display"', f'it must be one of {", ".join(DISPLAYS)}')
    sort = data.get("sort", "defined")
    if sort not in SORTS:
        raise _mistake('"sort"', f'it must be one of {", ".join(SORTS)}')

    groups = []
    for number, raw_group in enumerate(_objects(data, "groups", "the top level"), 1):
        group_name = _text(raw_group, "name", f"group {number}")
        links = []
        for position, raw in enumerate(_objects(raw_group, "links", f'group "{group_name[:60]}"'), 1):
            name = _text(raw, "name", f'group "{group_name[:60]}", link {position}')
            where = f'link "{name[:60]}"'
            url = _fill_hosts(_text(raw, "url", where), hosts, where)
            _check_link_url(url, where)
            fallback = _fill_hosts(_text(raw, "fallback", where, required=False), hosts, where) or None
            if fallback:
                _check_link_url(fallback, where)
            mark = _text(raw, "mark", where, required=False) or _default_mark(name)
            if len(mark) > 3:
                raise _mistake(where, '"mark" can have at most 3 characters')
            backing = _text(raw, "backing", where, required=False) or None
            if backing and backing not in BACKINGS:
                raise _mistake(where, f'"backing" must be one of {", ".join(BACKINGS)}')
            links.append(
                {
                    "name": name,
                    "note": _text(raw, "note", where, required=False),
                    "url": url,
                    **({"fallback": fallback} if fallback else {}),
                    "mark": mark,
                    "icon": _icon(raw, "icon", where),
                    "icon_dark": _icon(raw, "icon_dark", where),
                    "backing": backing,
                    "check": _check_flag(raw, where),
                }
            )
        shown = raw_group.get("shown", True)
        if not isinstance(shown, bool):
            raise _mistake(f'group "{group_name[:60]}"', '"shown" must be true or false')
        groups.append({"name": group_name, "shown": shown, "links": links})

    services = []
    for number, raw in enumerate(_objects(data, "services", "the top level", required=False), 1):
        name = _text(raw, "name", f"service {number}")
        where = f'service "{name[:60]}"'
        services.append(
            {
                "name": name,
                "note": _text(raw, "note", where, required=False),
                "address": _fill_hosts(_text(raw, "address", where), hosts, where),
                "check": _check_flag(raw, where),
            }
        )
    return {"display": display, "sort": sort, "groups": groups, "services": services}


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise BookmarksError("cannot be read by the server (check its permissions)")


def load_bookmarks(path: Path) -> dict[str, Any]:
    """Read and check the bookmarks file. No file means no bookmarks; a mistake raises BookmarksError."""
    raw = _read(path)
    return {"groups": [], "services": []} if raw is None else check_bookmarks(parse_json(raw))


# ---------- card address suggestions ----------

# Card address settings and the bookmark names that match them, tried in bookmark order.
SUGGEST_NAMES = {
    "PLEX_URL": ("plex",),
    "SONARR_URL": ("sonarr",),
    "RADARR_URL": ("radarr",),
    "SPEEDTEST_TRACKER_URL": ("speedtest",),
}
# Names that are on a home network only, where a certificate is usually not trusted by the dashboard.
PRIVATE_SUFFIXES = ("lab", "home", "local", "lan", "internal", "arpa", "test", "localdomain")


def connectable_origin(url: str) -> str:
    """The scheme, host and port of a bookmark address, if a card can connect to it; otherwise "".
    http is fine. https is only offered for a public name: the cards check certificates, and a home name or an
    address with a private certificate would fail."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        return ""
    if not host or not port_ok or parts.username or parts.password:
        return ""
    if parts.scheme == "https":
        try:
            ipaddress.ip_address(host)
            return ""
        except ValueError:
            pass
        if "." not in host or host.rsplit(".", 1)[-1] in PRIVATE_SUFFIXES:
            return ""
    elif parts.scheme != "http":
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def suggest_address(view: dict[str, Any], key: str) -> str:
    """A card address from the bookmarks for a setting, or "". Only a suggestion: the owner saves it."""
    names = SUGGEST_NAMES.get(key)
    if not names:
        return ""
    for group in view.get("groups", []):
        for link in group.get("links", []):
            if not any(name in link["name"].lower() for name in names):
                continue
            for candidate in (link["url"], link.get("fallback")):
                origin = connectable_origin(candidate) if candidate else ""
                if origin:
                    return origin
    return ""


# ---------- icons ----------


def _image_size(data: bytes) -> tuple[str, int, int]:
    """(kind, width, height) read from the content. Raises ValueError or IndexError if it is no such image."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and len(data) >= 33:
        return "png", int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data.startswith(b"\xff\xd8\xff"):
        at = 2
        while data[at] == 0xFF:
            marker = data[at + 1]
            if marker == 0xFF:  # padding
                at += 1
            elif 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = data[at + 5 : at + 7], data[at + 7 : at + 9]
                return "jpg", int.from_bytes(width, "big"), int.from_bytes(height, "big")
            else:
                at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8X":
            return "webp", int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        if kind == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return "webp", (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
        if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            sizes = (int.from_bytes(data[i : i + 2], "little") & 0x3FFF for i in (26, 28))
            return "webp", *sizes
    raise ValueError("not a supported image")


def icon_name(data: bytes) -> str:
    """The file name the server gives an icon: its fingerprint plus the type found in its content."""
    if len(data) > MAX_ICON_BYTES:
        raise StoreError(413, "The image is larger than 256 KB")
    try:
        kind, width, height = _image_size(data)
    except (ValueError, IndexError):
        raise StoreError(415, "The file is not a PNG, JPG or WebP image")
    if not (0 < width <= MAX_ICON_PIXELS and 0 < height <= MAX_ICON_PIXELS):
        raise StoreError(415, f"The image must be at most {MAX_ICON_PIXELS} pixels wide and high")
    return f"{hashlib.sha256(data).hexdigest()[:32]}.{kind}"


def _icons_in(view: dict[str, Any]) -> set[str]:
    links = [link for group in view["groups"] for link in group["links"]]
    return {v for link in links for v in (link["icon"], link["icon_dark"]) if v and ICON_FILE_RE.fullmatch(v)}


# ---------- saving ----------


class StoreError(Exception):
    """A request that cannot be done. The message is shown on the page."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _write_atomic(path: Path, data: bytes) -> None:
    """Write next to the target, then swap it in, so a crash leaves the old file or the new one, never half."""
    path = Path(os.path.realpath(path))
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            old = path.stat()
            os.chmod(temp, old.st_mode & 0o777)
            os.chown(temp, old.st_uid, old.st_gid)
        except FileNotFoundError:
            os.chmod(temp, 0o644)
        except PermissionError:
            pass  # not allowed to keep the old owner; the content matters more
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


class BookmarkStore:
    """All changes go through here, one at a time. Run one server process per folder."""

    def __init__(self, path: Path):
        self.path = path
        self.previous = path.with_name(f"{path.stem}.previous.json")
        self.damaged = path.with_name(f"{path.stem}.damaged.json")
        self.icons = path.with_name("icons")
        self._lock = threading.Lock()

    @staticmethod
    def _revision(raw: Optional[bytes]) -> str:
        return NO_FILE if raw is None else hashlib.sha256(raw).hexdigest()

    def for_settings(self) -> dict[str, Any]:
        """What the Settings tab needs: the file as written (with {names}) and as shown."""
        reply: dict[str, Any] = {"revision": None, "data": None, "view": None, "error": None}
        reply["has_previous"] = self._good_previous() is not None
        try:
            raw = _read(self.path)
            reply["revision"] = self._revision(raw)
            data = {"groups": []} if raw is None else parse_json(raw)
            reply.update(view=check_bookmarks(data), data=data)
        except BookmarksError as exc:
            reply["error"] = f"bookmarks.json {exc}."
        return reply

    def _good_previous(self) -> Optional[Any]:
        try:
            raw = _read(self.previous)
            data = None if raw is None else parse_json(raw)
            if data is not None:
                check_bookmarks(data)
            return data
        except BookmarksError:
            return None

    def _current(self, revision: Any) -> Optional[bytes]:
        try:
            raw = _read(self.path)
        except BookmarksError as exc:
            raise StoreError(500, f"Not saved. bookmarks.json {exc}.")
        if revision != self._revision(raw):
            raise StoreError(
                409,
                "Not saved. The bookmarks were changed somewhere else, such as another tab, after you opened them. "
                "Load the latest version and make your change again.",
            )
        return raw

    def save(self, data: Any, revision: Any) -> None:
        with self._lock:
            old = self._current(revision)
            if old is not None:
                try:
                    check_bookmarks(parse_json(old))
                except BookmarksError:
                    raise StoreError(
                        409,
                        "Not saved. bookmarks.json on the server is damaged, and saving would overwrite it. "
                        "Restore a backup or the previous version first, or fix the file.",
                    )
            view = self._checked(data, "Not saved.")
            known = (old or b"").decode("utf-8", "ignore")
            if any(name not in known and not (self.icons / name).is_file() for name in _icons_in(view)):
                raise StoreError(409, "Not saved. The uploaded icon is no longer on the server. Upload it again.")
            self._commit(old, data, view, {}, "Not saved.")

    def restore(self, backup: Any, revision: Any) -> None:
        if not isinstance(backup, dict) or backup.get("format") != BACKUP_FORMAT or backup.get("version") != 1:
            raise StoreError(422, "Not restored. This is not a backup file from this dashboard.")
        view = self._checked(backup.get("bookmarks"), "Not restored.")
        encoded = backup.get("icons")
        if not isinstance(encoded, dict):
            raise StoreError(422, "Not restored. The backup has no list of icons.")
        icons = {}
        for name, text in encoded.items():
            try:
                content = base64.b64decode(text, validate=True)
                matches = icon_name(content) == name
            except (TypeError, ValueError, binascii.Error):
                matches = False
            except StoreError as exc:
                raise StoreError(exc.status, f"Not restored. An icon in the backup was refused. {exc}.")
            if not matches:
                raise StoreError(422, "Not restored. An icon in the backup is damaged.")
            icons[name] = content
        with self._lock:
            old = self._current(revision)
            self._commit(old, backup["bookmarks"], view, icons, "Not restored.")

    def use_previous(self, revision: Any) -> None:
        with self._lock:
            old = self._current(revision)
            data = self._good_previous()
            if data is None:
                raise StoreError(404, "There is no usable previous version on the server.")
            self._commit(old, data, check_bookmarks(data), {}, "Not restored.")

    @staticmethod
    def _checked(data: Any, prefix: str) -> dict[str, Any]:
        try:
            return check_bookmarks(data)
        except BookmarksError as exc:
            problem = str(exc).replace("has a mistake in ", "Check ", 1)
            raise StoreError(422, f"{prefix} {problem[0].upper()}{problem[1:]}.")

    def _commit(
        self, old: Optional[bytes], data: Any, view: dict[str, Any], new_icons: dict[str, bytes], prefix: str
    ) -> None:
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(raw) > MAX_BOOKMARKS_BYTES:
            raise StoreError(413, f"{prefix} The bookmarks are larger than {MAX_BOOKMARKS_BYTES // KB} KB.")
        used = _icons_in(view)
        total = 0
        for name in used:
            file = self.icons / name
            total += len(new_icons[name]) if name in new_icons else file.stat().st_size if file.is_file() else 0
        if total > MAX_ICON_TOTAL:
            raise StoreError(413, f"{prefix} All icons together can be at most {MAX_ICON_TOTAL // KB // KB} MB.")
        try:
            for name in used & new_icons.keys():
                self._write_icon(name, new_icons[name])
            if old is not None:
                try:
                    old_data = parse_json(old)
                    check_bookmarks(old_data)
                    if old_data != data:
                        _write_atomic(self.previous, old)
                except BookmarksError:
                    _write_atomic(self.damaged, old)  # and keep the last good previous version
            _write_atomic(self.path, raw)
        except OSError:
            log.exception("Could not save the bookmarks")
            raise StoreError(500, f"{prefix} The server cannot write to its folder (check permissions and free space).")
        self._clean_icons()

    # ---------- icon files ----------

    def add_icon(self, data: bytes) -> str:
        name = icon_name(data)
        with self._lock:
            try:
                self._clean_icons()
                if not (self.icons / name).is_file() and self.icons.is_dir():
                    if sum(1 for _ in self.icons.iterdir()) >= MAX_ICON_FILES:
                        raise StoreError(409, "There are too many icons. Unused ones are removed after an hour.")
                self._write_icon(name, data)
            except OSError:
                log.exception("Could not save an icon")
                raise StoreError(500, "The server cannot write to its icons folder (check permissions and free space).")
        return name

    def _write_icon(self, name: str, data: bytes) -> None:
        self.icons.mkdir(exist_ok=True)
        _write_atomic(self.icons / name, data)  # also when it exists: a fresh date keeps it from being cleaned up

    def icon(self, name: str) -> Optional[tuple[bytes, str]]:
        if not ICON_FILE_RE.fullmatch(name):
            return None
        try:
            return (self.icons / name).read_bytes(), ICON_TYPES[name.rsplit(".", 1)[1]]
        except OSError:
            return None

    def _clean_icons(self) -> None:
        """Remove old icons that no kept version names. Looks at the raw text, so a damaged file counts too."""
        try:
            kept: set[str] = set()
            for path in (self.path, self.previous, self.damaged):
                kept.update(ICON_FILE_RE.findall((_read(path) or b"").decode("utf-8", "ignore")))
            for file in self.icons.iterdir() if self.icons.is_dir() else ():
                ours = ICON_FILE_RE.fullmatch(file.name) and file.name not in kept
                if ours and time.time() - file.stat().st_mtime > UNUSED_ICON_AGE:
                    file.unlink()
        except (OSError, BookmarksError):
            log.warning("Could not clean up unused icons", exc_info=True)

    def backup(self) -> dict[str, Any]:
        with self._lock:
            try:
                raw = _read(self.path)
                data = {"groups": []} if raw is None else parse_json(raw)
                names = _icons_in(check_bookmarks(data))
            except BookmarksError as exc:
                raise StoreError(409, f"No backup made. bookmarks.json {exc}.")
            found = {name: self.icon(name) for name in sorted(names)}
        icons = {name: base64.b64encode(icon[0]).decode() for name, icon in found.items() if icon}
        return {"format": BACKUP_FORMAT, "version": 1, "bookmarks": data, "icons": icons}


# ---------- online status ----------


def status_key(item: dict[str, Any]) -> Optional[str]:
    """What to check for a link or service: its web address, or tcp://name:port. None means not checked."""
    if not item["check"]:
        return None
    if "url" in item:
        # A link with a fallback address is checked there: the name may not resolve from the dashboard host.
        return item.get("fallback") or item["url"]
    try:
        parts = urlsplit(f"//{item['address']}")
        if parts.hostname and parts.port and parts.netloc == item["address"] and "@" not in parts.netloc:
            return f"tcp://{parts.netloc}"
    except ValueError:
        pass
    return None


def _check_tls() -> ssl.SSLContext:
    """Only for the status check, which sends nothing private: self-signed and old certificates are fine."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.set_ciphers("DEFAULT:@SECLEVEL=0")
    return context


CHECK_TLS = _check_tls()


async def probe(key: str) -> bool:
    """True if anything answers: any HTTP reply for a web address, an open port for tcp://."""
    if key.startswith("tcp://"):
        parts = urlsplit(key)
        _, writer = await asyncio.open_connection(parts.hostname, parts.port)
        writer.close()
        return True
    # A new client each time, so no cookies are kept. trust_env=False: no proxy and no saved logins.
    async with httpx.AsyncClient(verify=CHECK_TLS, trust_env=False, timeout=CHECK_TIMEOUT) as client:
        headers = {"User-Agent": "homelab-dashboard-status"}
        async with client.stream("GET", key, headers=headers, follow_redirects=False):
            return True  # the headers are in; the body is not read


class StatusChecker:
    """Checks every address about once a minute in the background. Pages only read the last result."""

    def __init__(
        self,
        targets: Callable[[], Iterable[str]],
        probe: Callable[[str], Awaitable[bool]] = probe,
        interval: float = CHECK_INTERVAL,
        timeout: float = CHECK_TIMEOUT,
        on_change: Optional[Callable[[str, str], Awaitable[Any]]] = None,
    ):
        self._targets, self._probe, self._interval, self._timeout = targets, probe, interval, timeout
        # Called with (address, "down" or "online") only when a service really changes state.
        # Runs as its own task, so a slow or failed alert never holds up the checks.
        self._on_change = on_change
        self._fails: dict[str, int] = {}
        self._status: dict[str, str] = {}
        self._changed: Optional[asyncio.Event] = None
        self._tasks: set[asyncio.Task] = set()

    def status(self, key: Optional[str]) -> str:
        return self._status.get(key, "unchecked") if key else "unchecked"

    def bookmarks_changed(self) -> None:
        """Check new addresses now instead of at the next round. Call from the event loop."""
        if self._changed:
            self._changed.set()

    async def check(self, only_new: bool = False) -> None:
        keys = set(await asyncio.to_thread(self._targets))
        for gone in self._fails.keys() - keys:
            del self._fails[gone]
            self._status.pop(gone, None)
        if only_new:
            keys -= self._fails.keys()
        slots = asyncio.Semaphore(CHECKS_AT_ONCE)

        async def one(key: str) -> None:
            async with slots:
                try:
                    ok = await asyncio.wait_for(self._probe(key), self._timeout)
                except Exception:  # refused, timed out, unknown name, not HTTP: all mean no answer
                    ok = False
            self._fails[key] = 0 if ok else self._fails.get(key, 0) + 1
            before = self._status.get(key)
            if ok:
                self._status[key] = "online"
            elif self._fails[key] >= FAILS_BEFORE_DOWN:
                self._status[key] = "down"
            after = self._status.get(key)
            if self._on_change and before != after and (before, after) in (("online", "down"), ("down", "online")):
                task = asyncio.create_task(self._notify(key, after))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)


        await asyncio.gather(*(one(key) for key in keys))

    async def _notify(self, key: str, state: str) -> None:
        try:
            await self._on_change(key, state)
        except Exception:
            log.exception("The alert for %s could not be sent; checks carry on", key)

    async def run(self) -> None:
        self._changed = asyncio.Event()
        loop = asyncio.get_running_loop()
        next_round = loop.time()
        while True:
            full = loop.time() >= next_round
            if full:
                next_round = loop.time() + self._interval
            self._changed.clear()
            try:
                await self.check(only_new=not full)
            except BookmarksError:
                pass  # the page reports a damaged file; keep the last results
            except Exception:
                log.exception("The status check failed; trying again at the next round")
            try:
                await asyncio.wait_for(self._changed.wait(), max(0.0, next_round - loop.time()))
            except asyncio.TimeoutError:
                pass
