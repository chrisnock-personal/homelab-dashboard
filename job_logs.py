"""Job run logs for the Backups and Automations cards (#219). Read-only helpers.

A line that looks like it holds a secret (a password, token, key, cookie or URL login) is replaced by a
placeholder, never shown in part. A private key block is removed from its BEGIN line to its END line.
Only the newest lines are kept, and each line is cut to a fixed length, so a long log cannot fill the page.
"""

from __future__ import annotations

import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

MAX_LINES = 500  # newest lines kept
MAX_CHARS = 500  # longest line shown, the rest is cut
PAGE = 5000  # lines asked for per read from the server
MAX_READ = 200000  # longest log read in full; longer logs are refused, not shown in part
SECRET = re.compile(
    r"(?i)(password|passwd|passphrase|secret|token|api[_ -]?key|authoriz|cookie|credential|bearer|sshpass|pwd"
    r"|\bpass(?:word)?\s*[=:]|://[^/\s]*:[^/\s@]*@)")
KEY_BEGIN = "-----BEGIN"
KEY_END = "-----END"
REMOVED = "[line removed: it may hold a secret]"
LOG_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,94}\.log")  # the only file names read from job-logs/
MAX_FILE_BYTES = 2_000_000  # a saved log: only its last part is read


class TooLong(Exception):
    """The log is longer than MAX_READ lines."""


def read_all(fetch: Callable[[int, int], list]) -> list:
    """Every line of a log, read a page at a time. ``fetch(start, limit)`` returns one page of raw rows."""
    rows: list = []
    start = 0
    while True:
        page = list(fetch(start, PAGE) or [])
        rows.extend(page)
        start += len(page)
        if len(page) < PAGE:
            return rows
        if len(rows) >= MAX_READ:
            raise TooLong()


def clean(lines: Iterable[object]) -> tuple[list[str], bool]:
    """(the lines to show, whether older lines were left out). Works on the whole log, then keeps the newest."""
    texts = ["" if line is None else str(line) for line in lines]
    removed = [False] * len(texts)
    in_key = False
    for i, text in enumerate(texts):
        if in_key:  # inside a private key block: everything up to its END line goes
            removed[i] = True
            in_key = KEY_END not in text
        elif KEY_BEGIN in text:
            removed[i] = True
            in_key = KEY_END not in text
        elif SECRET.search(text):
            removed[i] = True
    cut = len(texts) > MAX_LINES
    shown = [REMOVED if removed[i] else texts[i][:MAX_CHARS] for i in range(len(texts))][-MAX_LINES:]
    return shown, cut


def read_job_log(folder: Path, name: Any) -> tuple[Optional[list[str]], Optional[str]]:
    """The lines of one saved log in ``folder``, or why there are none: ``missing`` or ``unreadable``.

    The file is written by a lab script. A name that is not a plain file name, a symlink, or anything other
    than a regular file is refused, so only files the script wrote in that folder are read.
    """
    if not isinstance(name, str) or not LOG_NAME.fullmatch(name):
        return None, "missing"
    path = folder / name
    try:
        if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
            return None, "unreadable"
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > MAX_FILE_BYTES:
                handle.seek(size - MAX_FILE_BYTES)
                handle.readline()  # the cut can fall inside a line; drop that partial line
            raw = handle.read(MAX_FILE_BYTES)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    return raw.decode("utf-8", "replace").splitlines(), None


def no_log_message(entry: Any, now: float) -> str:
    """Why a job or item has no log, in plain words (#339). The reason comes from its job-status.json entry:
    turned off, not run yet (with its first due time when the file gives one), ran OK with no output, or,
    only when none of those applies, that the log has not been collected yet."""
    if isinstance(entry, dict):
        if entry.get("state") == "off":
            return "This job is turned off."
        if entry.get("state") == "waiting" or (entry.get("last_run") is None and entry.get("ok") is None):
            due = entry.get("due")
            if type(due) in (int, float) and 0 < due < 1e11:
                when = datetime.fromtimestamp(due, timezone.utc).strftime("%d %b %Y %H:%M UTC")
                return f"This job has not run yet. First run due {when}."
            return "This job has not run yet."
        if entry.get("ok") is True and entry.get("log_file") is None:
            return "The last run finished OK and wrote no output."
    return "The log has not been collected yet."
