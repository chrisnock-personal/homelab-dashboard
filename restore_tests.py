"""Manual restore-test records (#133, step 3): a signed-in person says a backup job or item was restored and checked.

The record is kept in restore_tests.json next to the app (not committed). It is owned by the dashboard, because
job-status.json is written by a lab script. One record per job ("Job") or per item ("Job/Item"); only the latest is kept.
The name is the signed-in person's, taken by the server, never from the request. A damaged file is not overwritten:
it shows as "not read" and saving is refused until someone fixes or removes it.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Optional

MAX_FILE_BYTES = 256 * 1024
NOTE_MAX = 200
RESULTS = {"passed": True, "failed": False}
COPIES = {"stored": "stored", "method": "method"}  # the form's value -> the scope restore_status reads
FIELDS = ("job", "item", "date", "result", "copy", "note")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
UNREAD = "The restore test record could not be read. Nothing was saved and the file was not changed."


class RestoreTestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _record_ok(value: Any) -> bool:
    return (isinstance(value, dict) and type(value.get("at")) in (int, float) and type(value.get("ok")) is bool
            and value.get("scope") in ("stored", "method"))


class RestoreTestStore:
    """Reads restore_tests.json on each use. Writes are atomic and serialised by a lock."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        """Records by key, or (None, reason) when the file is there but cannot be used. No file is no records."""
        try:
            if not self.path.exists():
                return {}, None
            raw = self.path.read_bytes()
        except OSError:
            return None, UNREAD
        if len(raw) > MAX_FILE_BYTES:
            return None, UNREAD
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return None, UNREAD
        if not isinstance(data, dict) or not isinstance(data.get("records"), dict):
            return None, UNREAD
        return {key: value for key, value in data["records"].items() if isinstance(key, str) and _record_ok(value)}, None

    def save(self, key: str, record: dict[str, Any]) -> None:
        with self._lock:
            records, problem = self.load()
            if problem is not None:
                raise RestoreTestError(503, problem)
            records[key] = record
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                tmp.write_text(json.dumps({"version": 1, "records": records}, indent=2), encoding="utf-8")
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except OSError as exc:
                raise RestoreTestError(503, f"The restore test record could not be written: {exc.strerror or exc}. Nothing was saved.") from exc


def _unknown(body: dict[str, Any]) -> None:
    for name in body:
        if name == "who":
            raise RestoreTestError(422, "The name comes from the person signed in. Nothing was saved.")
        if name not in FIELDS:
            raise RestoreTestError(422, f"Unknown field: {str(name)[:40]}. Nothing was saved.")


def check_request(body: Any, listed: list[dict[str, Any]], today: date, now: float) -> tuple[str, dict[str, Any]]:
    """Checks a request for one listed backup job or item. Returns (key, record) or raises RestoreTestError.

    The record has `at` (the time the test counts from: now for today, local midnight for an earlier day),
    `date`, `ok`, `scope` ("stored" or "method") and `words` (the note). The caller adds `who`.
    """
    if not isinstance(body, dict):
        raise RestoreTestError(422, "The request is not in the right form. Nothing was saved.")
    _unknown(body)
    name = body.get("job")
    by_name = {job["name"]: job for job in listed}
    if not isinstance(name, str) or name not in by_name:
        raise RestoreTestError(404, "No such backup job is listed. Nothing was saved.")
    job = by_name[name]
    if job.get("kind") == "automation":
        raise RestoreTestError(422, "This job makes no backup, so it has no restore test. Nothing was saved.")
    item = body.get("item")
    names = [entry["name"] for entry in job["items"]]
    if names:
        if not isinstance(item, str) or item not in names:
            raise RestoreTestError(422, "Choose the item this test is for. Nothing was saved.")
        key = f"{name}/{item}"
    else:
        if item not in (None, ""):
            raise RestoreTestError(422, "This job has no items. Nothing was saved.")
        key = name
    text = body.get("date")
    if not isinstance(text, str) or not DATE_RE.fullmatch(text):
        raise RestoreTestError(422, "The date is not valid. Use YYYY-MM-DD. Nothing was saved.")
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise RestoreTestError(422, "The date is not valid. Nothing was saved.")
    if day > today:
        raise RestoreTestError(422, "The date is in the future. Nothing was saved.")
    result = body.get("result")
    if not isinstance(result, str) or result not in RESULTS:  # a list or object would fail the lookup itself
        raise RestoreTestError(422, "Choose passed or failed. Nothing was saved.")
    copy = body.get("copy")
    if not isinstance(copy, str) or copy not in COPIES:
        raise RestoreTestError(422, "Choose a stored copy or method only. Nothing was saved.")
    note = body.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note) > NOTE_MAX:
        raise RestoreTestError(422, f"The note is text of up to {NOTE_MAX} characters. Nothing was saved.")
    if day == today:
        at = now
    else:
        at = datetime.combine(day, dtime.min).timestamp()
    record = {"at": round(at, 3), "date": text, "ok": RESULTS[result], "scope": COPIES[copy], "words": note.strip()}
    return key, record


def count_bytes(raw: bytes) -> int:
    """How many records a restore_tests.json holds. Raises ValueError unless every record has the shape the store
    reads, so a damaged copy in an archive is refused before anything is written."""
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("too large")
    data = json.loads(raw.decode("utf-8-sig"))
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, dict) or not all(isinstance(key, str) and _record_ok(value) for key, value in records.items()):
        raise ValueError("shape")
    return len(records)
