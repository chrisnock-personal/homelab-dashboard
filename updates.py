"""Update check for the Proxmox host (#26, first slice). Read-only.

Lists the packages the host's package manager would upgrade, security ones first.
It never installs anything and never refreshes the package lists: the refresh is a POST that needs
more rights. The reply has no time of the last refresh, so the card says the age is unknown.

Whether a row is a security update is judged from its Origin text, which is not yet checked against
real rows on a live host. The PR says so.
"""

from __future__ import annotations

from typing import Any

SHOWN_NAMES = 8  # package names shown on the card; the count is always the full number


class UpdatesError(Exception):
    """The reply was not in the expected shape."""


def summarise(rows: Any) -> dict[str, Any]:
    if not isinstance(rows, list):
        raise UpdatesError("the update list was not in the expected shape")
    packages = [r for r in rows if isinstance(r, dict) and isinstance(r.get("Package"), str) and r["Package"]]
    security = [r for r in packages if _is_security(r)]
    others = [r for r in packages if not _is_security(r)]
    names = [r["Package"] for r in security + others][:SHOWN_NAMES]
    return {"total": len(packages), "security": len(security), "names": names, "age_known": False}


def _is_security(row: dict[str, Any]) -> bool:
    return "security" in str(row.get("Origin", "")).lower()
