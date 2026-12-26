"""Update check for the Proxmox host (#26, first slice). Read-only.

Lists the packages the host's package manager would upgrade, security ones first.
It never installs anything and never refreshes the package lists: the refresh is a POST that needs
more rights. The reply has no time of the last refresh, so the card says the age is unknown.

Whether a row is a security update is judged from its Origin text, which is not yet checked against
real rows on a live host. The PR says so.
"""

from __future__ import annotations

from typing import Any, Optional

SHOWN_NAMES = 8  # package names shown on the card; the count is always the full number
MAX_LISTED = 500  # packages sent for the pop-up; a longer list says so


class UpdatesError(Exception):
    """The reply was not in the expected shape."""


def summarise(rows: Any) -> dict[str, Any]:
    if not isinstance(rows, list):
        raise UpdatesError("the update list was not in the expected shape")
    packages = [r for r in rows if isinstance(r, dict) and isinstance(r.get("Package"), str) and r["Package"]]
    security = [r for r in packages if _is_security(r)]
    others = [r for r in packages if not _is_security(r)]
    ordered = security + others
    names = [r["Package"] for r in ordered][:SHOWN_NAMES]
    listed = [_package(r) for r in ordered[:MAX_LISTED]]  # every package for the pop-up (#284), security first
    return {"total": len(packages), "security": len(security), "names": names, "packages": listed,
            "listed_all": len(ordered) <= MAX_LISTED, "age_known": False}


def _package(row: dict[str, Any]) -> dict[str, Any]:
    """One package for the pop-up. The current version is shown only when the reply gives it (OldVersion)."""
    def text(key: str) -> Optional[str]:
        value = row.get(key)
        return value[:80] if isinstance(value, str) and value else None
    return {"name": row["Package"][:120], "security": _is_security(row), "current": text("OldVersion"), "new": text("Version")}


def _is_security(row: dict[str, Any]) -> bool:
    return "security" in str(row.get("Origin", "")).lower()
