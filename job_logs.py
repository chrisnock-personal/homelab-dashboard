"""Job run logs for the Backups and Automations cards (#219). Read-only helpers.

A line that looks like it holds a secret (a password, token, key, cookie or URL login) is replaced by a
placeholder, never shown in part. A private key block is removed from its BEGIN line to its END line.
Only the newest lines are kept, and each line is cut to a fixed length, so a long log cannot fill the page.
"""

from __future__ import annotations

import re
from typing import Callable, Iterable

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
