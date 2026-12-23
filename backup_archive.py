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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FORMAT = "homelab-dashboard-data"
VERSION = 1
MAX_BYTES = 20 * 1024 * 1024  # a whole archive, in bytes
MAX_MEMBER_BYTES = 10 * 1024 * 1024
RESTORED = ("people.json", "bookmarks.json", "chores.json", "events.json", "smarthome.json", "certificates.json")
REFERENCE_ONLY = ("settings.json",)
LABELS = {
    "people.json": "People and PIN hashes", "bookmarks.json": "Bookmarks", "chores.json": "Chores",
    "events.json": "Calendar events", "smarthome.json": "Smart home", "certificates.json": "Certificate names",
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


def _count(data: Any) -> int:
    return len(data)  # a list of entries, or a dict of entries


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
            if info.get("size", -1) > MAX_MEMBER_BYTES or info.get("size") != archive.getinfo(name).file_size:
                raise RestoreError(f"File damaged: {name} has the wrong size. Nothing was changed.")
            content = archive.read(name)
            if _sha(content) != info.get("sha256"):
                raise RestoreError(f"File damaged: {name} does not match its checksum. Nothing was changed.")
            contents[name] = content
    counts: dict[str, int] = {}
    for name in RESTORED:
        if name not in contents:
            continue
        try:
            counts[name] = _count(json.loads(contents[name].decode("utf-8-sig")))
        except (ValueError, UnicodeDecodeError):
            raise RestoreError(f"File damaged: {name} is not valid JSON. Nothing was changed.")
    settings: dict[str, str] = {}
    if "settings.json" in contents:
        try:
            settings = json.loads(contents["settings.json"].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise RestoreError("File damaged: the settings are not valid. Nothing was changed.")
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
