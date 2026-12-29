"""Host health report (#181): read only. The dashboard reads two files that an hourly copy job puts in a folder
(last-status.json and report/index.html). It never writes, moves or deletes them. Missing or bad files are
reported as a message, never as a healthy host."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

DEFAULT_DIR = Path("/var/lib/homelab-dashboard/monitor-copy")
MAX_STATUS = 256 * 1024  # bytes
MAX_PAGE = 512 * 1024
STALE_S = 2 * 3600  # the copy runs hourly; older than two hours is shown as stale
BAD_WORDS = re.compile(r"down|unreachable|fail|error|critical|not answering", re.I)


def _read_capped(path: Path, limit: int) -> bytes | None:
    """Read only, and only a regular file of a sane size."""
    try:
        if not path.is_file() or path.stat().st_size > limit:
            return None
        with path.open("rb") as handle:
            return handle.read(limit + 1)[:limit]
    except OSError:
        return None


def _entry_text(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()[:200]
    if isinstance(entry, dict):
        for key in ("message", "text", "reason", "name"):
            if isinstance(entry.get(key), str):
                return entry[key].strip()[:200]
    return ""


def classify(hosts: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per host: good with no entries, warn with entries, bad when an entry names a failure."""
    rows = []
    for name in sorted(hosts):
        value = hosts[name]
        if not isinstance(value, list):
            # Not a list of entries: the host was not really checked, so it is never shown as good.
            rows.append({"name": str(name)[:64], "status": "bad", "reasons": ["Status entry is not in the expected format: not checked"]})
            continue
        reasons = [t for t in (_entry_text(e) for e in value) if t]
        if any(BAD_WORDS.search(r) for r in reasons):
            status = "bad"
        elif value:
            status = "warning"
        else:
            status = "good"
        rows.append({"name": str(name)[:64], "status": status, "reasons": reasons[:20]})
    return rows


def read_status(folder: Path, now: float | None = None) -> dict[str, Any]:
    """The status file as the dashboard shows it. 'available' is False when the file is missing or unreadable."""
    now = time.time() if now is None else now
    raw = _read_capped(folder / "last-status.json", MAX_STATUS)
    if raw is None:
        return {"available": False, "problem": f"No status copy found in {folder}. The hourly copy job may not be running.", "hosts": [], "checked": None, "age_s": None, "stale": False}
    try:
        data = json.loads(raw.decode("utf-8"))
        hosts = data["hosts"]
        if not isinstance(hosts, dict):
            raise ValueError("hosts is not a map")
        checked = data.get("checked")
        if not isinstance(checked, (int, float)) or isinstance(checked, bool):
            raise ValueError("checked is not a time")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return {"available": False, "problem": "The status copy is not in the expected format. Nothing is shown from it.", "hosts": [], "checked": None, "age_s": None, "stale": False}
    age = max(0, int(now - checked))
    return {"available": True, "problem": None, "hosts": classify(hosts), "checked": int(checked), "age_s": age, "stale": age > STALE_S}


def read_page(folder: Path) -> bytes | None:
    """The copied HTML report, or None when it is not there. Served in a sandboxed frame; never run here."""
    return _read_capped(folder / "report" / "index.html", MAX_PAGE)


# Sent with the page: no scripts, no network, no forms; styles and data images only. The only frame allowed is the
# dashboard's own "Full report" frame (same origin), so framing is SAMEORIGIN here, not DENY as on the other pages.
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Cache-Control": "no-store",
}
