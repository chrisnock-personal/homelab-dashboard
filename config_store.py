"""Config store: non-secret settings kept in one small SQLite file (config.db, mode 0600).

The .env file stays the first-run default and the fallback. On start, any of the keys below that
are in .env but not yet in the database are copied in. The original .env is never changed.
A value in the database wins over .env. If the database cannot be opened or read, the dashboard
uses .env alone and reports the problem; it does not stop.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

import history_cap

log = logging.getLogger(__name__)

MEMORY = ":memory:"  # tests use this: a fresh in-memory database
DEFAULT_FILENAME = "config.db"

# Settings that move into the database. Secret tokens stay in .env until the secrets work (issue 52).
STORED_KEYS: tuple[str, ...] = (
    "PVE_HOST", "PVE_NODE", "PVE_TOKEN_ID", "PVE_VERIFY_SSL", "PVE_CA_FILE", "PVE_EXTRA_HOSTS",
    "STORAGE_WARN_PCT", "STORAGE_BAD_PCT", "STORAGE_SILENT", "MEMORY_WARN_PCT", "CERT_CHANGED_NOTICE", "CERT_SILENT",
    "PODMAN_HOSTS", "IMAGE_UPDATE_CHECK", "VM_MEMORY_HOSTS", "BACKUP_WARN_DAYS", "BACKUP_BAD_DAYS", "BACKUP_SKIP_VMS",
    "CERT_WARN_DAYS", "CERT_BAD_DAYS", "ALLOWED_HOSTS", "HA_URL", "HA_CALENDARS",
    "CLEANUP_OLD_DAYS", "CLEANUP_KEEP", "CLEANUP_THROWAWAY", "CLEANUP_PRUNE_NOTE", "LIBVIRT_HOST",
    "INTERNET_CHECK_TARGETS", "PLEX_URL", "NZBGET_URL", "NZBGET_USERNAME", "SONARR_URL", "RADARR_URL", "BINDERY_URL", "NTFY_URL", "NTFY_TOPIC",
    "PIHOLE_HOSTS", "PIHOLE_CA_FILE", "LINUX_MACHINES", "LINUX_WAKE_MACS", "LINUX_VM_LINKS",
    "MORNING_SUMMARY", "MORNING_SUMMARY_TIME", "MORNING_SUMMARY_TZ",
    "JELLYFIN_URL", "QBITTORRENT_URL", "QBITTORRENT_USERNAME", "CALIBRE_URL", "CALIBRE_USERNAME", "MUSICASSISTANT_URL",
    "SPEEDTEST_TRACKER_URL", "SPEED_PLAN_DOWN_MBPS", "SPEED_PLAN_UP_MBPS", "CONTAINER_HISTORY_CAP_MB",
    "ACTIVITY_LOG_CAP_MB",
    "HISTORY_CAP_MB", "SETTINGS_HISTORY_CAP_MB",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT NOT NULL,
    source TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
"""

# Shown on the page. Details go to the log only, so no path or database text reaches the browser.
PUBLIC_ERROR = "Settings database could not be read. Settings come from .env only. Check the server log."


