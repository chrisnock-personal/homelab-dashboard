"""Job run logs for the Backups and Automations cards (#219). Read-only helpers.

A line that looks like it holds a secret (a password, token, key or cookie) is replaced by a
placeholder, never shown in part. Only the newest lines are kept, and each line is cut to a
fixed length, so a long log cannot fill the page.
"""

from __future__ import annotations

import re
from typing import Iterable

MAX_LINES = 500  # newest lines kept
MAX_CHARS = 500  # longest line shown, the rest is cut
SECRET = re.compile(r"(?i)(password|passwd|secret|token|api[_ -]?key|authorization|cookie|credential)")
REMOVED = "[line removed: it may hold a secret]"


def clean(lines: Iterable[object]) -> tuple[list[str], bool]:
    """(the lines to show, whether older lines were left out)."""
    texts = ["" if line is None else str(line) for line in lines]
    cut = len(texts) > MAX_LINES
    shown = [REMOVED if SECRET.search(text) else text[:MAX_CHARS] for text in texts[-MAX_LINES:]]
    return shown, cut
