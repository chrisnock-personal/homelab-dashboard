"""Update check for the Proxmox host (#26, first slice). Read-only.

Lists the packages the host's package manager would upgrade, in the order the reply gives them.
It never installs anything and never refreshes the package lists: the refresh is a POST that needs
more rights. The reply has no time of the last refresh, so the card says the age is unknown.

The reply cannot tell a security update from any other (#298): its Origin says only the source
(for example Proxmox or Debian), and no field names a suite. So the security count is None ("not known"),
and the split by Origin is given instead.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Optional

SHOWN_NAMES = 8  # package names shown on the card; the count is always the full number
MAX_LISTED = 500  # packages sent for the pop-up; a longer list says so


class UpdatesError(Exception):
    """The reply was not in the expected shape."""


def summarise(rows: Any) -> dict[str, Any]:
    if not isinstance(rows, list):
        raise UpdatesError("the update list was not in the expected shape")
    packages = [r for r in rows if isinstance(r, dict) and isinstance(r.get("Package"), str) and r["Package"]]
    names = [r["Package"] for r in packages][:SHOWN_NAMES]
    listed = [_package(r) for r in packages[:MAX_LISTED]]  # every package for the pop-up (#284)
    # Split by Origin, the biggest first. A row with no Origin is counted as "not given".
    counts = Counter(_origin_of(r) for r in packages)
    origins = [{"origin": name, "count": count} for name, count in counts.most_common()]
    return {"total": len(packages), "security": None, "security_known": False, "origins": origins,
            "names": names, "packages": listed, "listed_all": len(packages) <= MAX_LISTED, "age_known": False}


def _package(row: dict[str, Any]) -> dict[str, Any]:
    """One package for the pop-up. The current version is shown only when the reply gives it (OldVersion)."""
    def text(key: str) -> Optional[str]:
        value = row.get(key)
        return value[:80] if isinstance(value, str) and value else None
    return {"name": row["Package"][:120], "origin": text("Origin"), "current": text("OldVersion"), "new": text("Version")}


def _origin_of(row: dict[str, Any]) -> str:
    return text_of(row.get("Origin")) or "not given"


def text_of(value: Any) -> Optional[str]:
    return value[:80] if isinstance(value, str) and value else None