class ConfigStoreError(Exception):
    """The database could not be opened or read. The message is safe to show."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_private_file(path: Path) -> None:
    if path.exists():
        if not path.is_file():
            raise OSError("the settings database path is not a file")
        os.chmod(path, 0o600)
        return
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)


class ConfigStore:
    def __init__(self, path: str | Path = MEMORY):
        self.path = str(path)
        self._lock = threading.Lock()
        try:
            if self.path != MEMORY:
                _ensure_private_file(Path(self.path))
            self._db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
            self._db.executescript(SCHEMA)
            self._db.commit()
        except (OSError, sqlite3.Error) as exc:
            log.warning("config database %s could not be opened: %s", self.path, exc)
            raise ConfigStoreError(PUBLIC_ERROR) from exc

    def values(self) -> dict[str, str]:
        try:
            with self._lock:
                rows = self._db.execute("SELECT key, value FROM settings").fetchall()
        except sqlite3.Error as exc:
            log.warning("config database %s could not be read: %s", self.path, exc)
            raise ConfigStoreError(PUBLIC_ERROR) from exc
        return {key: value for key, value in rows}

    def set(self, key: str, value: str, source: str, changed_by: str) -> None:
        """Write one value and add a history row, in one transaction."""
        if key not in STORED_KEYS:
            raise ValueError(f"{key} is not a stored setting")
        try:
            with self._lock, self._db:
                row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
                now = _now()
                self._db.execute(
                    "INSERT INTO settings (key, value, source, updated_by, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, source = excluded.source, "
                    "updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                    (key, value, source, changed_by, now),
                )
                self._db.execute(
                    "INSERT INTO history (key, old_value, new_value, source, changed_by, changed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (key, row[0] if row else None, value, source, changed_by, now),
                )
        except sqlite3.Error as exc:
            log.warning("config database %s could not be written: %s", self.path, exc)
            raise ConfigStoreError(PUBLIC_ERROR) from exc

    def history_bytes(self) -> int:
        """The size the settings history cap measures: the summed size of its rows (same expression as prune_history)."""
        try:
            with self._lock:
                return int(self._db.execute(
                    "SELECT COALESCE(SUM(length(COALESCE(key, '')) + length(COALESCE(old_value, '')) + length(COALESCE(new_value, ''))"
                    " + length(COALESCE(changed_by, '')) + length(COALESCE(changed_at, '')) + length(COALESCE(source, '')) + 16), 0)"
                    " FROM history").fetchone()[0])
        except sqlite3.Error as exc:
            log.warning("config database %s history could not be measured: %s", self.path, exc)
            return 0

    def prune_history(self, max_bytes: int) -> int:
        """Settings change history (#195): once it is over max_bytes, the oldest changes go first. 0 is no limit.
        Nothing else removes these rows. Returns how many were removed."""
        try:
            return history_cap.enforce(
                self._db, self._lock, "history", "rowid",
                "length(COALESCE(key, '')) + length(COALESCE(old_value, '')) + length(COALESCE(new_value, ''))"
                " + length(COALESCE(changed_by, '')) + length(COALESCE(changed_at, '')) + length(COALESCE(source, '')) + 16",
                "0", max_bytes)
        except sqlite3.Error as exc:
            log.warning("config database %s history could not be pruned: %s", self.path, exc)
            return 0

    def rows(self) -> dict[str, dict[str, str]]:
        """Stored values with where each came from: {key: {value, source, updated_by, updated_at}}."""
        try:
            with self._lock:
                rows = self._db.execute("SELECT key, value, source, updated_by, updated_at FROM settings").fetchall()
        except sqlite3.Error as exc:
            log.warning("config database %s could not be read: %s", self.path, exc)
            raise ConfigStoreError(PUBLIC_ERROR) from exc
        return {key: {"value": v, "source": s, "updated_by": u, "updated_at": t} for key, v, s, u, t in rows}

    def reset(self, key: str, changed_by: str, env_value: str) -> None:
        """Remove the stored value so the .env value applies again. The history keeps what was there."""
        if key not in STORED_KEYS:
            raise ValueError(f"{key} is not a stored setting")
        try:
            with self._lock, self._db:
                row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
                self._db.execute("DELETE FROM settings WHERE key = ?", (key,))
                self._db.execute(
                    "INSERT INTO history (key, old_value, new_value, source, changed_by, changed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (key, row[0] if row else None, env_value, ".env", changed_by, _now()),
                )
        except sqlite3.Error as exc:
            log.warning("config database %s could not be written: %s", self.path, exc)
            raise ConfigStoreError(PUBLIC_ERROR) from exc

    def migrate(self, env: Mapping[str, str], keys: tuple[str, ...] = STORED_KEYS) -> list[str]:
        """Copy values from .env that the database does not have yet. The database value always wins."""
        existing = self.values()
        moved = []
        for key in keys:
            value = (env.get(key) or "").strip()
            if value and key not in existing:
                self.set(key, value, source=".env", changed_by="migration")
                moved.append(key)
        return moved

    def close(self) -> None:
        with self._lock:
            self._db.close()


def apply_store(env: dict[str, str], path: str | Path) -> str:
    """Copy .env values into the database (first run), then put the stored values over env.

    Returns "" when all is well, or the public error text. On error env is left as it was."""
    try:
        store = ConfigStore(path)
    except ConfigStoreError as exc:
        return str(exc)
    try:
        store.migrate(env)
        stored = store.values()
    except ConfigStoreError as exc:
        return str(exc)
    finally:
        store.close()
    for key in STORED_KEYS:
        if key in stored:
            env[key] = stored[key]
    return ""


def default_path(env: Mapping[str, str], base_dir: Path) -> str:
    """CONFIG_DB overrides the location; the default is config.db next to app.py."""
    return (env.get("CONFIG_DB") or "").strip() or str(base_dir / DEFAULT_FILENAME)
