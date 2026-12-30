"""Write-only secrets: the Proxmox token secret and the Home Assistant token.

Values live in secrets.db (mode 0600, next to app.py, git-ignored). The API never returns a value: it says only
whether one is set and who changed it last. Saving replaces the old value and keeps no copy.
With a key (see secret_crypto.py) values are encrypted at rest; without one they are stored as they are.
Neither protects against someone who owns the host or controls the app.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional

import pihole
import secret_crypto
from config_store import MEMORY, _ensure_private_file

log = logging.getLogger(__name__)

DEFAULT_FILENAME = "secrets.db"
SECRET_KEYS = {
    "PVE_TOKEN_SECRET": ("Proxmox token secret", "Only the secret. Needs PVEAuditor; add VM.PowerMgmt only if VM actions stay on"),
    "HA_TOKEN": ("Home Assistant token", "A long-lived access token from your Home Assistant profile"),
    "PLEX_TOKEN": ("Plex token", "The X-Plex-Token from Plex's web app. Never shown again after saving"),
    "JELLYFIN_API_KEY": ("Jellyfin API key", "Dashboard > API Keys in Jellyfin. It has admin rights"),
    "QBITTORRENT_PASSWORD": ("qBittorrent password", "The Web UI password. This login has full control of qBittorrent"),
    "CALIBRE_PASSWORD": ("Calibre password", "Only if the Content server asks for one. Use a read-only user"),
    "MUSICASSISTANT_TOKEN": ("Music Assistant token", "A long-lived token, best from a limited user. It lasts a year"),
    "NZBGET_PASSWORD": ("NZBGet password", "The password of the NZBGet user above"),
    "SONARR_API_KEY": ("Sonarr API key", "Settings > General > Security in Sonarr"),
    "RADARR_API_KEY": ("Radarr API key", "Settings > General > Security in Radarr"),
    "BINDERY_API_KEY": ("Bindery API key", "Settings > General in Bindery. It can control Bindery; the card only reads"),
    "NTFY_TOKEN": ("ntfy access token", "Only for a protected ntfy topic. Leave unset for a public one"),
    "SPEEDTEST_TRACKER_TOKEN": ("Speedtest Tracker API token", "Create it under your user in Speedtest Tracker (Admin > API tokens). It only needs to read results"),
    "GITHUB_TOKEN": ("GitHub read-only token", "A fine-grained token with read-only access: Pull requests and Metadata, nothing else. Write-only: never shown again"),
    "DASHBOARD_READ_TOKEN": ("Read-only dashboard token", "For lab scripts: opens GET /api/vms only, nothing else. 24 characters or more. Write-only: never shown again"),
}
# Card secrets: set on the Settings tab. Changing the address beside one needs the secret entered again.
CARD_SECRET_KEYS = ("PLEX_TOKEN", "NZBGET_PASSWORD", "SONARR_API_KEY", "RADARR_API_KEY", "BINDERY_API_KEY", "NTFY_TOKEN",
                    "JELLYFIN_API_KEY", "QBITTORRENT_PASSWORD", "CALIBRE_PASSWORD", "MUSICASSISTANT_TOKEN", "SPEEDTEST_TRACKER_TOKEN")
CARD_URL_SECRETS = {
    "PLEX_URL": "PLEX_TOKEN", "NZBGET_URL": "NZBGET_PASSWORD", "SONARR_URL": "SONARR_API_KEY",
    "RADARR_URL": "RADARR_API_KEY", "BINDERY_URL": "BINDERY_API_KEY", "NTFY_URL": "NTFY_TOKEN",
    "JELLYFIN_URL": "JELLYFIN_API_KEY", "QBITTORRENT_URL": "QBITTORRENT_PASSWORD",
    "CALIBRE_URL": "CALIBRE_PASSWORD", "MUSICASSISTANT_URL": "MUSICASSISTANT_TOKEN",
    "SPEEDTEST_TRACKER_URL": "SPEEDTEST_TRACKER_TOKEN",
}
# Per-host Proxmox tokens (PVE_EXTRA_HOSTS) use the key PVE_TOKEN_SECRET:<host name>.
HOST_KEY_PREFIX = "PVE_TOKEN_SECRET:"
HOST_KEY_RE = re.compile(r"PVE_TOKEN_SECRET:[a-z0-9][a-z0-9-]{0,31}")
# Per-host Pi-hole tokens (PIHOLE_HOSTS) use the key PIHOLE_TOKEN:<host name>, read as PIHOLE_TOKEN_<NAME> from .env.
PIHOLE_KEY_PREFIX = "PIHOLE_TOKEN:"
PIHOLE_KEY_RE = re.compile(r"PIHOLE_TOKEN:[a-z0-9][a-z0-9-]{0,31}")
# Proxmox and Home Assistant tokens are bound to the address they were entered for, as the card tokens are.
# Changing the address drops the stored token until it is entered again; a .env token only works with the .env address.
ADDRESS_SECRETS = {"PVE_TOKEN_SECRET": "PVE_HOST", "HA_TOKEN": "HA_URL"}
ADDRESS_FOR_CONFIG = {"PVE_HOST": "PVE_TOKEN_SECRET", "HA_URL": "HA_TOKEN"}
# Printable ASCII without spaces, 8 to 512 characters. Real tokens are UUIDs or JWT-like strings.
SECRET_RE = re.compile(r"[\x21-\x7e]{8,512}")

PUBLIC_ERROR = "The secrets store could not be read. Tokens come from .env only. Check the server log."

SCHEMA = """
CREATE TABLE IF NOT EXISTS secrets (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS card_bindings (
    key TEXT PRIMARY KEY,
    address TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS secret_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    action TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
"""


class SecretStoreError(Exception):
    """The store could not be opened, read or written. The message is safe to show."""


def check_secret(text: str) -> str:
    if not SECRET_RE.fullmatch(text):
        raise ValueError("Paste the token as it is shown, with no spaces or line breaks (8 to 512 characters)")
    return text


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SecretStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._lock = threading.Lock()
        try:
            if self.path != MEMORY:
                _ensure_private_file(Path(self.path))
            self._db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
            self._db.executescript(SCHEMA)
            if "encrypted" not in {row[1] for row in self._db.execute("PRAGMA table_info(secrets)")}:
                self._db.execute("ALTER TABLE secrets ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0")
            self._db.commit()
            self._key = secret_crypto.load_key(os.environ)
            self._open_encrypted()
        except secret_crypto.KeyFileError as exc:
            log.warning("secrets database %s: %s", self.path, exc)
            raise SecretStoreError(f"{exc} Tokens come from .env only, and nothing can be saved.") from exc
        except (OSError, sqlite3.Error) as exc:
            log.warning("secrets database %s could not be opened: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc

    def _open_encrypted(self) -> None:
        """Check the key opens every encrypted row, then encrypt any row still in clear. Nothing is
        changed when the key is missing or wrong."""
        rows = self._db.execute("SELECT key, value FROM secrets WHERE encrypted = 1").fetchall()
        if self._key is None:
            if rows:
                raise secret_crypto.KeyFileError("The saved tokens are encrypted and no secrets key is set.")
            return
        for name, stored in rows:
            secret_crypto.decrypt(self._key, name, stored)
        if not self._db.execute("SELECT 1 FROM secrets WHERE encrypted = 0").fetchone():
            return
        self._db.execute("PRAGMA secure_delete = ON")  # overwrite the old text, do not just free it
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            for name, value in self._db.execute("SELECT key, value FROM secrets WHERE encrypted = 0").fetchall():
                self._db.execute("UPDATE secrets SET value = ?, encrypted = 1 WHERE key = ?",
                                 (secret_crypto.encrypt(self._key, name, value), name))
        self._db.execute("VACUUM")

    @property
    def encrypted(self) -> bool:
        return self._key is not None

    def known_before(self, key: str) -> bool:
        """Whether this secret is saved now or was ever saved or removed."""
        try:
            with self._lock:
                return self._db.execute(
                    "SELECT 1 FROM secrets WHERE key = ? UNION SELECT 1 FROM secret_history WHERE key = ?",
                    (key, key)).fetchone() is not None
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be read: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc

    def _check_key(self, key: str) -> None:
        if key not in SECRET_KEYS and not HOST_KEY_RE.fullmatch(key) and not PIHOLE_KEY_RE.fullmatch(key):
            raise KeyError(key)

    def value(self, key: str) -> str:
        """The stored value, for the server only. Never send this to a browser or write it to a log."""
        self._check_key(key)
        try:
            with self._lock:
                row = self._db.execute("SELECT value, encrypted FROM secrets WHERE key = ?", (key,)).fetchone()
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be read: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc
        if not row:
            return ""
        if not row[1]:
            return row[0]
        try:
            if self._key is None:  # encrypted by another process since this one opened the store
                raise secret_crypto.KeyFileError("No secrets key is set.")
            return secret_crypto.decrypt(self._key, key, row[0])
        except secret_crypto.KeyFileError as exc:
            log.warning("secrets database %s: %s", self.path, exc)
            raise SecretStoreError(PUBLIC_ERROR) from exc

    def status(self) -> dict[str, dict[str, str]]:
        """Which secrets are stored, and who changed them last. No values."""
        try:
            with self._lock:
                rows = self._db.execute("SELECT key, updated_by, updated_at FROM secrets").fetchall()
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be read: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc
        return {key: {"updated_by": by, "updated_at": at} for key, by, at in rows}

    def bound_address(self, key: str) -> Optional[str]:
        """The address this stored secret was entered for, or None if it was never recorded."""
        self._check_key(key)
        try:
            with self._lock:
                row = self._db.execute("SELECT address FROM card_bindings WHERE key = ?", (key,)).fetchone()
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be read: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc
        return row[0] if row else None

    def bind(self, key: str, address: str) -> None:
        """Record the address a stored secret belongs to, without changing its value."""
        self._check_key(key)
        try:
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO card_bindings (key, address) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET address = excluded.address",
                    (key, address),
                )
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be written: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc

    def set(self, key: str, value: str, changed_by: str, address: Optional[str] = None) -> None:
        """Save a value. With address, the value is bound to that address and used only while the card points at it."""
        self._check_key(key)
        try:
            with self._lock, self._db:
                now = _now()
                stored = secret_crypto.encrypt(self._key, key, value) if self._key else value
                self._db.execute(
                    "INSERT INTO secrets (key, value, updated_by, updated_at, encrypted) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by, "
                    "updated_at = excluded.updated_at, encrypted = excluded.encrypted",
                    (key, stored, changed_by, now, int(bool(self._key))),
                )
                if address is not None:
                    self._db.execute(
                        "INSERT INTO card_bindings (key, address) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET address = excluded.address",
                        (key, address),
                    )
                self._db.execute(
                    "INSERT INTO secret_history (key, action, changed_by, changed_at) VALUES (?, 'saved', ?, ?)",
                    (key, changed_by, now),
                )
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be written: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc

    def delete(self, key: str, changed_by: str) -> None:
        self._check_key(key)
        try:
            with self._lock, self._db:
                self._db.execute("DELETE FROM secrets WHERE key = ?", (key,))
                self._db.execute("DELETE FROM card_bindings WHERE key = ?", (key,))
                self._db.execute(
                    "INSERT INTO secret_history (key, action, changed_by, changed_at) VALUES (?, 'removed', ?, ?)",
                    (key, changed_by, _now()),
                )
        except sqlite3.Error as exc:
            log.warning("secrets database %s could not be written: %s", self.path, type(exc).__name__)
            raise SecretStoreError(PUBLIC_ERROR) from exc

    def close(self) -> None:
        with self._lock:
            self._db.close()


def is_bound_token(key: str) -> bool:
    """Tokens whose use depends on an address: PVE_TOKEN_SECRET, HA_TOKEN and one per PVE_EXTRA_HOSTS host."""
    return key in ADDRESS_SECRETS or bool(HOST_KEY_RE.fullmatch(key))


def host_addresses(raw: str) -> dict[str, str]:
    """name -> address from PVE_EXTRA_HOSTS (name|address|node|tokenid, comma separated). Malformed entries are skipped."""
    out: dict[str, str] = {}
    for entry in raw.split(","):
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) == 4 and all(parts):
            out[parts[0]] = parts[1].rstrip("/")
    return out


def address_for(key: str, env: Mapping[str, str]) -> str:
    """The address a bound token belongs to, read from the given settings."""
    if key in ADDRESS_SECRETS:
        return (env.get(ADDRESS_SECRETS[key]) or "").strip().rstrip("/")
    return host_addresses(env.get("PVE_EXTRA_HOSTS", "")).get(key[len(HOST_KEY_PREFIX):], "")


def bound_token_keys(env: Mapping[str, str]) -> list[str]:
    return list(ADDRESS_SECRETS) + [HOST_KEY_PREFIX + name for name in host_addresses(env.get("PVE_EXTRA_HOSTS", ""))]


def bind_tokens(env: dict[str, str], env_file: Mapping[str, str], store: "SecretStore") -> None:
    """Set each address-bound token in env: the saved one when it was entered for the current address, else the
    .env one when the current address is the .env address, else empty. A saved token with no recorded address
    (saved before this rule) is bound to the current address once, so an upgrade keeps it working."""
    for key in bound_token_keys(env):
        var = env_name(key)
        addr = address_for(key, env)
        env_addr = address_for(key, env_file)
        stored = store.value(key)
        if stored:
            bound = store.bound_address(key)
            if not bound and addr:
                store.bind(key, addr)
                bound = addr
            if bound and bound == addr:
                env[var] = stored
                continue
        if addr and addr == env_addr:  # .env works at its own address only
            env[var] = (env_file.get(var) or "").strip()
        elif var in env:
            env[var] = ""


def apply_secrets(env: dict[str, str], path: str | Path, env_file: Optional[Mapping[str, str]] = None) -> str:
    """Put stored secrets over the .env values. env_file is the .env values alone (before the settings database).
    Returns "" when all is well, or the public error text."""
    snapshot = dict(env) if env_file is None else env_file
    try:
        store = SecretStore(path)
    except SecretStoreError as exc:
        _env_bound_tokens_only(env, snapshot)
        return str(exc)
    try:
        import_env_tokens(env, snapshot, store)
        for key in store.status():
            if not is_known_key(key) or is_bound_token(key):
                continue
            stored = store.value(key)
            if stored:
                env[env_name(key)] = stored
        bind_tokens(env, snapshot, store)
    except SecretStoreError as exc:
        _env_bound_tokens_only(env, snapshot)
        return str(exc)
    finally:
        store.close()
    return ""


def _env_bound_tokens_only(env: dict[str, str], env_file: Mapping[str, str]) -> None:
    """The store cannot be read: address-bound tokens keep only their .env value, and only at the .env address."""
    for key in bound_token_keys(env):
        var = env_name(key)
        addr = address_for(key, env)
        if addr and addr == address_for(key, env_file):
            env[var] = (env_file.get(var) or "").strip()
        elif var in env:
            env[var] = ""


IMPORTED_BY = "imported from .env"


def import_env_tokens(env: Mapping[str, str], env_file: Mapping[str, str], store: "SecretStore") -> None:
    """With encryption on, copy each .env token into the store once, bound to its address. A token is taken
    only when the address in use is the .env one, and never for a name that was saved or removed before.
    The .env file is not edited."""
    if not store.encrypted:
        return
    wanted: list[tuple[str, str]] = []  # (key, address)
    for key in bound_token_keys(env_file):
        address = address_for(key, env_file)
        if address and address == address_for(key, env):
            wanted.append((key, address))
    for url_key, key in CARD_URL_SECRETS.items():
        address = (env_file.get(url_key) or "").strip().rstrip("/")
        if address and address == (env.get(url_key) or "").strip().rstrip("/"):
            wanted.append((key, address))
    hosts = dict(pihole.host_entries(env.get("PIHOLE_HOSTS", "")))
    for name, address in pihole.host_entries(env_file.get("PIHOLE_HOSTS", "")):
        address = address.strip().rstrip("/")
        if address and address == hosts.get(name, "").strip().rstrip("/"):
            wanted.append((pihole_key(name), address))
    for key, address in wanted:
        value = (env_file.get(env_name(key)) or "").strip()
        if value and is_known_key(key) and SECRET_RE.fullmatch(value) and not store.known_before(key):
            store.set(key, value, changed_by=IMPORTED_BY, address=address)


def is_known_key(key: str) -> bool:
    return key in SECRET_KEYS or bool(HOST_KEY_RE.fullmatch(key)) or bool(PIHOLE_KEY_RE.fullmatch(key))


def is_pihole_key(key: str) -> bool:
    return bool(PIHOLE_KEY_RE.fullmatch(key))


def pihole_key(name: str) -> str:
    return PIHOLE_KEY_PREFIX + name


def host_key(name: str) -> str:
    return HOST_KEY_PREFIX + name


def env_name(key: str) -> str:
    """The .env name a stored secret overrides: PVE_TOKEN_SECRET:lab-b becomes PVE_TOKEN_SECRET_LAB_B."""
    if key.startswith(HOST_KEY_PREFIX):
        return "PVE_TOKEN_SECRET_" + key[len(HOST_KEY_PREFIX):].upper().replace("-", "_")
    if key.startswith(PIHOLE_KEY_PREFIX):
        return "PIHOLE_TOKEN_" + key[len(PIHOLE_KEY_PREFIX):].upper().replace("-", "_")
    return key


def default_path(env: Mapping[str, str], base_dir: Path) -> str:
    """SECRETS_DB overrides the location; the default is secrets.db next to app.py."""
    return (env.get("SECRETS_DB") or "").strip() or str(base_dir / DEFAULT_FILENAME)
