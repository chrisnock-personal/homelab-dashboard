"""Dashboard data backup and restore (issue 170). Admin only: the routes in app.py check that.

The archive is one zip file: manifest.json (format, version, what is in it, a SHA-256 and size for each file)
plus the data files. Secrets (secrets.db and its key), sessions, logs and history are never put in it.
Settings are written for reference and shown in the preview; restore does not re-apply them, because a saved
address is tied to its token on the Settings tab.

Restore reads the whole file first. Every check runs before anything is written. A damaged, foreign or
unexpected file raises RestoreError and changes nothing. Names inside the archive are matched against a fixed
list, never used as a path: each file goes to the path the dashboard already has for it.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

FORMAT = "homelab-dashboard-data"
VERSION = 1
MAX_BYTES = 20 * 1024 * 1024  # a whole archive, in bytes
MAX_MEMBER_BYTES = 10 * 1024 * 1024
# certificates.json is left out on purpose: it is the certificate checker's memory, held in the running process,
# so a restored copy would be ignored or overwritten at the next save.
RESTORED = ("people.json", "bookmarks.json", "chores.json", "events.json", "smarthome.json", "restore_tests.json")
REFERENCE_ONLY = ("settings.json",)
LABELS = {
    "people.json": "People and PIN hashes", "bookmarks.json": "Bookmarks", "chores.json": "Chores",
    "events.json": "Calendar events", "smarthome.json": "Smart home", "restore_tests.json": "Restore test records",
    "settings.json": "Settings (shown only, not restored)",
}


class RestoreError(Exception):
    """The file cannot be restored. The message is safe to show; nothing was changed."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build(files: dict[str, bytes], settings: dict[str, str], now: datetime | None = None) -> bytes:
    """The archive bytes for these data files (name -> bytes) and settings (key -> value)."""
    members = {**{name: files[name] for name in RESTORED if name in files},
               "settings.json": json.dumps(settings, indent=2, sort_keys=True).encode("utf-8")}
    manifest = {
        "format": FORMAT, "version": VERSION,
        "created": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": {name: {"sha256": _sha(data), "size": len(data)} for name, data in members.items()},
        "note": "Contains PIN hashes: keep this file private. Secrets are not included and must be entered again after a restore.",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
        for name, data in members.items():
            archive.writestr(name, data)
    return out.getvalue()


def _check_entry(name: str, entry: dict[str, Any]) -> None:
    """Runs the store's own field checks on one entry. Raises if any field is missing or wrong."""
    if name == "people.json":
        import people
        people.clean_name(entry.get("name"))
        people.clean_colour(entry.get("colour"))
        if not isinstance(entry.get("admin"), bool):
            raise ValueError("admin")
    elif name == "chores.json":
        import chores
        chores.clean_title(entry.get("title"))
        chores.clean_points(entry.get("points"))
        chores.clean_due(entry.get("due"))
        chores.clean_repeat(entry.get("repeat"))
        if not isinstance(entry.get("person_id"), str):
            raise ValueError("person_id")
        date.fromisoformat(str(entry.get("start")))  # the chore's first day must be a real date
    elif name == "events.json":
        import events
        events.normalise({k: entry.get(k) for k in ("title", "person_id", "date", "end_date", "all_day", "start", "end")})


def count_of(name: str, raw: bytes) -> int:
    """How many entries a data file holds, after checking that it has the shape its store expects.
    Raises RestoreError for anything else, so a wrong-shaped file is refused before anything is written."""
    if name not in RESTORED:
        raise RestoreError(f"File not recognised: {name} is not a file this dashboard restores. Nothing was changed.")
    try:
        if name == "bookmarks.json":
            import bookmarks
            view = bookmarks.check_bookmarks(bookmarks.parse_json(raw))
            return sum(len(group["links"]) for group in view["groups"]) + len(view["services"])
        if name == "smarthome.json":
            import smarthome
            home = smarthome.parse_home(json.loads(raw.decode("utf-8")))
            return len(home.items) + len(home.people)
        if name == "restore_tests.json":
            import restore_tests
            return restore_tests.count_bytes(raw)
        data = json.loads(raw.decode("utf-8-sig"))
        key = {"people.json": "people", "chores.json": "chores", "events.json": "events"}[name]
        items = data.get(key) if isinstance(data, dict) else None
        if not isinstance(items, list) or not all(isinstance(entry, dict) and "id" in entry for entry in items):
            raise ValueError("shape")
        # Each entry must pass the same checks its store applies when it reads the file, so a file that
        # restores cannot make a page fail later (#303).
        for entry in items:
            _check_entry(name, entry)
        if name == "people.json" and not any(entry.get("admin") is True for entry in items):
            # Without an admin nobody can sign in, and the dashboard asks for the setup code again (#304).
            raise RestoreError("File damaged: people.json has no admin, so nobody could sign in. Nothing was changed.")
        return len(items)
    except RestoreError:
        raise
    except Exception:  # any shape problem in the file: refuse it, never a server error
        raise RestoreError(f"File damaged: {name} does not have the shape the dashboard expects. Nothing was changed.")


def inspect(data: bytes) -> dict[str, Any]:
    """Check the whole archive without writing anything. Returns what a restore would do."""
    if len(data) > MAX_BYTES:
        raise RestoreError("The file is too large to be a dashboard backup.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise RestoreError("File not recognised: it is not a dashboard backup archive. Nothing was changed.")
    with archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise RestoreError("File not recognised: an entry name appears twice. Nothing was changed.")
        for name in names:
            if name != os.path.basename(name) or "\\" in name or name in ("", ".", ".."):
                raise RestoreError(f"File not recognised: unexpected entry name. Nothing was changed.")
            if name != "manifest.json" and name not in RESTORED + REFERENCE_ONLY:
                raise RestoreError("File not recognised: it holds a file this dashboard does not keep. Nothing was changed.")
        if "manifest.json" not in names:
            raise RestoreError("File not recognised: no manifest. Nothing was changed.")
        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise RestoreError("File not recognised: the manifest is damaged. Nothing was changed.")
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
            raise RestoreError("File not recognised: it is not a dashboard backup of this version. Nothing was changed.")
        listed = manifest.get("files")
        if not isinstance(listed, dict) or set(listed) != set(names) - {"manifest.json"}:
            raise RestoreError("File damaged: the files do not match the manifest. Nothing was changed.")
        contents: dict[str, bytes] = {}
        for name, info in listed.items():
            if not isinstance(info, dict) or not isinstance(info.get("size"), int) or not isinstance(info.get("sha256"), str):
                raise RestoreError(f"File damaged: the manifest entry for {name} is not valid. Nothing was changed.")
            if info["size"] > MAX_MEMBER_BYTES or info["size"] != archive.getinfo(name).file_size:
                raise RestoreError(f"File damaged: {name} has the wrong size. Nothing was changed.")
            content = archive.read(name)
            if _sha(content) != info["sha256"]:
                raise RestoreError(f"File damaged: {name} does not match its checksum. Nothing was changed.")
            contents[name] = content
    counts: dict[str, int] = {name: count_of(name, contents[name]) for name in RESTORED if name in contents}
    settings: dict[str, str] = {}
    if "settings.json" in contents:
        try:
            settings = json.loads(contents["settings.json"].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise RestoreError("File damaged: the settings are not valid. Nothing was changed.")
        if not isinstance(settings, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in settings.items()):
            raise RestoreError("File damaged: the settings have the wrong shape. Nothing was changed.")
    return {"preview_id": _sha(data), "created": manifest.get("created"), "contents": contents,
            "counts": counts, "settings": settings}


def preview_rows(inspected: dict[str, Any], current: dict[str, int]) -> list[dict[str, Any]]:
    """One row per file for the preview: what is in the archive and what the dashboard holds now."""
    rows = []
    for name in RESTORED:
        if name in inspected["counts"]:
            rows.append({"file": name, "label": LABELS[name], "in_archive": inspected["counts"][name],
                         "now": current.get(name), "action": "replace"})
    rows.append({"file": "settings.json", "label": LABELS["settings.json"],
                 "in_archive": len(inspected["settings"]), "now": None, "action": "not restored"})
    return rows


def restore(inspected: dict[str, Any], targets: dict[str, Path]) -> list[str]:
    """Write the checked files to their dashboard paths. targets maps each restorable file name to its path."""
    written = []
    for name in RESTORED:
        if name not in inspected["contents"]:
            continue
        target = Path(targets[name])
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(inspected["contents"][name])
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise RestoreError(f"{LABELS[name]} could not be written. The files written before it were replaced; check the data folder.")
        written.append(name)
    return written
