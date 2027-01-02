"""Homelab dashboard API.

Reads a Proxmox VE node (host status, VMs, disks, storage) and runs Podman
commands on remote hosts over SSH. The only write actions are VM power
actions and container start/stop/restart. There is no sign-in: anyone who
can reach the port can use them, so run this on a trusted network only.
It also serves and edits the bookmarks (see bookmarks.py), and checks in the
background whether they answer.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import quote, urlencode, urlsplit

import httpx
from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers

import bookmarks
from bookmarks import (
    MAX_BACKUP_BYTES,
    MAX_BOOKMARKS_BYTES,
    MAX_ICON_BYTES,
    BookmarksError,
    BookmarkStore,
    StatusChecker,
    StoreError,
    load_bookmarks,
    parse_json,
    status_key,
    suggest_address,
)
import backups
import certificates
import local_ca
import backup_archive
import pihole
import ntfy
from alert_history import AlertHistory, KEEP_DAYS as ALERT_KEEP_DAYS, summary as alert_summary
from changes import ChangeStore, ChangeWatcher, KEEP_DAYS as CHANGES_KEEP_DAYS, from_alerts as change_lines, summary as changes_summary
import nzbget
import speedtracker
import github
import arr
import bindery
import image_updates
import updates
import plex
import media
import history_cap
import service_history
import container_history
import internet_outages
import causes
import cleanup
from container_cache import ContainerCache, change_inputs
import config_fields
import linux_machines
import host_report
import morning
import wake
import config_store
import diskforecast
import smart_health
import drive_alerts
import history
import secrets_store
import job_logs
import jobs
import restore_tests
from activity_log import ActionLog, ActivityError, RETENTION_DAYS as ACTIVITY_KEEP_DAYS, VIEW_LIMIT as ACTIVITY_VIEW_LIMIT, day_epoch
from container_cpu import CpuMeter, parse_cpu_time, parse_uptime
from chores import ChoreStore, monday_of, parse_day, total_by_person
from events import EventStore, expand, month_grid, parse_month
from people import (
    PeopleError, PeopleStore, SetupCode, SignInGuard, Sessions, PIN_RE, SESSION_DAYS,
)
from outside_calendar import (
    CALENDAR_RE,
    MAX_HA_CALENDARS,
    OutsideCalendars,
    format_calendars,
    parse_calendars,
)
from smarthome import (
    POWER_WAIT_SECONDS,
    SETTLE_SECONDS,
    HomeAssistant,
    HomeAssistantError,
    SmartHomeError,
    StateCache,
    check_action,
    home_view,
    item_view,
    load_home,
)

log = logging.getLogger("homelab-dashboard")

BASE_DIR = Path(__file__).resolve().parent
# Where the data files (people, bookmarks, history databases) are kept. Tests set HOMELAB_DATA_DIR to a temporary folder (#201).
DATA_DIR = Path(os.environ.get("HOMELAB_DATA_DIR") or BASE_DIR).resolve()
STATIC_DIR = BASE_DIR / "static"
SYSTEM_ENV_FILE = Path("/opt/homelab-dashboard/.env")
BOOKMARKS_FILE = DATA_DIR / "bookmarks.json"
PEOPLE_FILE = DATA_DIR / "people.json"
CHORES_FILE = DATA_DIR / "chores.json"
EVENTS_FILE = DATA_DIR / "events.json"
ACTIVITY_FILE = DATA_DIR / "activity.jsonl"
ALERT_HISTORY_FILE = DATA_DIR / "alert_history.jsonl"
MORNING_FILE = DATA_DIR / "morning_summary.json"  # last day sent and the log; not committed
SERVICE_HISTORY_FILE = DATA_DIR / "service-history.db"  # numbers only, for the Services trend lines (#144)
INTERNET_OUTAGES_FILE = DATA_DIR / "internet-outages.db"  # times of outages only, for the Services card (#167)
CONTAINER_MEMORY_FILE = DATA_DIR / "container-memory.db"  # memory of app containers over time, for the Containers chart (#196)
CHANGES_FILE = DATA_DIR / "changes.json"
CHANGES_INTERVAL = 120.0  # seconds between change checks
SESSION_COOKIE = "homelab_session"

# Every /api/ route needs a signed-in person unless it is listed here (issue #118). The list is short and is
# exactly the routes that were open before: the sign-in itself, the pickers, and the home, family, bookmark,
# smart home, Services and media cards. Their writes are still checked in each handler. A new route is protected
# by default. tests/test_route_sign_in.py fails if a route becomes public without being listed there.
# #218: the whole dashboard needs a signed-in person. Only the sign-in and first-run setup, and the names and colours
# the sign-in screen shows (/api/people/public), are open.
PUBLIC_API = re.compile(r"^/api/(session|setup)(/|$)|^/api/people/public$")
# FastAPI's API reference pages list every route, so they need a signed-in person too (issue #128).
API_REFERENCE = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
SMARTHOME_FILE = DATA_DIR / "smarthome.json"
BACKUP_JOBS_FILE = DATA_DIR / "backup_jobs.json"
JOB_STATUS_FILE = DATA_DIR / "job-status.json"
RESTORE_TESTS_FILE = DATA_DIR / "restore_tests.json"  # restore tests recorded on the Backups tab (#133 step 3)
JOB_LOGS_DIR = DATA_DIR / "job-logs"  # logs the lab scripts save for jobs without a source (#219)

CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HOST_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SSH_TARGET_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+$")
NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

HOST_QUERY_TIMEOUT = 8.0  # seconds, per container host, for the whole query
UPDATES_CACHE_SECONDS = 300.0  # the Proxmox host's update list is read at most this often (#26)
CLEANUP_LIBVIRT_TIMEOUT = 15.0  # seconds, for the whole libvirt read (several virsh calls)
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
BACKUP_CACHE_SECONDS = 60.0  # a finished answer is reused this long; logs already read are kept
GIB = 1024**3
MB = 1024**2

HINT_SYS_AUDIT = "The token needs Sys.Audit on the node (for example the PVEAuditor role on /nodes/<node>)"
# Real stop times (#277): Proxmox task history for a VM, podman's exit time for a container. Read for admins only.
LIFECYCLE_TASKS = {"qmstart", "qmstop", "qmshutdown", "qmreboot"}
STOP_TASKS = {"qmstop", "qmshutdown"}  # a shutdown can finish minutes after the dashboard logged it
STOP_CACHE_SECONDS = 300  # the 10 s refresh must not poll Proxmox task history every time
STOP_MATCH_SECONDS = 15 * 60  # a dashboard stop this close before the real stop time is the same stop
STOP_LEEWAY_SECONDS = 60  # clock differences between the dashboard and Proxmox

def podman_epoch(value: Any) -> Optional[float]:
    """Podman's ExitedAt: an epoch number or an ISO time. None when absent, zero or the year 1 placeholder (not stopped)."""
    try:
        if isinstance(value, (int, float)):
            when = float(value)
        elif isinstance(value, str) and value:
            when = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return when if when > 946684800 else None  # before 2000 means "never"

HINT_LXC = "To list LXC containers the token needs VM.Audit on /vms (the PVEAuditor role there)"
HINT_DATASTORE = (
    "The token needs Datastore.Audit on /storage. Only storage it can audit is listed. See the README"
)
HINT_VM = "The token needs VM power permissions (for example VM.PowerMgmt on the VM)"
VM_MEM_CMD = "cat /proc/meminfo"
VM_MEM_TIMEOUT = 5.0  # seconds, per VM, for the memory read over SSH
VM_MEM_MAX_AGE = 3600  # seconds; an older saved reading is dropped, not shown
VM_MEM_ID_RE = re.compile(r"^[1-9][0-9]{0,8}$")


@dataclass(frozen=True)
class PveHost:
    """A Proxmox host besides the main one (PVE_EXTRA_HOSTS). Its token secret comes from PVE_TOKEN_SECRET_<NAME>."""
    name: str
    host: str
    node: str
    token_id: str
    token_secret: str = ""


DEFAULT_PVE_HOST = "default"
PVE_HOST_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


@dataclass
class Settings:
    pve_host: str = ""
    pve_node: str = "pve"
    pve_token_id: str = ""
    pve_token_secret: str = ""
    pve_verify_ssl: bool = True
    pve_ca_file: str = ""
    extra_pve_hosts: tuple[PveHost, ...] = ()
    podman_hosts: dict[str, str] = field(default_factory=dict)
    vm_memory_hosts: dict[int, str] = field(default_factory=dict)
    backup_warn_days: float = 2.0
    backup_bad_days: float = 7.0
    backup_skip_vms: frozenset[tuple[Optional[str], int]] = frozenset()  # (host or None for main, VM ID)
    cert_warn_days: float = 30.0
    cert_bad_days: float = 7.0
    storage_warn_pct: float = 90.0
    storage_bad_pct: float = 95.0
    memory_warn_pct: float = 90.0
    storage_silent: frozenset[str] = frozenset()
    cert_changed_notice: str = "all"  # all, unexpected or off
    cert_silent: frozenset[str] = frozenset()
    allowed_hosts: frozenset[str] = frozenset()
    read_token: str = ""  # read-only token for lab scripts: GET /api/vms only (#108). Never returned by any API.
    ha_url: str = ""
    ha_token: str = ""
    ha_calendars: tuple[tuple[str, str], ...] = ()  # (calendar entity, person id), from HA_CALENDARS (#29)
    cleanup_days: int = 30
    cleanup_keep: frozenset[str] = frozenset()
    cleanup_throwaway: frozenset[str] = frozenset()
    cleanup_prune_note: str = ""
    libvirt_host: str = ""  # ssh target, for example deploy@192.0.2.12; empty hides the nested VMs
    config_store_error: str = ""  # set when config.db could not be read; settings then come from .env

    @property
    def pve_configured(self) -> bool:
        return bool(self.pve_host and self.pve_token_id and self.pve_token_secret)

    @property
    def ha_configured(self) -> bool:
        return bool(self.ha_url and self.ha_token)


class SshError(Exception):
    def __init__(self, message: str, timed_out: bool = False):
        super().__init__(message)
        self.timed_out = timed_out


def _plan_speed(text: str) -> Optional[float]:
    """An optional plan speed in Mbit/s from .env or Settings. Anything not a positive number counts as not set."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= 100000 else None


def _find_env_file(env: dict[str, str]) -> Optional[Path]:
    for candidate in (env.get("HOMELAB_ENV_FILE"), BASE_DIR / ".env", SYSTEM_ENV_FILE):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def parse_pve_hosts(raw: str, env: dict[str, str]) -> tuple[PveHost, ...]:
    """PVE_EXTRA_HOSTS: name|https://address:8006|node|tokenid, comma separated. Bad entries are skipped and logged.
    The token secret for each host is read from PVE_TOKEN_SECRET_<NAME>, never from this list."""
    out: list[PveHost] = []
    seen: set[str] = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) != 4 or not all(parts):
            log.warning("PVE_EXTRA_HOSTS entry skipped: expected name|address|node|tokenid")
            continue
        name, address, node, token_id = parts
        if not PVE_HOST_NAME_RE.match(name) or name == DEFAULT_PVE_HOST or name in seen:
            log.warning("PVE_EXTRA_HOSTS entry skipped: bad or repeated name")
            continue
        if not address.startswith("https://"):
            log.warning("PVE_EXTRA_HOSTS entry %s skipped: address must start with https://", name)
            continue
        seen.add(name)
        secret = env.get("PVE_TOKEN_SECRET_" + name.upper().replace("-", "_"), "").strip()
        out.append(PveHost(name=name, host=address.rstrip("/"), node=node, token_id=token_id, token_secret=secret))
    return tuple(out)


def parse_podman_hosts(raw: str) -> dict[str, str]:
    hosts: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            log.warning("Skipping PODMAN_HOSTS entry without a name")
            continue
        name, target = (part.strip() for part in item.split(":", 1))
        if not HOST_NAME_RE.match(name) or not SSH_TARGET_RE.match(target):
            log.warning("Skipping invalid PODMAN_HOSTS entry named %r", name)
            continue
        hosts[name] = target
    return hosts


def parse_vm_memory_hosts(raw: str, known_hosts: dict[str, str]) -> dict[int, str]:
    """VM_MEMORY_HOSTS: comma-separated vmid:host-name pairs. The host name must be one of PODMAN_HOSTS,
    so the memory is read over that host's SSH entry. Linking is explicit: never matched by name."""
    links: dict[int, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            log.warning("Skipping VM_MEMORY_HOSTS entry without a VM ID")
            continue
        vmid, host = (part.strip() for part in item.split(":", 1))
        if not VM_MEM_ID_RE.match(vmid) or host not in known_hosts:
            log.warning("Skipping invalid VM_MEMORY_HOSTS entry for VM %r", vmid)
            continue
        links[int(vmid)] = host
    return links


def parse_meminfo(text: Optional[str]) -> Optional[tuple[float, float]]:
    """Returns (used, total) in bytes from /proc/meminfo, where used = MemTotal - MemAvailable,
    the figure the VM itself counts as in use (file cache is not counted). None if either line is missing."""
    values: dict[str, int] = {}
    for line in (text or "").splitlines():
        m = re.match(r"^(MemTotal|MemAvailable):\s+(\d+)\s*kB", line)
        if m:
            values[m.group(1)] = int(m.group(2)) * 1024
    if "MemTotal" not in values or "MemAvailable" not in values or values["MemTotal"] <= 0:
        return None
    total = float(values["MemTotal"])
    used = max(0.0, total - float(values["MemAvailable"]))
    return used, total


def parse_backup_days(warn: str, bad: str) -> tuple[float, float]:
    """BACKUP_WARN_DAYS and BACKUP_BAD_DAYS. If either makes no sense, both go back to 2 and 7."""
    try:
        days = float(warn or 2), float(bad or 7)
    except ValueError:
        days = 0.0, 0.0
    if 0 < days[0] <= days[1] <= 3650:
        return days
    log.warning("BACKUP_WARN_DAYS and BACKUP_BAD_DAYS must be days above 0, warning first; using 2 and 7")
    return 2.0, 7.0


def parse_threshold_pct(raw: str, default: float) -> float:
    """A whole percentage from 1 to 100; anything else gives the default."""
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    return value if 1 <= value <= 100 else default


def parse_names(raw: str) -> frozenset[str]:
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def parse_cert_notice(raw: str) -> str:
    value = raw.strip().lower()
    return value if value in ("all", "unexpected", "off") else "all"


def parse_cert_days(warn: str, bad: str) -> tuple[float, float]:
    """CERT_WARN_DAYS and CERT_BAD_DAYS. If either makes no sense, both go back to 30 and 7."""
    try:
        days = float(warn or 30), float(bad or 7)
    except ValueError:
        days = 0.0, 0.0
    if 0 < days[1] <= days[0] <= 3650:
        return days
    log.warning("CERT_WARN_DAYS and CERT_BAD_DAYS must be days above 0, the warning the larger; using 30 and 7")
    return 30.0, 7.0


def parse_backup_skip(raw: str) -> frozenset[tuple[Optional[str], int]]:
    """BACKUP_SKIP_VMS: VM IDs, or host:VM ID for a PVE_EXTRA_HOSTS host. A bare ID is on the main host."""
    out: set[tuple[Optional[str], int]] = set()
    bad = False
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        m = config_fields.BACKUP_SKIP_RE.match(part)
        if not m:
            bad = True
            continue
        host = m.group(1)
        out.add((None if host in (None, DEFAULT_PVE_HOST) else host, int(m.group(2))))
    if bad:
        log.warning("Skipping BACKUP_SKIP_VMS entries that are not VM IDs")
    return frozenset(out)


def parse_cleanup_days(raw: str) -> int:
    """CLEANUP_OLD_DAYS: how many days old before a clean-up candidate is flagged. Default 30."""
    if not raw:
        return 30
    try:
        days = int(raw)
    except ValueError:
        days = 0
    if 1 <= days <= 3650:
        return days
    log.warning("CLEANUP_OLD_DAYS must be a whole number of days from 1 to 3650; using 30")
    return 30


def parse_name_list(raw: str) -> frozenset[str]:
    """Comma-separated names. Blanks are dropped; names are kept as written."""
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def read_env(environ: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The settings as text: the process environment with .env filled in, or the dict passed in (tests)."""
    if environ is not None:
        return dict(environ)
    env = dict(os.environ)
    env_file = _find_env_file(env)
    if env_file:
        for key, value in _read_env_file(env_file).items():
            env.setdefault(key, value)
    return env


def load_settings(environ: Optional[dict[str, str]] = None) -> Settings:
    """Read settings from the environment. Pass a dict (tests) to skip the .env file and the settings database."""
    if environ is not None:
        return settings_from_env(dict(environ))
    env = read_env()
    env_file = dict(env)  # the .env values alone, before the settings database overrides them
    store_error = config_store.apply_store(env, config_store.default_path(env, BASE_DIR))
    secrets_store.apply_secrets(env, secrets_store.default_path(env, BASE_DIR), env_file)
    return settings_from_env(env, store_error)


def settings_from_env(env: dict[str, str], store_error: str = "") -> Settings:
    """Build Settings from text values: the environment, .env and the settings database, already merged."""
    node = env.get("PVE_NODE", "pve").strip() or "pve"
    podman_hosts = parse_podman_hosts(env.get("PODMAN_HOSTS", ""))
    extra_pve_hosts = parse_pve_hosts(env.get("PVE_EXTRA_HOSTS", ""), env)
    warn_days, bad_days = parse_backup_days(env.get("BACKUP_WARN_DAYS", "").strip(), env.get("BACKUP_BAD_DAYS", "").strip())
    cert_warn, cert_bad = parse_cert_days(env.get("CERT_WARN_DAYS", "").strip(), env.get("CERT_BAD_DAYS", "").strip())
    storage_warn = parse_threshold_pct(env.get("STORAGE_WARN_PCT", "").strip(), 90.0)
    storage_bad = parse_threshold_pct(env.get("STORAGE_BAD_PCT", "").strip(), 95.0)
    return Settings(
        pve_host=env.get("PVE_HOST", "").strip().rstrip("/"),
        pve_node=node,
        pve_token_id=env.get("PVE_TOKEN_ID", "").strip(),
        pve_token_secret=env.get("PVE_TOKEN_SECRET", "").strip(),
        pve_verify_ssl=env.get("PVE_VERIFY_SSL", "true").strip().lower() in ("1", "true", "yes", "on"),
        pve_ca_file=env.get("PVE_CA_FILE", "").strip(),
        extra_pve_hosts=extra_pve_hosts,
        podman_hosts=podman_hosts,
        vm_memory_hosts=parse_vm_memory_hosts(env.get("VM_MEMORY_HOSTS", ""), podman_hosts),
        backup_warn_days=warn_days,
        backup_bad_days=bad_days,
        backup_skip_vms=parse_backup_skip(env.get("BACKUP_SKIP_VMS", "")),
        cert_warn_days=cert_warn,
        cert_bad_days=cert_bad,
        storage_warn_pct=storage_warn,
        storage_bad_pct=storage_bad if storage_bad > storage_warn else 95.0,
        memory_warn_pct=parse_threshold_pct(env.get("MEMORY_WARN_PCT", "").strip(), 90.0),
        storage_silent=parse_names(env.get("STORAGE_SILENT", "")),
        cert_changed_notice=parse_cert_notice(env.get("CERT_CHANGED_NOTICE", "")),
        cert_silent=parse_names(env.get("CERT_SILENT", "")),
        allowed_hosts=frozenset(
            name.strip().lower().rstrip(".") for name in env.get("ALLOWED_HOSTS", "").split(",") if name.strip()
        ),
        read_token=env.get("DASHBOARD_READ_TOKEN", "").strip(),
        ha_url=env.get("HA_URL", "").strip().rstrip("/"),
        ha_token=env.get("HA_TOKEN", "").strip(),
        ha_calendars=parse_calendars(env.get("HA_CALENDARS", "")),
        cleanup_days=parse_cleanup_days(env.get("CLEANUP_OLD_DAYS", "").strip()),
        cleanup_keep=parse_name_list(env.get("CLEANUP_KEEP", "")),
        cleanup_throwaway=parse_name_list(env.get("CLEANUP_THROWAWAY", "")),
        cleanup_prune_note=env.get("CLEANUP_PRUNE_NOTE", "").strip()[:300],
        libvirt_host=env.get("LIBVIRT_HOST", "").strip(),
        config_store_error=store_error,
    )


def validate_container_name(container_name: str) -> None:
    # The first character must be a letter or digit, so podman never reads the name as an option.
    if not CONTAINER_NAME_RE.match(container_name):
        raise HTTPException(status_code=400, detail="Invalid container name")


def parse_pct(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        return round(float(str(val).strip().rstrip("%")), 1)
    except ValueError:
        return 0.0


def _older(row: dict[str, Any], seconds: float) -> dict[str, Any]:
    """A kept backup answer, with its ages moved on by the time since it was read."""
    return {**row, **{k: round(row[k] + seconds) for k in ("age", "failed_age") if row[k] is not None}}


def _int_or_none(val: Any) -> Optional[int]:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _first_line(text: Optional[str]) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _run_ssh(target: str, command: str, timeout: float, merge_stderr: bool = False) -> str:
    """Run one command on a remote host. The error says the cause and the fix; the log has the full output."""
    kwargs: dict[str, Any] = {"text": True, "timeout": timeout}
    kwargs["stderr"] = subprocess.STDOUT if merge_stderr else subprocess.PIPE
    try:
        return subprocess.check_output(["ssh", *SSH_OPTS, target, command], **kwargs)
    except subprocess.TimeoutExpired:
        log.warning("SSH to %s: no answer within %s s", target, int(timeout))
        raise SshError(causes.SLOW_HOST.text, timed_out=True)
    except subprocess.CalledProcessError as exc:
        text = exc.output if merge_stderr else exc.stderr
        log.warning("SSH to %s ended with code %s: %s", target, exc.returncode, causes.ssh_detail(text))
        cause = causes.ssh_cause(exc.returncode, text)
        own_words = _first_line(text).rstrip(".") or f"exit code {exc.returncode}"
        raise SshError(cause.text or f"The host reported a problem: {own_words}", timed_out=cause.code == "timeout")
    except OSError:
        raise SshError(causes.NO_SSH_CLIENT.text)


def _run_ssh_capped(target: str, command: str, timeout: float, limit: int) -> str:
    """Like _run_ssh, but reads at most `limit` bytes: a reply that is too large is cut off, not held in memory."""
    try:
        proc = subprocess.Popen(["ssh", *SSH_OPTS, target, command], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        raise SshError(causes.NO_SSH_CLIENT.text)
    expired: list[bool] = []

    def expire() -> None:
        expired.append(True)
        proc.kill()

    timer = threading.Timer(timeout, expire)
    timer.start()
    try:
        data = proc.stdout.read(limit + 1)
        too_big = len(data) > limit
        if too_big:
            proc.kill()
    finally:
        timer.cancel()
    err = proc.stderr.read().decode("utf-8", "replace")
    proc.wait()
    if too_big:
        raise linux_machines.ReportError("the report is too large")
    if expired:
        log.warning("SSH to %s: no answer within %s s", target, int(timeout))
        raise SshError(causes.SLOW_HOST.text, timed_out=True)
    if proc.returncode != 0:
        log.warning("SSH to %s ended with code %s: %s", target, proc.returncode, causes.ssh_detail(err))
        cause = causes.ssh_cause(proc.returncode, err)
        own_words = _first_line(err).rstrip(".") or f"exit code {proc.returncode}"
        raise SshError(cause.text or f"The host reported a problem: {own_words}", timed_out=cause.code == "timeout")
    return data.decode("utf-8", "replace")


def proxmox_reason(r: httpx.Response) -> str:
    """The reason Proxmox gave for an error reply, for the log only. Serial numbers are hidden and the text is short."""
    message: Any = None
    try:
        body = r.json()
        message = body.get("message") if isinstance(body, dict) else None
    except ValueError:
        message = None
    text = str(message or r.reason_phrase or "no reason given")
    text = re.sub(r"(?i)(serial[\w ]*?[:=]\s*)\S+", r"\1[hidden]", text)
    return text[:200]


BOOT_USES = ("BIOS boot", "EFI")


def main_use(disk: dict[str, Any], partitions: list[dict[str, Any]]) -> tuple[Optional[str], list[str]]:
    """The main use of a disk and its boot partitions, from Proxmox's own "used" labels. With no partitions, the
    disk's own label is the main use. Otherwise the largest non-boot partition's label is; boot partitions are
    listed apart. Nothing is guessed: no usable label gives None."""
    if not partitions:
        return (disk.get("used") or None), []
    boots = [str(p.get("used")) for p in partitions if p.get("used") in BOOT_USES]
    others = [p for p in partitions if p.get("used") and p.get("used") not in BOOT_USES]
    if not others:
        return (disk.get("used") or None), boots
    biggest = max(others, key=lambda p: p.get("size") if isinstance(p.get("size"), (int, float)) else 0)
    return str(biggest["used"]), boots


def normalize_disk(d: dict[str, Any], partitions: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    size = d.get("size")
    wear = d.get("wearout")
    use, boots = main_use(d, partitions or [])
    return {
        "device": d.get("devpath") or None,
        "model": d.get("model") or None,
        "type": d.get("type") or None,
        "size_gb": round(size / GIB, 1) if isinstance(size, (int, float)) and size > 0 else None,
        "used": d.get("used") or None,
        "main_use": use,
        "boot_partitions": boots,
        "health": d.get("health") or None,
        "wear": wear if isinstance(wear, (int, float)) and not isinstance(wear, bool) else None,
        "serial": d.get("serial") or None,
    }


def _is_ip_text(text: str) -> bool:
    """True for an IP address, which must never appear in the morning message."""
    import ipaddress
    try:
        ipaddress.ip_address(str(text).strip("[]"))
        return True
    except ValueError:
        return False


def normalize_storage(s: dict[str, Any]) -> Optional[dict[str, Any]]:
    total = s.get("total")
    used = s.get("used")
    if not s.get("storage"):
        return None
    has_total = isinstance(total, (int, float)) and total > 0
    return {
        "storage": str(s["storage"]),
        "type": s.get("type") or None,
        "content": s.get("content") or None,
        "active": bool(s.get("active")),
        "shared": bool(s.get("shared")),  # Proxmox's "shared" flag: the same pool on more than one host (#356)
        "total_gb": round(total / GIB, 1) if has_total else None,
        "used_gb": round(used / GIB, 1) if isinstance(used, (int, float)) and has_total else None,
        "used_pct": round(used / total * 100, 1) if isinstance(used, (int, float)) and has_total else None,
    }


def normalize_ports(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    ports = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        host_port = _int_or_none(p.get("host_port"))
        if host_port is None:
            continue
        protocol = str(p.get("protocol") or "tcp").lower()
        ports.append(
            {
                "host_port": host_port,
                "container_port": _int_or_none(p.get("container_port")),
                "protocol": protocol if protocol in ("tcp", "udp") else "tcp",
            }
        )
    return ports


def parse_podman_output(out: str, host_ip: str, source: str, meter: CpuMeter) -> list[dict[str, Any]]:
    ps_raw, _, rest = out.partition("---STATS---")
    stats_raw, _, uptime_raw = rest.partition("---UPTIME---")
    items = json.loads(ps_raw.strip() or "[]")
    stats_items = json.loads(stats_raw.strip() or "[]")
    stats_map: dict[str, dict[str, Any]] = {}
    for s in stats_items:
        cid = str(s.get("id") or s.get("ID") or "")[:12]
        cname = s.get("name") or s.get("Name") or ""
        if cid:
            stats_map[cid] = s
        if cname:
            stats_map[cname] = s
    containers = []
    totals: dict[str, float] = {}
    for c in items:
        names = c.get("Names") or []
        cid = str(c.get("Id") or c.get("ID") or "")[:12]
        cname = names[0] if names else cid
        st = stats_map.get(cid) or stats_map.get(cname) or {}
        status = c.get("State") or c.get("Status") or "unknown"
        # The total starts again at 0 when a container does, so the start time is part of the key.
        key = f"{cid or cname} {c.get('StartedAt') or ''}"
        total = parse_cpu_time(st.get("cpu_time"))
        if status == "running" and total is not None:
            totals[key] = total
        containers.append(
            {
                "_key": key,
                "host_ip": host_ip,
                "id": cid,
                "name": cname,
                "image": c.get("Image") or "",
                "status": status,
                "ports": normalize_ports(c.get("Ports")),
                "cpu": None if status == "running" else 0.0,  # None: not measured yet
                "mem_pct": parse_pct(st.get("mem_percent") or st.get("MemPerc")),
                "mem_usage": st.get("mem_usage") or st.get("MemUsage") or "",
                "exited_at": podman_epoch(c.get("ExitedAt")) if status != "running" else None,
                "auto_remove": bool(c.get("AutoRemove")),  # started with --rm: a throwaway, kept out of the change log (#139)
            }
        )
    measured = meter.update(source, parse_uptime(uptime_raw), totals)
    for container in containers:
        key = container.pop("_key")
        if key in measured:
            container["cpu"] = measured[key]
    return containers


PODMAN_LIST_CMD = (
    "podman ps -a --format json || exit; "  # without this a host with no Podman looks healthy and empty
    "echo '---STATS---'; "
    "podman stats --no-stream --format json 2>/dev/null || echo '[]'; "
    "echo '---UPTIME---'; cat /proc/uptime 2>/dev/null || true"
)


# Sampler: the containers with the time each one started (a restart changes it), then the totals (#224).
PODMAN_SAMPLE_CMD = (
    "podman ps -a --format json || exit; "
    "echo '---STATS---'; "
    "podman stats --no-stream --format json 2>/dev/null || echo '[]'"
)


def query_container_host(name: str, target: str, run_ssh: Callable[..., str], meter: CpuMeter) -> dict[str, Any]:
    host_ip = target.split("@", 1)[1] if "@" in target else target
    result: dict[str, Any] = {"host": name, "host_ip": host_ip, "ok": False, "error": None, "containers": []}
    try:
        out = run_ssh(target, PODMAN_LIST_CMD, HOST_QUERY_TIMEOUT)
        result["containers"] = [dict(c, host=name) for c in parse_podman_output(out, host_ip, target, meter)]
        result["ok"] = True
    except SshError as exc:
        result["error"] = str(exc)
    except ValueError:
        result["error"] = causes.BAD_PODMAN_OUTPUT.text
    except Exception:  # never let one host break the page
        log.exception("Unexpected error while querying container host %s", name)
        result["error"] = causes.UNKNOWN.text
    return result


def _split_host(value: str) -> Optional[tuple[str, Optional[int]]]:
    """(name, port) from a Host header or the part of an Origin after "://". None if it is not a plain host."""
    try:
        parts = urlsplit(f"//{value}")
        if parts.netloc != value or "@" in value or not parts.hostname:
            return None
        return parts.hostname.rstrip("."), parts.port
    except ValueError:
        return None


def host_allowed(host: str, allowed_hosts: frozenset[str]) -> bool:
    """An address in numbers cannot be faked by a web site; a name can point anywhere, so it must be listed."""
    parts = _split_host(host)
    if parts is None:
        return False
    try:
        ipaddress.ip_address(parts[0])
        return True
    except ValueError:
        return parts[0] == "localhost" or parts[0] in allowed_hosts


def from_this_site(host: str, origin: Optional[str], fetch_site: Optional[str]) -> bool:
    """False if a browser says that another web site sent the request. Scripts such as curl send neither header."""
    if fetch_site is not None and fetch_site not in ("same-origin", "none"):
        return False
    if origin is None:
        return True
    scheme, _, rest = origin.partition("://")
    ours, theirs = _split_host(host), _split_host(rest)
    if scheme not in ("http", "https") or ours is None or theirs is None or ours[0] != theirs[0]:
        return False
    # nginx's $host has no port, so without one only the standard ports count as this site.
    return (theirs[1] or {"http": 80, "https": 443}[scheme]) in ((ours[1],) if ours[1] else (80, 443))


class SiteGuard:
    """Refuses unknown host names on every request, and changes that come from another web site."""

    def __init__(self, app: Any, allowed_hosts: frozenset[str]):
        self.app, self.allowed_hosts = app, allowed_hosts

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            host = headers.get("host", "")
            problem = None
            if not host_allowed(host, self.allowed_hosts):
                problem = "This dashboard does not know the name in the address bar. Open it by IP address, or add the name to ALLOWED_HOSTS in .env and restart (see the README)."
            elif scope["method"] not in ("GET", "HEAD", "OPTIONS") and not from_this_site(
                host, headers.get("origin"), headers.get("sec-fetch-site")
            ):
                problem = "Refused: this request came from another web site. If you did use the dashboard's own page, check that the proxy passes on the Host header (see the README)."
            if problem:
                await JSONResponse({"detail": problem}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def read_limited(request: Request, limit: int) -> bytes:
    """The request body. Stops reading as soon as it is over the limit."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            size = f"{limit // MB} MB" if limit >= MB else f"{limit // 1024} KB"
            raise StoreError(413, f"Too large: the limit is {size}.")
    return bytes(body)


async def read_json(request: Request, limit: int) -> dict[str, Any]:
    try:
        data = parse_json(await read_limited(request, limit))
    except BookmarksError as exc:
        raise StoreError(400, f"Nothing was changed. The request {exc}.")
    if not isinstance(data, dict):
        raise StoreError(400, "Nothing was changed. The request must be one { } object.")
    return data


def create_app(
    settings: Optional[Settings] = None,
    *,
    ssh_runner: Optional[Callable[..., str]] = None,
    wake_sender: Optional[wake.Sender] = None,
    pve_transport: Optional[httpx.BaseTransport] = None,
    bookmarks_file: Path = BOOKMARKS_FILE,
    people_file: Path = PEOPLE_FILE,
    chores_file: Path = CHORES_FILE,
    events_file: Path = EVENTS_FILE,
    activity_file: Path = ACTIVITY_FILE,
    alert_history_file: Path = ALERT_HISTORY_FILE,
    service_history_file: Path = SERVICE_HISTORY_FILE,
    internet_outages_file: Path = INTERNET_OUTAGES_FILE,
    container_memory_file: Path = CONTAINER_MEMORY_FILE,
    changes_file: Path = CHANGES_FILE,
    status_checker: Optional[StatusChecker] = None,
    certificate_checker: Optional[certificates.CertificateChecker] = None,
    smarthome_file: Path = SMARTHOME_FILE,
    host_report_dir: Path | None = None,
    jobs_file: Path = BACKUP_JOBS_FILE,
    job_status_file: Path = JOB_STATUS_FILE,
    job_logs_dir: Path = JOB_LOGS_DIR,
    restore_tests_file: Path = RESTORE_TESTS_FILE,
    ha_transport: Optional[httpx.AsyncBaseTransport] = None,
    secrets_file: Optional[str] = None,
    pihole_transport: Optional[httpx.AsyncBaseTransport] = None,
    ntfy_transport: Optional[httpx.AsyncBaseTransport] = None,
    morning_file: Path = MORNING_FILE,
    morning_clock: Optional[Callable[[], datetime]] = None,
    morning_tick_s: float = 60.0,
    nzbget_transport: Optional[httpx.AsyncBaseTransport] = None,
    speedtracker_transport: Optional[httpx.AsyncBaseTransport] = None,
    github_transport: Optional[httpx.AsyncBaseTransport] = None,
    arr_transport: Optional[httpx.AsyncBaseTransport] = None,
    bindery_transport: Optional[httpx.AsyncBaseTransport] = None,
    plex_transport: Optional[httpx.AsyncBaseTransport] = None,
    media_transports: Optional[dict[str, httpx.AsyncBaseTransport]] = None,
) -> FastAPI:
    explicit = settings is not None
    base_env: dict[str, str] = {}  # the .env and process values, before the settings database overrides them
    if explicit:
        db_path = config_store.default_path(os.environ, BASE_DIR)
        secrets_path = secrets_file or secrets_store.default_path(os.environ, BASE_DIR)
    else:
        base_env = read_env()
        env = dict(base_env)
        store_error = config_store.apply_store(env, config_store.default_path(env, BASE_DIR))
        secrets_path = secrets_file or secrets_store.default_path(base_env, BASE_DIR)
        secrets_store.apply_secrets(env, secrets_path, base_env)  # logged there; if unreadable, the .env tokens stay
        settings = settings_from_env(env, store_error)
        db_path = config_store.default_path(base_env, BASE_DIR)
    try:
        settings_db: Optional[config_store.ConfigStore] = config_store.ConfigStore(db_path)
    except config_store.ConfigStoreError:
        settings_db = None  # already reported in settings.config_store_error when it came from .env
    try:
        secret_store: Optional[secrets_store.SecretStore] = secrets_store.SecretStore(secrets_path)
        secrets_error = ""
    except secrets_store.SecretStoreError as exc:
        secrets_error = str(exc)
        secret_store = None  # the status endpoint says so; tokens keep their .env values
    run_ssh = ssh_runner or _run_ssh
    store = BookmarkStore(bookmarks_file)
    ha_client = HomeAssistant(settings.ha_url, settings.ha_token, ha_transport) if settings.ha_configured else None
    ha_cache = StateCache(ha_client) if ha_client else None
    outside = OutsideCalendars(lambda: (ha_client, settings.ha_calendars))

    def addresses_to_check() -> set[str]:
        view = load_bookmarks(bookmarks_file)
        items = [link for group in view["groups"] for link in group["links"]] + view["services"]
        return {key for key in map(status_key, items) if key}

    card_readers: dict[str, tuple[Any, Any]] = {}

    def reader_for(name: str, config: Any, make: Callable[[], Any]) -> Any:
        """Card readers keep their last good figures, so one is rebuilt only when its settings change."""
        cached = card_readers.get(name)
        if cached is None or cached[0] != config:
            cached = (config, make())
            card_readers[name] = cached
        return cached[1]

    card_url_of = {secret: url for url, secret in secrets_store.CARD_URL_SECRETS.items()}

    def norm_address(text: str) -> str:
        return (text or "").strip().rstrip("/")

    def effective_env() -> dict[str, str]:
        """.env, then saved settings. No secrets."""
        env = dict(read_env())
        for key, row in (stored_rows() or {}).items():
            env[key] = row["value"]
        return env

    def stored_card_secret(key: str) -> tuple[str, str]:
        """The saved token and the address it was entered for. ("", "") when none or the store is unreadable."""
        if secret_store is None:
            return "", ""
        try:
            return secret_store.value(key) or "", secret_store.bound_address(key) or ""
        except secrets_store.SecretStoreError:
            return "", ""

    def raw_card_secret(key: str) -> bool:
        """Whether a token is set for this card, saved or in .env. The value is not returned."""
        return bool(stored_card_secret(key)[0] or (read_env().get(key) or "").strip())

    def card_env() -> dict[str, str]:
        """.env, then saved settings, then card secrets. A card secret is used only with the address it was
        entered for; a .env secret only with the .env address. Read on each request, so a save applies at once."""
        env = effective_env()
        env_file = read_env()
        for secret_key in secrets_store.CARD_SECRET_KEYS:
            url_key = card_url_of[secret_key]
            address = norm_address(env.get(url_key, ""))
            stored, bound = stored_card_secret(secret_key)
            if stored and bound and bound == address:
                env[secret_key] = stored
            elif address and address == norm_address(env_file.get(url_key, "")):
                env[secret_key] = (env_file.get(secret_key) or "").strip()
            else:
                env[secret_key] = ""
        # Pi-hole tokens, one per host: used only with the address they were entered for, as the card tokens are.
        env_hosts = dict(pihole.host_entries(env_file.get("PIHOLE_HOSTS", "")))
        for name, address in pihole.host_entries(env.get("PIHOLE_HOSTS", "")):
            key = secrets_store.pihole_key(name)
            var = secrets_store.env_name(key)
            stored, bound = stored_card_secret(key)
            if stored and bound and bound == norm_address(address):
                env[var] = stored
            elif norm_address(address) and norm_address(address) == norm_address(env_hosts.get(name, "")):
                env[var] = (env_file.get(var) or "").strip()
            else:
                env[var] = ""
        return env

    def alerts_now() -> ntfy.Notifier:
        env = card_env()
        config = (env.get("NTFY_URL", ""), env.get("NTFY_TOPIC", ""), env.get("NTFY_TOKEN", ""))
        return reader_for("ntfy", config, lambda: ntfy.from_env(env, ntfy_transport))

    alert_log = AlertHistory(alert_history_file)
    trend_log = service_history.ServiceHistory(service_history_file)
    outage_log = internet_outages.OutageLog(internet_outages_file)
    memory_log = container_history.ContainerMemoryHistory(container_memory_file)
    outage_monitor: dict = {}  # the monitor for the current addresses, rebuilt when they change

    async def send_alert(address: str, state: str) -> None:
        alerts = alerts_now()
        if not alerts.configured:
            return
        sent, reason = await alerts.alert(address, state)
        # The history shows the bookmark's name; the address is only the fallback.
        view = load_bookmarks(bookmarks_file)
        names = {status_key(link): link["name"] for group in view["groups"] for link in group["links"] if status_key(link)}
        alert_log.record(names.get(address, address), state, sent, reason)  # never raises: the checks go on

    change_store = ChangeStore(changes_file)

    def collect_changes() -> dict[str, Any]:
        """One read of VMs, containers and backups for the change log (#21). A source that cannot be read is marked so."""
        pve_names = [DEFAULT_PVE_HOST] + [h.name for h in settings.extra_pve_hosts]
        try:
            vm_rows = list_vms()  # also records which Proxmox hosts could not be read
            qemu_bad = {e["host"] for e in last_host_errors}
            lxc_bad = qemu_bad | {e["host"] for e in last_lxc_errors}  # a failed host list also hides its LXC list
        except HTTPException:  # Proxmox is not set up or cannot be reached: every Proxmox source is unreadable
            vm_rows, qemu_bad, lxc_bad = [], set(pve_names), set(pve_names)
        # QEMU VMs and LXC containers are separate sources: a token that cannot list LXC containers
        # must not hide VM stops on the same host.
        sources = {}
        for name in pve_names:
            sources[f"pve:{name}"] = name not in qemu_bad
            sources[f"lxc:{name}"] = name not in lxc_bad
        # A host counts as unreadable only after two failed reads in a row; --rm throwaways are left out (#139).
        containers, host_sources = change_inputs(container_cache.read(settings.podman_hosts, wait_all=True)["hosts"])
        sources.update(host_sources)
        try:
            backup_rows = [{"host": b["host"], "vmid": b["vmid"], "state": b["state"],
                            "failed": b.get("failed_age") is not None}
                           for b in list_backups()["items"]]
        except HTTPException:
            backup_rows = None  # the backup list could not be read this time: keep the last known
        # Finished VM power tasks (start, stop, reboot) from each Proxmox host that answered for VMs (#21). Read only.
        # A host that cannot answer adds nothing this time; if none answers, the task list is treated as unread.
        task_rows: list[dict[str, Any]] = []
        tasks_read = False
        for name in pve_names:
            if name in qemu_bad:
                continue
            try:
                task_rows.extend(pve_call("GET", "/nodes/{node}/tasks?source=all&limit=200", HINT_SYS_AUDIT, host=name) or [])
                tasks_read = True
            except HTTPException:
                log.info("task list not read from one Proxmox host this time")
        return {"vms": vm_rows, "containers": containers, "backups": backup_rows, "sources": sources,
                "tasks": task_rows if tasks_read else None}

    change_watcher = ChangeWatcher(change_store, collect_changes, interval=CHANGES_INTERVAL, gap_seconds=3 * CHANGES_INTERVAL)

    checker = status_checker or StatusChecker(addresses_to_check, on_change=send_alert)

    def certificates_to_check() -> list[tuple[str, str]]:
        view = load_bookmarks(bookmarks_file)
        links = [link for group in view["groups"] for link in group["links"]]
        proxmox = [("Proxmox", settings.pve_host)] if settings.pve_configured else []
        return proxmox + [(link["name"], link["url"]) for link in links if status_key(link)]

    certs = certificate_checker or certificates.CertificateChecker(
        certificates_to_check, bookmarks_file.with_name("certificates.json"))
    local_ca_file = bookmarks_file.with_name(local_ca.FILE_NAME)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        tasks = [asyncio.create_task(job.run()) for job in (checker, certs, change_watcher)]
        tasks.append(asyncio.create_task(history_sampler()))
        tasks.append(asyncio.create_task(internet_sampler()))
        tasks.append(asyncio.create_task(container_history_sampler()))
        tasks.append(asyncio.create_task(morning_job()))
        tasks.append(asyncio.create_task(drive_watch()))
        yield
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Homelab Control API", version="2.2.0", lifespan=lifespan)

    @app.exception_handler(StoreError)
    async def store_error(_: Request, exc: StoreError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(PeopleError)
    async def people_error(_: Request, exc: PeopleError):
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    people = PeopleStore(people_file)
    app.state.people = people  # tests sign in through this store (tests/conftest.py sign_in_admin)
    app.state.send_alert = send_alert  # tests drive the alert path without waiting for the checker
    app.state.change_watcher = change_watcher  # tests take one change check without waiting
    sessions = Sessions(Path(people_file).with_name("sessions.json"))
    guard = SignInGuard()
    try:
        needs_setup = not people.has_admin()
    except PeopleError as exc:
        log.error("%s", exc.message)
        needs_setup = False  # never create an admin over a file that could not be read
    setup = SetupCode() if needs_setup else None
    if setup is not None:
        log.warning(
            "No admin yet. To set one up, enter this one-time setup code on the dashboard: %s "
            "(valid until the first admin is made or the server restarts).",
            setup.code,
        )

    def signed_in(request: Request) -> Optional[dict[str, Any]]:
        person_id = sessions.lookup(request.cookies.get(SESSION_COOKIE))
        if not person_id:
            return None
        person = people.get(person_id)
        if person is None:
            sessions.drop_person(person_id)
        return person

    def require_admin(request: Request) -> dict[str, Any]:
        """Every Settings, People, bookmark-save, backup and icon-upload request goes through here."""
        person = signed_in(request)
        if person is None:
            raise PeopleError(401, "Sign in as an admin to change settings.")
        if not person["admin"]:
            raise PeopleError(403, "Only admins can change settings and people.")
        return person

    def setup_open() -> bool:
        """True only while the one-time code is still usable and no admin exists (an admin may be added while running)."""
        return setup is not None and setup.code is not None and not people.has_admin()

    def set_session(response: JSONResponse, token: str, stay: bool = False, secure: bool = False) -> JSONResponse:
        """"Stay logged in" keeps the cookie past the browser session (and the sign-in past a restart); otherwise the cookie ends with the browser. Secure is set only when the request came over HTTPS, so plain LAN HTTP keeps working."""
        kwargs = {"max_age": SESSION_DAYS * 86400} if stay else {}
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", path="/", secure=secure, **kwargs)
        return response

    # Enforced here, on the server, for every /api/ route not in PUBLIC_API (issues #108 and #118).
    # The page only shows the sign-in prompt. Writes that need an admin are checked in their handlers.

    # The read-only token opens exactly one read: GET /api/vms. A token shorter than 24 characters is refused at start.
    read_token = settings.read_token if len(settings.read_token) >= 24 else ""
    if settings.read_token and not read_token:
        log.error("DASHBOARD_READ_TOKEN is too short (24 characters or more) and is not used")

    def current_read_token() -> str:
        """The saved read-only token (Settings, write-only), else the .env one. Read on each request, so a save applies at once."""
        saved = stored_card_secret("DASHBOARD_READ_TOKEN")[0] or settings.read_token
        return saved if len(saved) >= 24 else ""

    def read_token_ok(request: Request) -> bool:
        token = current_read_token()
        header = request.headers.get("authorization", "")
        return bool(token) and request.method == "GET" and request.url.path == "/api/vms" \
            and header.startswith("Bearer ") and hmac.compare_digest(header[7:].strip().encode(), token.encode())

    @app.middleware("http")
    async def require_sign_in(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and not PUBLIC_API.match(path) and signed_in(request) is None and not read_token_ok(request):
            return JSONResponse({"detail": "Sign in to see this."}, status_code=401)
        if path in API_REFERENCE and signed_in(request) is None:
            return JSONResponse({"detail": "Sign in to see this."}, status_code=401)
        response = await call_next(request)
        token = request.cookies.get(SESSION_COOKIE)
        if token and sessions.renew(token):  # a kept sign-in gets its days again on use (#218)
            response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", path="/", secure=request.url.scheme == "https", max_age=SESSION_DAYS * 86400)
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # setdefault: a route that already sets its own header (for example the host report's CSP) keeps it.
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        return response
    # Added last so it is the outermost: a request from another web site is refused (403) before any sign-in check.
    app.add_middleware(SiteGuard, allowed_hosts=settings.allowed_hosts)

    def pve_verify() -> Any:
        """Read on every call, so a corrected certificate file needs no restart."""
        if not settings.pve_verify_ssl or not settings.pve_ca_file:
            return settings.pve_verify_ssl
        try:
            context = ssl.create_default_context(cafile=settings.pve_ca_file)
        except (OSError, ValueError) as exc:
            log.warning("PVE_CA_FILE could not be used (%s)", causes.describe(exc))
            raise HTTPException(status_code=503, detail="The file in PVE_CA_FILE could not be read as a certificate. Check that it exists, that the dashboard's user can read it, and that it is a PEM file")
        # Proxmox's own CA has no key usage field, which newer Python versions refuse in strict mode.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context

    def pve_target(host: Optional[str]) -> PveHost:
        """The main Proxmox host (host None or "default") or one from PVE_EXTRA_HOSTS. Unknown names are 404."""
        if host in (None, "", DEFAULT_PVE_HOST):
            return PveHost(DEFAULT_PVE_HOST, settings.pve_host, settings.pve_node, settings.pve_token_id, settings.pve_token_secret)
        for item in settings.extra_pve_hosts:
            if item.name == host:
                return item
        raise HTTPException(status_code=404, detail="No Proxmox host with that name (see PVE_EXTRA_HOSTS)")

    def pve_call(method: str, path: str, hint: str, host: Optional[str] = None) -> Any:
        target = pve_target(host)
        if not (target.host and target.token_id and target.token_secret):
            raise HTTPException(status_code=503, detail="Proxmox is not configured (see .env.example)")
        headers = {"Authorization": f"PVEAPIToken={target.token_id}={target.token_secret}"}
        node_path = quote(target.node, safe="")
        try:
            with httpx.Client(
                base_url=target.host,
                headers=headers,
                verify=pve_verify(),
                timeout=10.0,
                transport=pve_transport,
            ) as client:
                r = client.request(method, f"/api2/json{path.replace('{node}', node_path)}")
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            log.warning("Proxmox request failed (%s %s): %s", method, path, causes.describe(exc))
            cause = causes.http_cause(exc, causes.PROXMOX)
            detail = cause.text
            if method == "POST" and isinstance(exc, httpx.ReadTimeout):
                detail = "Proxmox did not answer in time. The action may still have gone through, so check the VM before you try again"
            raise HTTPException(status_code=504 if cause.code == "timeout" else 502, detail=detail)
        if r.status_code >= 300:
            log.warning("Proxmox answered HTTP %s (%s %s): %s", r.status_code, method, path, proxmox_reason(r))
        if r.status_code == 401:
            # Sent on as 403: a 401 from this server means that nobody is signed in to the dashboard.
            raise HTTPException(status_code=403, detail=causes.token_refused(causes.PROXMOX).text)
        if r.status_code == 403:
            raise HTTPException(status_code=403, detail=f"Proxmox accepted the token, but it lacks a permission. {hint}")
        if r.status_code >= 400 and method == "POST":
            raise HTTPException(status_code=502, detail=f"Proxmox did not carry out the action (HTTP {r.status_code}). Look in the task log in Proxmox for the reason")
        if r.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"Proxmox reported a fault (HTTP {r.status_code}). Check that PVE_NODE is the exact node name, then look in the Proxmox log")
        try:
            return r.json()["data"]
        except (ValueError, KeyError, TypeError):
            raise HTTPException(status_code=502, detail=causes.unexpected_reply(causes.PROXMOX).text)

    def target_for(host_name: str) -> str:
        target = settings.podman_hosts.get(host_name)
        if not target:
            raise HTTPException(status_code=404, detail=f"Unknown host: {host_name}")
        return target

    def reload_settings() -> None:
        """Rebuild Settings after a save or a reset: .env values, then the database on top."""
        nonlocal settings
        rows = stored_rows() or {}
        env = dict(base_env)
        for key, row in rows.items():
            env[key] = row["value"]
        for key in stored_secret_keys():
            stored = stored_secret(key)
            if stored and not secrets_store.is_bound_token(key):
                env[secrets_store.env_name(key)] = stored
        if secret_store is not None:
            try:
                secrets_store.bind_tokens(env, base_env, secret_store)
            except secrets_store.SecretStoreError:
                for key in secrets_store.bound_token_keys(env):  # unreadable store: no address-bound token is used
                    env[secrets_store.env_name(key)] = ""
        settings = settings_from_env(env, "")

    def stored_secret_keys() -> list[str]:
        if secret_store is None:
            return []
        try:
            return [key for key in secret_store.status() if secrets_store.is_known_key(key)]
        except secrets_store.SecretStoreError:
            return []

    def stored_secret(key: str) -> str:
        if secret_store is None:
            return ""
        try:
            return secret_store.value(key)
        except secrets_store.SecretStoreError:
            return ""

    def stored_rows() -> Optional[dict[str, dict[str, str]]]:
        if settings_db is None:
            return None
        try:
            return settings_db.rows()
        except config_store.ConfigStoreError:
            return None

    def setting_item(field: config_fields.Field, rows: Optional[dict[str, dict[str, str]]]) -> dict[str, Any]:
        env_value = (base_env.get(field.key) or "").strip()
        row = (rows or {}).get(field.key)
        if row:
            value, source = row["value"], "changed here" if row["source"] == "settings" else "copied from .env"
        else:
            value, source = env_value, ".env" if env_value else "not set"
        secret_key = secrets_store.CARD_URL_SECRETS.get(field.key)
        return {"key": field.key, "label": field.label, "group": field.group, "kind": field.kind,
                "help": field.help, "value": value, "source": source, "env_value": env_value,
                "restart": field.key in config_fields.RESTART_KEYS,
                "secret_label": secrets_store.SECRET_KEYS[secret_key][0] if secret_key else ""}

    @app.get("/api/config/status")
    def config_status() -> dict[str, Any]:
        # Only whether the settings database is in use. No values, no paths.
        return {"ok": not settings.config_store_error, "error": settings.config_store_error}

    @app.get("/api/retention")
    def retention(request: Request) -> dict[str, Any]:
        """Stored data (#195): for each store, its age limit, size cap, size on disk now and a status.
        Sizes and limits only; no contents. Admins only. Journald is read-only: it is set on the host."""
        require_admin(request)
        env = card_env()
        history_bytes = history_cap.cap_bytes(env.get("HISTORY_CAP_MB"))
        activity_bytes = config_fields.activity_cap_bytes(env.get("ACTIVITY_LOG_CAP_MB"))
        settings_bytes = history_cap.cap_bytes(env.get("SETTINGS_HISTORY_CAP_MB"), default_mb=0)

        def size_of(path: Any) -> int:
            try:
                return Path(path).stat().st_size
            except OSError:
                return 0

        def store(name: str, holds: str, age_days: Optional[int], cap: int, size: int, owner_decides: bool = False) -> dict[str, Any]:
            if cap and size > cap:
                status = "over"  # the oldest go first on the next check
            elif owner_decides and not cap:
                status = "owner"
            else:
                status = "ok"
            return {"name": name, "holds": holds, "age_days": age_days, "cap_bytes": cap, "size_bytes": size,
                    "status": status, "read_only": False}

        stores = [
            store("Activity log", "who did what", ACTIVITY_KEEP_DAYS, activity_bytes, size_of(activity_file), owner_decides=True),
            store("Alert history", "alert sends and recoveries", ALERT_KEEP_DAYS, history_bytes, size_of(alert_history_file)),
            store("Changes", "what changed on the dashboard", CHANGES_KEEP_DAYS, history_bytes, size_of(changes_file)),
            store("Trend history", "service readings (NZBGet, speed, *arr, Calibre, Linux machines)", service_history.KEEP_DAYS,
                  history_bytes, trend_log.bytes_used()),
            store("Outage history", "internet outage times", internet_outages.KEEP_DAYS, history_bytes, outage_log.bytes_used()),
            store("Settings change history", "who changed which setting", None, settings_bytes,
                  settings_db.history_bytes() if settings_db is not None else 0, owner_decides=True),
        ]
        stores.append({"name": "Service logs (journald)", "holds": "stdout of the dashboard service", "age_days": None,
                       "cap_bytes": None, "size_bytes": None, "status": "host", "read_only": True})
        return {"stores": stores}

    @app.get("/api/config/settings")
    def config_settings(request: Request) -> dict[str, Any]:
        """The non-secret settings, with where each value comes from. Admins only. No tokens."""
        require_admin(request)
        rows = stored_rows()
        error = settings.config_store_error or ("" if rows is not None else config_store.PUBLIC_ERROR)
        try:
            view = load_bookmarks(bookmarks_file)
        except BookmarksError:
            view = None  # a damaged bookmarks file just means no suggestions
        items = []
        for field in config_fields.FIELDS:
            item = setting_item(field, rows)
            # Only for an empty address: a set value is never replaced by a suggestion.
            item["suggested"] = suggest_address(view, field.key) if view and not item["value"] else ""
            items.append(item)
        return {"store_ok": not error, "error": error, "items": items}

    def check_writable(key: str) -> config_fields.Field:
        field = config_fields.BY_KEY.get(key)
        if field is None:
            raise HTTPException(status_code=404, detail="Unknown setting")
        if settings_db is None:
            raise HTTPException(status_code=503, detail="The settings database is not available, so nothing can be saved. Settings come from .env.")
        return field

    @app.put("/api/config/settings/{key}")
    def config_save(key: str, request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        person = require_admin(request)
        field = check_writable(key)
        value = body.get("value")
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail="Send the new value as text")
        try:
            normalized = config_fields.validate(key, value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{field.label}: {exc}")
        secret_key = secrets_store.CARD_URL_SECRETS.get(key) or secrets_store.ADDRESS_FOR_CONFIG.get(key)
        entered_secret: Optional[tuple[str, str]] = None
        if secret_key:
            label = secret_key_label(secret_key)
            entered = body.get("secret")
            if entered is not None and not isinstance(entered, str):
                raise HTTPException(status_code=400, detail=f"{label}: Send the new value as text")
            if isinstance(entered, str) and entered.strip():
                entered_secret = (secret_key, secret_value_from({"value": entered}, label))
                secret_store_ready()  # checked before the address is saved, so a missing store saves nothing
            address_changes = norm_address(normalized) != norm_address(effective_env().get(key, ""))
            if address_changes and normalized and entered_secret is None and raw_card_secret(secret_key):
                # A saved or .env token is never sent to a new address; it is entered again with the address.
                raise HTTPException(status_code=409, detail=f"Changing this address needs the {label} entered again. Send it with the new address.")
        if key == "VM_MEMORY_HOSTS":
            # A VM is linked only to a name in Container hosts; any other name is skipped on read, so it is refused here.
            known = set(parse_podman_hosts(effective_env().get("PODMAN_HOSTS", "")))
            unknown = config_fields.vm_memory_unknown_hosts(normalized, known)
            if unknown:
                vmid, host = unknown[0]
                raise HTTPException(status_code=400, detail=f"{field.label}: VM {vmid} names {host}, which is not in Container hosts. Use a name from Container hosts, or add the host there first.")
        if key == "PODMAN_HOSTS":
            # Removing or renaming a Container host that VM memory still links to would silently drop that link, so it is refused here.
            known = set(parse_podman_hosts(normalized))
            unknown = config_fields.vm_memory_unknown_hosts(effective_env().get("VM_MEMORY_HOSTS", ""), known)
            if unknown:
                vmid, host = unknown[0]
                raise HTTPException(status_code=400, detail=f"{field.label}: VM {vmid} still uses {host} in VM memory from hosts. Change or clear that VM first, then remove or rename the host.")
        if key == "PVE_EXTRA_HOSTS":
            # A Proxmox host token is never sent to a new address: a host whose address changes needs its token cleared first.
            old_hosts = secrets_store.host_addresses(effective_env().get("PVE_EXTRA_HOSTS", ""))
            new_hosts = secrets_store.host_addresses(normalized)
            for name, old_address in old_hosts.items():
                moved = name in new_hosts and norm_address(new_hosts[name]) != norm_address(old_address)
                token_key = secrets_store.host_key(name)
                has_token = bool(stored_card_secret(token_key)[0] or (read_env().get(secrets_store.env_name(token_key)) or "").strip())
                if moved and has_token:
                    raise HTTPException(status_code=409, detail=f"Changing the address of {name} needs its Proxmox token entered again. Clear the token first, change the address, then enter the token.")
        if key == "PIHOLE_HOSTS":
            # A Pi-hole token is never sent to a new address: a host whose address changes needs its token cleared first.
            old_hosts = dict(pihole.host_entries(effective_env().get("PIHOLE_HOSTS", "")))
            new_hosts = dict(pihole.host_entries(normalized))
            for name, old_address in old_hosts.items():
                moved = name in new_hosts and norm_address(new_hosts[name]) != norm_address(old_address)
                token_key = secrets_store.pihole_key(name)
                has_token = bool(stored_card_secret(token_key)[0] or (read_env().get(secrets_store.env_name(token_key)) or "").strip())
                if moved and has_token:
                    raise HTTPException(status_code=409, detail=f"Changing the address of {name} needs its Pi-hole token entered again. Clear the token first, change the address, then enter the token.")
        rows = stored_rows() or {}
        effective = {f.key: (rows[f.key]["value"] if f.key in rows else (base_env.get(f.key) or "").strip())
                     for f in config_fields.FIELDS}
        effective[key] = normalized
        try:
            config_fields.check_order(effective)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # The address is saved first, so a failed save never leaves a new token with the old address.
        entry = action_started(request, f"Setting {key}", "change")
        try:
            settings_db.set(key, normalized, source="settings", changed_by=person["name"])
        except config_store.ConfigStoreError:
            failure = HTTPException(status_code=503, detail="The settings database could not be written. Nothing was saved.")
            action_finished(entry, failure)
            raise failure
        action_finished(entry)
        reload_settings()
        if entered_secret is not None:
            store = secret_store_ready()
            try:
                store.set(entered_secret[0], entered_secret[1], changed_by=person["name"],
                          address=norm_address(normalized))
            except secrets_store.SecretStoreError:
                raise HTTPException(status_code=503, detail="The address was saved, but the token could not be written, so the card keeps no token for it. Enter the token again.")
            apply_secret(entered_secret[0], entered_secret[1])
        return {"ok": True, "item": setting_item(field, stored_rows())}

    @app.delete("/api/config/settings/{key}")
    def config_reset(key: str, request: Request) -> dict[str, Any]:
        """Reset to the .env value: the stored value is removed, the history keeps it."""
        person = require_admin(request)
        field = check_writable(key)
        entry = action_started(request, f"Setting {key}", "reset")
        try:
            settings_db.reset(key, changed_by=person["name"], env_value=(base_env.get(key) or "").strip())
        except config_store.ConfigStoreError:
            failure = HTTPException(status_code=503, detail="The settings database could not be written. Nothing was changed.")
            action_finished(entry, failure)
            raise failure
        action_finished(entry)
        reload_settings()
        return {"ok": True, "item": setting_item(field, stored_rows())}

    def secret_listing() -> dict[str, Any]:
        """Which secrets are set and who changed them last. Never a value."""
        try:
            stored: Optional[dict[str, dict[str, str]]] = secret_store.status() if secret_store else None
        except secrets_store.SecretStoreError:
            stored = None
        in_use = {"PVE_TOKEN_SECRET": settings.pve_token_secret, "HA_TOKEN": settings.ha_token}
        env = card_env()
        env_file = read_env()
        in_use.update({key: env.get(key, "") for key in secrets_store.CARD_SECRET_KEYS})
        in_use["GITHUB_TOKEN"] = github_token()
        in_use["DASHBOARD_READ_TOKEN"] = current_read_token()
        catalogue = [(key, label, help_text) for key, (label, help_text) in secrets_store.SECRET_KEYS.items()]
        for name, _ in pihole.host_entries(env.get("PIHOLE_HOSTS", "")):
            key = secrets_store.pihole_key(name)
            in_use[key] = env.get(secrets_store.env_name(key), "")
            catalogue.append((key, f"Pi-hole token for {name}", "Only the token, for the Pi-hole in PIHOLE_HOSTS"))
        for item in settings.extra_pve_hosts:
            key = secrets_store.host_key(item.name)
            in_use[key] = item.token_secret
            catalogue.append((key, f"Proxmox token secret for {item.name}",
                              "Only the secret, for the host listed in PVE_EXTRA_HOSTS"))
        items = []
        for key, label, help_text in catalogue:
            row = (stored or {}).get(key)
            source = "set here" if row else (".env" if in_use[key] else "not set")
            items.append({"key": key, "label": label, "help": help_text, "set": bool(in_use[key]), "source": source,
                          "also_in_env": bool(row and (env_file.get(secrets_store.env_name(key)) or "").strip()),
                          "updated_by": row["updated_by"] if row else "", "updated_at": row["updated_at"] if row else ""})
        error = "" if stored is not None else (secrets_error or secrets_store.PUBLIC_ERROR)
        return {"store_ok": stored is not None, "error": error,
                "encrypted": bool(secret_store and secret_store.encrypted),
                "items": items}

    def github_token() -> str:
        """The saved GitHub token, else the .env one. Not bound to an address: GitHub is a fixed service."""
        return stored_card_secret("GITHUB_TOKEN")[0] or (read_env().get("GITHUB_TOKEN") or "").strip()

    def secret_item(key: str) -> dict[str, Any]:
        return next(item for item in secret_listing()["items"] if item["key"] == key)

    def apply_secret(key: str, value: str) -> None:
        """Use a saved token at once. Proxmox calls read the token on each request; Home Assistant is rebuilt."""
        nonlocal settings, ha_client, ha_cache
        if key.startswith(secrets_store.HOST_KEY_PREFIX):
            name = key[len(secrets_store.HOST_KEY_PREFIX):]
            hosts = tuple(dataclasses.replace(item, token_secret=value) if item.name == name else item
                          for item in settings.extra_pve_hosts)
            settings = dataclasses.replace(settings, extra_pve_hosts=hosts)
        elif key == "PVE_TOKEN_SECRET":
            settings = dataclasses.replace(settings, pve_token_secret=value)
        elif key in ("GITHUB_TOKEN", "DASHBOARD_READ_TOKEN"):
            return  # read on each request (GitHub card, read-only token check); nothing to rebuild here
        elif key in secrets_store.CARD_SECRET_KEYS or secrets_store.is_pihole_key(key):
            return  # card and Pi-hole secrets are read from the store on each request; nothing to rebuild here
        else:
            settings = dataclasses.replace(settings, ha_token=value)
            ha_client = HomeAssistant(settings.ha_url, value, ha_transport) if settings.ha_configured else None
            ha_cache = StateCache(ha_client) if ha_client else None

    def secret_key_label(key: str) -> str:
        if key in secrets_store.SECRET_KEYS:
            return secrets_store.SECRET_KEYS[key][0]
        if key.startswith(secrets_store.HOST_KEY_PREFIX) and secrets_store.is_known_key(key):
            name = key[len(secrets_store.HOST_KEY_PREFIX):]
            if any(item.name == name for item in settings.extra_pve_hosts):
                return f"Proxmox token secret for {name}"
        if secrets_store.is_pihole_key(key):
            name = key[len(secrets_store.PIHOLE_KEY_PREFIX):]
            if any(host == name for host, _ in pihole.host_entries(effective_env().get("PIHOLE_HOSTS", ""))):
                return f"Pi-hole token for {name}"
        raise HTTPException(status_code=404, detail="Unknown secret")

    def secret_value_from(body: dict[str, Any], label: str) -> str:
        value = body.get("value")
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail="Send the new value as text")
        try:
            return secrets_store.check_secret(value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{label}: {exc}")

    def secret_store_ready() -> secrets_store.SecretStore:
        if secret_store is None:
            raise HTTPException(status_code=503, detail="The secrets store is not available, so nothing can be saved. Tokens come from .env.")
        return secret_store

    @app.get("/api/config/secrets")
    def secrets_status(request: Request) -> dict[str, Any]:
        """Write-only tokens: whether each is set, and who changed it. Never the values. Admins only."""
        require_admin(request)
        return secret_listing()

    @app.put("/api/config/secrets/{key}")
    def secret_save(key: str, request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        person = require_admin(request)
        label = secret_key_label(key)
        value = secret_value_from(body, label)
        if key == "DASHBOARD_READ_TOKEN" and len(value) < 24:
            raise HTTPException(status_code=400, detail=f"{label}: Use 24 characters or more")
        store = secret_store_ready()
        address = None
        if key in secrets_store.CARD_SECRET_KEYS:
            # A card token is tied to the address it is entered for.
            address = norm_address(effective_env().get(card_url_of[key], ""))
            if not address:
                raise HTTPException(status_code=400, detail=f"{label}: Set the address first, then the token")
        if key in secrets_store.ADDRESS_SECRETS or secrets_store.HOST_KEY_RE.fullmatch(key):
            # A Proxmox or Home Assistant token is tied to the address it is entered for.
            address = norm_address(secrets_store.address_for(key, effective_env()))
            if not address:
                where = "PVE_HOST" if key == "PVE_TOKEN_SECRET" else "HA_URL" if key == "HA_TOKEN" else "PVE_EXTRA_HOSTS"
                raise HTTPException(status_code=400, detail=f"{label}: Set the address in {where} first, then the token")
        if secrets_store.is_pihole_key(key):
            # A Pi-hole token is tied to its host's address in PIHOLE_HOSTS.
            name = key[len(secrets_store.PIHOLE_KEY_PREFIX):]
            address = norm_address(dict(pihole.host_entries(effective_env().get("PIHOLE_HOSTS", ""))).get(name, ""))
            if not address:
                raise HTTPException(status_code=400, detail=f"{label}: Set the address in PIHOLE_HOSTS first, then the token")
        try:
            store.set(key, value, changed_by=person["name"], address=address)
        except secrets_store.SecretStoreError:
            raise HTTPException(status_code=503, detail="The secrets store could not be written. Nothing was saved.")
        apply_secret(key, value)
        return {"ok": True, "item": secret_item(key)}

    @app.delete("/api/config/secrets/{key}")
    def secret_remove(key: str, request: Request) -> dict[str, Any]:
        """Removes the saved value; the .env value applies again, if there is one."""
        person = require_admin(request)
        secret_key_label(key)
        store = secret_store_ready()
        try:
            store.delete(key, changed_by=person["name"])
        except secrets_store.SecretStoreError:
            raise HTTPException(status_code=503, detail="The secrets store could not be written. Nothing was changed.")
        apply_secret(key, (base_env.get(secrets_store.env_name(key)) or "").strip())
        return {"ok": True, "item": secret_item(key)}

    def probe_proxmox(value: str, host: Optional[str] = None) -> dict[str, Any]:
        target = pve_target(host)
        if not (target.host and target.token_id):
            raise HTTPException(status_code=503, detail="Set the Proxmox address and token id first.")
        headers = {"Authorization": f"PVEAPIToken={target.token_id}={value}"}
        path = f"/api2/json/nodes/{quote(target.node, safe='')}/status"
        try:
            with httpx.Client(base_url=target.host, headers=headers, verify=pve_verify(),
                              timeout=10.0, transport=pve_transport) as client:
                r = client.get(path)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            return {"ok": False, "message": causes.http_cause(exc, causes.PROXMOX).text}
        if r.status_code == 200:
            return {"ok": True, "message": "Proxmox accepted this token. Save it to use it."}
        if r.status_code == 401:
            return {"ok": False, "message": causes.token_refused(causes.PROXMOX).text}
        if r.status_code == 403:
            return {"ok": False, "message": "Proxmox accepted the token, but it lacks a permission for this check. It needs PVEAuditor."}
        return {"ok": False, "message": f"Proxmox answered HTTP {r.status_code}. Check the node name and the address."}

    @app.post("/api/config/secrets/{key}/test")
    async def secret_test(key: str, request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Checks a token against Proxmox or Home Assistant. Nothing is saved and the value is never returned."""
        require_admin(request)
        label = secret_key_label(key)
        value = secret_value_from(body, label)
        if key in secrets_store.CARD_SECRET_KEYS or secrets_store.is_pihole_key(key):
            return {"ok": False, "message": "No separate test for this one. The card checks it when it next reads."}
        if key.startswith(secrets_store.HOST_KEY_PREFIX):
            return await run_in_threadpool(probe_proxmox, value, key[len(secrets_store.HOST_KEY_PREFIX):])
        if key == "PVE_TOKEN_SECRET":
            return await run_in_threadpool(probe_proxmox, value)
        if not settings.ha_url:
            raise HTTPException(status_code=503, detail="Set the Home Assistant address first.")
        try:
            await HomeAssistant(settings.ha_url, value, ha_transport).states()
        except HomeAssistantError as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "message": "Home Assistant accepted this token. Save it to use it."}

    def _write_jobs_file(rows: list[dict[str, Any]]) -> None:
        jobs_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = jobs_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"jobs": rows}, indent=2) + "\n")
        tmp.replace(jobs_file)

    def _validate_jobs_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        import tempfile, os as _os
        try:
            with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as fh:
                json.dump({"jobs": rows}, fh)
                tmpname = fh.name
            checked = jobs.load_jobs(Path(tmpname))
        except jobs.JobsError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            try:
                _os.unlink(tmpname)
            except Exception:
                pass
        assert checked is not None
        return checked

    EXPORT_FORMAT = "homelab-dashboard-config"
    EXPORT_VERSION = 1

    def _export_payload() -> dict[str, Any]:
        cfg = {}
        rows = stored_rows()
        if rows:
            for key, row in rows.items():
                cfg[key] = row["value"]
        try:
            bdata = store.for_settings().get("data") or {"groups": []}
            bookmarks.check_bookmarks(bdata)
        except Exception:
            bdata = {"groups": []}
        try:
            job_rows = jobs.load_jobs(jobs_file) or []
        except jobs.JobsError:
            job_rows = []
        return {
            "format": EXPORT_FORMAT,
            "version": EXPORT_VERSION,
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "config": cfg,
            "bookmarks": bdata,
            "jobs": job_rows,
        }

    def _validate_import(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="The file is not a valid configuration export.")
        if payload.get("format") != EXPORT_FORMAT:
            raise HTTPException(status_code=400, detail="This is not a configuration export from this dashboard.")
        if payload.get("version") != EXPORT_VERSION:
            raise HTTPException(status_code=400, detail="This export file version is not supported.")
        cfg = payload.get("config")
        bdata = payload.get("bookmarks")
        job_rows = payload.get("jobs")
        if not isinstance(cfg, dict) or not isinstance(bdata, dict) or not isinstance(job_rows, list):
            raise HTTPException(status_code=400, detail="The export file is damaged or incomplete.")
        clean_cfg: dict[str, str] = {}
        for k, v in cfg.items():
            if k not in config_store.STORED_KEYS:
                continue
            if not isinstance(v, str):
                raise HTTPException(status_code=400, detail=f"The export file has an invalid value for {k}.")
            try:
                clean_cfg[k] = config_fields.validate(k, v)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"The export file has an invalid value for {k}: {exc}")
        try:
            bookmarks.check_bookmarks(bdata)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"The export file has invalid bookmarks: {exc}")
        _validate_jobs_rows(job_rows)
        return {"config": clean_cfg, "bookmarks": bdata, "jobs": job_rows}

    def _secrets_needed(cfg: dict[str, str]) -> list[dict[str, str]]:
        needed = []
        for sk, (label, _help) in secrets_store.SECRET_KEYS.items():
            is_set = False
            try:
                is_set = bool(secret_store and secret_store.has(sk))
            except Exception:
                is_set = False
            if is_set:
                continue
            relevant = False
            if sk == "PVE_TOKEN_SECRET":
                relevant = bool(cfg.get("PVE_HOST"))
            elif sk == "HA_TOKEN":
                relevant = bool(cfg.get("HA_URL"))
            else:
                for url_key, sec_key in secrets_store.CARD_URL_SECRETS.items():
                    if sec_key == sk and cfg.get(url_key):
                        relevant = True
            if relevant:
                needed.append({"key": sk, "label": label})
        return needed

    def _import_preview(payload: Any) -> dict[str, Any]:
        checked = _validate_import(payload)
        cfg = checked["config"]
        bdata = checked["bookmarks"]
        job_rows = checked["jobs"]
        current = stored_rows() or {}
        changes = []
        for k, v in cfg.items():
            old_v = (current.get(k) or {}).get("value")
            if old_v != v:
                changes.append({"kind": "setting", "name": k, "action": "change" if old_v is not None else "add"})
        try:
            cur_b = store.for_settings().get("data") or {"groups": []}
        except Exception:
            cur_b = {"groups": []}
        b_changed = json.dumps(cur_b, sort_keys=True) != json.dumps(bdata, sort_keys=True)
        try:
            cur_jobs = jobs.load_jobs(jobs_file) or []
        except Exception:
            cur_jobs = []
        j_changed = json.dumps(cur_jobs, sort_keys=True) != json.dumps(job_rows, sort_keys=True)
        return {"ok": True, "settings_changes": changes, "bookmarks_will_change": b_changed, "jobs_will_change": j_changed, "secrets_needed": _secrets_needed(cfg)}

    @app.get("/api/config/export")
    def export_config(request: Request):
        "Admin only. Export settings, bookmarks and jobs. No keys or passwords."
        require_admin(request)
        payload = _export_payload()
        name = f"homelab-config-{datetime.now():%Y-%m-%d}.json"
        headers = {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"}
        return JSONResponse(payload, headers=headers)

    @app.post("/api/config/import/preview")
    async def import_config_preview(request: Request):
        "Admin only. Validate an export file and report what would change. Nothing is written."
        require_admin(request)
        body = await read_json(request, MAX_BACKUP_BYTES)
        return await run_in_threadpool(_import_preview, body)

    @app.post("/api/config/import")
    async def import_config(request: Request):
        "Admin only. Apply a validated export file. Keeps a copy of the previous settings."
        person = require_admin(request)
        body = await read_json(request, MAX_BACKUP_BYTES)
        checked = await run_in_threadpool(_validate_import, body)

        def _apply_all():
            previous = _export_payload()
            backup_path = jobs_file.with_name("config-import-previous.json")
            backup_path.write_text(json.dumps(previous, indent=2) + "\n")
            if settings_db is not None:
                for k, v in checked["config"].items():
                    settings_db.set(k, v, "import", person["name"])
            raw_b = (json.dumps(checked["bookmarks"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if len(raw_b) > MAX_BOOKMARKS_BYTES:
                raise HTTPException(status_code=413, detail="The bookmarks in the export are too large.")
            try:
                old_raw = bookmarks_file.read_bytes()
            except FileNotFoundError:
                old_raw = None
            except OSError:
                old_raw = None
            if old_raw is not None:
                try:
                    old_data = bookmarks.parse_json(old_raw)
                    bookmarks.check_bookmarks(old_data)
                    if old_data != checked["bookmarks"]:
                        bookmarks._write_atomic(bookmarks_file.with_name(f"{bookmarks_file.stem}.previous.json"), old_raw)
                except Exception:
                    bookmarks._write_atomic(bookmarks_file.with_name(f"{bookmarks_file.stem}.damaged.json"), old_raw)
            bookmarks._write_atomic(bookmarks_file, raw_b)
            _write_jobs_file(checked["jobs"])
            return previous

        await run_in_threadpool(_apply_all)
        checker.bookmarks_changed()
        certs.bookmarks_changed()
        preview = await run_in_threadpool(_import_preview, body)
        return {"ok": True, "secrets_needed": preview["secrets_needed"]}

    @app.get("/api/hosts")
    def list_host_rows():
        """One row per Proxmox host: the main host, then each PVE_EXTRA_HOSTS host (#354). Each row has its own status
        and VM counts. A host that cannot be read says why in its own row; the other rows still show."""
        # VM counts come from Proxmox's own VM list only. The in-guest memory reads over SSH are not needed here (#356).
        rows = []
        for key, target, label in host_targets():
            row = {"key": key, "name": label, "ok": False, "error": None, "cpu": None, "uptime": None,
                   "mem_used": None, "mem_total": None, "disk_used": None, "disk_total": None,
                   "vms_running": None, "vms_total": None}
            try:
                d = pve_call("GET", "/nodes/{node}/status", HINT_SYS_AUDIT, host=target) or {}
            except HTTPException as exc:
                row.update(error=str(exc.detail))
                rows.append(row)
                continue
            try:
                guests = [g for g in (pve_call("GET", "/nodes/{node}/qemu", HINT_SYS_AUDIT, host=target) or []) if isinstance(g, dict)]
                row.update(vms_running=sum(1 for g in guests if g.get("status") == "running"), vms_total=len(guests))
            except HTTPException:
                pass  # the counts stay unknown (None); the host's own figures still show
            rootfs = d.get("rootfs", {}) or {}
            mem = d.get("memory", {}) or {}
            row.update(ok=True, cpu=round((d.get("cpu") or 0) * 100, 1), uptime=d.get("uptime") or 0,
                       mem_used=round((mem.get("used") or 0) / GIB, 2), mem_total=round((mem.get("total") or 1) / GIB, 2),
                       disk_used=round((rootfs.get("used") or 0) / GIB, 2), disk_total=round((rootfs.get("total") or 1) / GIB, 2))
            rows.append(row)
        return {"hosts": rows}

    @app.get("/api/host")
    def get_host_status():
        d = pve_call("GET", "/nodes/{node}/status", HINT_SYS_AUDIT) or {}
        rootfs = d.get("rootfs", {}) or {}
        mem = d.get("memory", {}) or {}
        return {
            "node": settings.pve_node,
            "cpu": round((d.get("cpu") or 0) * 100, 1),
            "mem_used": round((mem.get("used") or 0) / GIB, 2),
            "mem_total": round((mem.get("total") or 1) / GIB, 2),
            "disk_used": round((rootfs.get("used") or 0) / GIB, 2),
            "disk_total": round((rootfs.get("total") or 1) / GIB, 2),
            "uptime": d.get("uptime") or 0,
        }

    def read_guest_memory(target: str) -> tuple[float, float]:
        out = run_ssh(target, VM_MEM_CMD, VM_MEM_TIMEOUT)
        parsed = parse_meminfo(out)
        if parsed is None:
            raise SshError("no MemTotal and MemAvailable in /proc/meminfo")
        return parsed

    # VM ID -> (read time, used bytes, total bytes), from the last good reading over SSH.
    guest_mem_cache: dict[int, tuple[float, float, float]] = {}

    def read_lxc(host: str = DEFAULT_PVE_HOST) -> tuple[list[dict], Optional[str]]:
        """LXC containers of one host, read only, and why they could not be checked (or None).
        Proxmox answers an empty list, not 403, to a token without VM.Audit, so an empty list is checked."""
        try:
            data = pve_call("GET", "/nodes/{node}/lxc", HINT_SYS_AUDIT, host=host) or []
            if not data:
                granted = pve_call("GET", "/access/permissions?path=/vms", HINT_LXC, host=host) or {}
                if not (granted.get("/vms") or {}).get("VM.Audit"):
                    return [], HINT_LXC
        except HTTPException as exc:
            return [], f"{exc.detail}. {HINT_LXC}"
        rows = []
        for ct in data:
            if not isinstance(ct, dict) or "vmid" not in ct or ct.get("template"):
                continue
            vmid = int(ct["vmid"])
            rows.append({
                "vmid": vmid,
                "type": "lxc",
                "name": ct.get("name") or f"ct-{vmid}",
                "status": ct.get("status") or "unknown",
                "cpu": round((ct.get("cpu") or 0) * 100, 1),
                "uptime": ct.get("uptime") or 0,
                "mem_source": "lxc",
                "mem_stale": False,
                "mem_age": None,
                "mem": round((ct.get("mem") or 0) / GIB, 2),
                "maxmem": round((ct.get("maxmem") or 1) / GIB, 2),
                "disk": round((ct.get("disk") or 0) / GIB, 2),
                "maxdisk": round((ct.get("maxdisk") or 0) / GIB, 2),
                "host": host,
            })
        return rows, None

    def list_main_vms():
        """Proxmox's figure for every VM. A VM linked in VM_MEMORY_HOSTS is read from inside over SSH
        (MemTotal - MemAvailable, the figure the VM itself reports). Each VM says which source it used
        (mem_source): "guest" or "proxmox". A Proxmox figure includes file cache and never warns alone.
        A failed or slow read keeps the last good reading, marked mem_stale, for up to an hour."""
        data = pve_call("GET", "/nodes/{node}/qemu", HINT_SYS_AUDIT) or []
        rows = sorted(data, key=lambda x: x["vmid"])
        jobs: dict[int, str] = {}
        for vm in rows:
            host_name = settings.vm_memory_hosts.get(vm["vmid"])
            if host_name and vm.get("status") == "running" and host_name in settings.podman_hosts:
                jobs[vm["vmid"]] = settings.podman_hosts[host_name]
        fresh: dict[int, tuple[float, float]] = {}
        if jobs:
            executor = ThreadPoolExecutor(max_workers=min(8, len(jobs)))
            futures = {vmid: executor.submit(read_guest_memory, target) for vmid, target in jobs.items()}
            done, _ = wait(list(futures.values()), timeout=VM_MEM_TIMEOUT + 1.0)
            executor.shutdown(wait=False, cancel_futures=True)
            now = time.time()
            for vmid, future in futures.items():
                if future in done and not future.cancelled() and future.exception() is None:
                    used, total = future.result()
                    guest_mem_cache[vmid] = (now, used, total)
                    fresh[vmid] = (used, total)
                else:
                    log.warning("Memory read inside VM %s failed or was slow", vmid)
        now = time.time()
        out_rows = []
        for vm in rows:
            vmid = vm["vmid"]
            row = {
                "vmid": vmid,
                "type": "vm",
                "name": vm.get("name") or f"vm-{vmid}",
                "status": vm.get("status") or "unknown",
                "cpu": round((vm.get("cpu") or 0) * 100, 1),
                "uptime": vm.get("uptime") or 0,
                "mem_source": "proxmox",
                "mem_stale": False,
                "mem_age": None,
                "mem": round((vm.get("mem") or 0) / GIB, 2),
                "maxmem": round((vm.get("maxmem") or 1) / GIB, 2),
            }
            reading = None
            if vmid in fresh:
                reading = (now, *fresh[vmid])
            elif vmid in jobs and vmid in guest_mem_cache:
                cached = guest_mem_cache[vmid]
                if now - cached[0] <= VM_MEM_MAX_AGE:
                    reading = cached
            if reading is not None:
                read_at, used, total = reading
                row.update(
                    mem_source="guest",
                    mem=round(used / GIB, 2),
                    maxmem=round(max(total, 1.0) / GIB, 2),
                    mem_stale=vmid not in fresh,
                    mem_age=round(now - read_at),
                )
            row["host"] = DEFAULT_PVE_HOST
            out_rows.append(row)
        return out_rows

    last_host_errors: list[dict] = []
    last_lxc_errors: list[dict] = []
    host_check = {"done": False}  # set once the VM list has tried every extra host

    def stopped_by_lookup(request: Request) -> Optional[dict[str, dict[str, Any]]]:
        """Admins only (#22): the newest action logged on each target, read once per list. None for anyone else,
        so the server never sends who stopped what to a non-admin."""
        person = signed_in(request)
        if person is None or not person["admin"]:
            return None
        latest: dict[str, dict[str, Any]] = {}
        for entry in activity.entries(limit=10**9):  # newest first
            latest.setdefault(entry["target"], entry)
        return latest

    def stopped_by_for(latest: dict[str, dict[str, Any]], target: str) -> Optional[dict[str, Any]]:
        """Who stopped it and when. Only when the newest logged action on it is a stop that finished OK.
        A start, a failed stop, an unknown result or no entry gives None: never a guess."""
        entry = latest.get(target)
        if entry is None or entry["ok"] is not True or entry["action"] not in ("stop", "shutdown"):
            return None
        return {"who": entry["who"], "time": entry["time"]}

    real_stop_cache: dict[tuple[str, int], tuple[float, bool, Optional[float], list[float]]] = {}  # (host, vmid) -> (read_at, readable, stop, starts)
    audit_cache: dict[str, tuple[float, bool]] = {}  # host -> (checked_at, token may read the whole task history)

    def token_can_audit(host: str) -> bool:
        """True only when the token has Sys.Audit on the host's node. Without it Proxmox returns only the token's own
        tasks and no error, so the history cannot be trusted (#277 follow-up). Read only, cached like the tasks."""
        now = time.time()
        cached = audit_cache.get(host)
        if cached and now - cached[0] < STOP_CACHE_SECONDS:
            return cached[1]
        node = pve_target(host).node
        try:
            granted = pve_call("GET", "/access/permissions?path=/nodes/{node}", HINT_SYS_AUDIT, host=host)
            node_perms = granted.get(f"/nodes/{node}") if isinstance(granted, dict) else None
            ok = isinstance(node_perms, dict) and bool(node_perms.get("Sys.Audit"))
        except HTTPException:
            ok = False
        audit_cache[host] = (now, ok)
        return ok

    def vm_real_stop(host: str, vmid: int) -> tuple[bool, Optional[float], list[float]]:
        """When Proxmox last stopped this VM, from its task history (#277). Returns (readable, stop time, start times).
        Not readable when the token lacks Sys.Audit or the read fails. The stop time is None when the last lifecycle
        task was not a finished stop. Cached, so the 10 s refresh does not poll Proxmox. Read only."""
        key = (host, vmid)
        now = time.time()
        cached = real_stop_cache.get(key)
        if cached and now - cached[0] < STOP_CACHE_SECONDS:
            return cached[1], cached[2], cached[3]
        if not token_can_audit(host):
            real_stop_cache[key] = (now, False, None, [])
            return False, None, []
        try:
            tasks = pve_call("GET", f"/nodes/{{node}}/tasks?vmid={vmid}&source=all&limit=50", HINT_SYS_AUDIT, host=host) or []
        except HTTPException:
            real_stop_cache[key] = (now, False, None, [])
            return False, None, []
        lifecycle = [t for t in tasks if isinstance(t, dict) and str(t.get("id")) == str(vmid)
                     and t.get("type") in LIFECYCLE_TASKS and t.get("endtime")]
        last = max(lifecycle, key=lambda t: float(t.get("starttime") or 0), default=None)
        stop = float(last["endtime"]) if last and last["type"] in STOP_TASKS and last.get("status") == "OK" else None
        starts = sorted(float(t["endtime"]) for t in lifecycle if t["type"] == "qmstart")
        real_stop_cache[key] = (now, True, stop, starts)
        return True, stop, starts

    def stop_info_for(latest: dict[str, dict[str, Any]], target: str, real: Optional[float],
                      starts: Optional[list[float]] = None) -> Optional[dict[str, Any]]:
        """The stopped-by line (#277). real is when it really stopped, or None when that is unknown (then no line).
        The logged person is named only when a dashboard stop matches that time and no start came in between;
        otherwise the time alone, outside the dashboard."""
        if real is None:
            return None
        logged = stopped_by_for(latest, target)
        if logged and logged["time"] - STOP_LEEWAY_SECONDS <= real <= logged["time"] + STOP_MATCH_SECONDS \
                and not any(logged["time"] < began < real for began in (starts or [])):
            return {"who": logged["who"], "time": real}
        return {"outside": True, "time": real}

    def list_vms():
        """The main Proxmox host's VMs, then those of each PVE_EXTRA_HOSTS host. Each row says its host.
        A host that cannot be read is left out and listed at /api/vms/host-errors."""
        rows = list_main_vms()
        extra, errors = list_extra_vms()
        rows += extra
        lxc_errors = []
        unreachable = {e["host"] for e in errors}
        for name in [DEFAULT_PVE_HOST] + [item.name for item in settings.extra_pve_hosts]:
            if name in unreachable:
                continue
            containers, why = read_lxc(name)
            rows += containers
            if why:
                lxc_errors.append({"host": name, "detail": why})
        last_host_errors[:] = errors
        last_lxc_errors[:] = lxc_errors
        host_check["done"] = True
        order = {name: i for i, name in enumerate([DEFAULT_PVE_HOST] + [h.name for h in settings.extra_pve_hosts])}
        # Console link (#20): the VM's noVNC console in that host's own Proxmox web UI. A plain link the browser opens;
        # no token or proxy is involved, and the user signs in to Proxmox there.
        bases = {DEFAULT_PVE_HOST: settings.pve_host, **{h.name: h.host for h in settings.extra_pve_hosts}}
        nodes = {DEFAULT_PVE_HOST: settings.pve_node, **{h.name: h.node for h in settings.extra_pve_hosts}}
        for row in rows:
            base = bases.get(row["host"], "").rstrip("/")
            node = nodes.get(row["host"], "")
            if row.get("type") == "vm" and base and node:
                query = urlencode({"console": "kvm", "novnc": 1, "vmid": int(row["vmid"]), "node": node})
                row["console"] = f"{base}/?{query}"
        return sorted(rows, key=lambda r: (order[r["host"]], r["vmid"]))

    @app.get("/api/vms")
    def list_vms_for_page(request: Request):
        """The VM list, with the stopped-by line for admins only (#22). Nobody else is sent who stopped a VM."""
        rows = list_vms()
        latest = stopped_by_lookup(request)
        if latest is not None:
            for row in rows:
                if row["status"] == "running" or row.get("type") != "vm":
                    continue
                readable, real, starts = vm_real_stop(row["host"], row["vmid"])
                found = stop_info_for(latest, f"VM {row['vmid']} on {row['host']}", real, starts) if readable else None
                if found:
                    row["stopped_by"] = found
        return rows

    @app.get("/api/vms/host-errors")
    def vm_host_errors():
        """The extra hosts from PVE_EXTRA_HOSTS, whether they have been checked yet, and the ones that failed."""
        return {"hosts": [item.name for item in settings.extra_pve_hosts], "checked": host_check["done"],
                "errors": list(last_host_errors), "lxc_errors": list(last_lxc_errors)}

    def list_extra_vms():
        """VMs from PVE_EXTRA_HOSTS, read from Proxmox only (no guest memory or backups yet).
        Returns (rows, errors); a host that fails is reported in errors and does not hide the others."""
        rows: list[dict] = []
        errors: list[dict] = []
        for item in settings.extra_pve_hosts:
            try:
                data = pve_call("GET", "/nodes/{node}/qemu", HINT_SYS_AUDIT, host=item.name) or []
            except HTTPException as exc:
                errors.append({"host": item.name, "detail": str(exc.detail)})
                continue
            for vm in sorted(data, key=lambda x: x["vmid"]):
                vmid = vm["vmid"]
                rows.append({
                    "vmid": vmid,
                    "type": "vm",
                    "name": vm.get("name") or f"vm-{vmid}",
                    "status": vm.get("status") or "unknown",
                    "cpu": round((vm.get("cpu") or 0) * 100, 1),
                    "uptime": vm.get("uptime") or 0,
                    "mem_source": "proxmox",
                    "mem_stale": False,
                    "mem_age": None,
                    "mem": round((vm.get("mem") or 0) / GIB, 2),
                    "maxmem": round((vm.get("maxmem") or 1) / GIB, 2),
                    "host": item.name,
                })
        return rows, errors

    backup_readers: dict[Optional[str], backups.BackupReader] = {}  # one per host: logs and VM IDs never mix
    backup_lock = threading.Lock()
    cpu_meter = CpuMeter()
    container_cache = ContainerCache(lambda name, target: query_container_host(name, target, run_ssh, cpu_meter),
                                     timeout=HOST_QUERY_TIMEOUT)
    image_checker = image_updates.ImageUpdateChecker(run_ssh)  # daily, read-only, on the container hosts (#26)
    backup_cache: dict[str, Any] = {}

    @app.get("/api/thresholds")
    def thresholds() -> dict[str, Any]:
        """The warning levels the summary and bars use. Read-only, no secrets."""
        return {
            "storage_warn_pct": settings.storage_warn_pct,
            "storage_bad_pct": settings.storage_bad_pct,
            "memory_warn_pct": settings.memory_warn_pct,
            "storage_silent": sorted(settings.storage_silent),
            "cert_changed_notice": settings.cert_changed_notice,
            "cert_silent": sorted(settings.cert_silent),
        }

    def pihole_now() -> pihole.PiholeReader:
        env = card_env()
        names = [name for name, _ in pihole.host_entries(env.get("PIHOLE_HOSTS", ""))]
        tokens = tuple(env.get(secrets_store.env_name(secrets_store.pihole_key(name)), "") for name in names)
        config = (env.get("PIHOLE_HOSTS", ""), env.get("PIHOLE_CA_FILE", "").strip(), tokens)
        return reader_for("pihole", config, lambda: pihole.PiholeReader(
            pihole.parse_pihole_hosts(env.get("PIHOLE_HOSTS", ""), {
                f"PIHOLE_TOKEN_{name.upper().replace('-', '_')}": token for name, token in zip(names, tokens)}),
            transport=pihole_transport, ca_file=env.get("PIHOLE_CA_FILE", "").strip()))

    def live_states() -> Optional[dict[str, str]]:
        """The checker's state for each current bookmark and service, by name and by address (None if the bookmarks file is damaged)."""
        try:
            view = load_bookmarks(bookmarks_file)
        except BookmarksError:
            return None
        states: dict[str, str] = {}
        for item in [link for group in view["groups"] for link in group["links"]] + view["services"]:
            key = status_key(item)
            if not key:
                continue
            state = checker.status(key)
            for label in (item["name"], key):
                if states.get(label) != "online":  # online wins when two items share a name
                    states[label] = state
        return states

    @app.get("/api/alerts/history")
    async def get_alert_history():
        """Read-only. Down and recovered alerts for the last 30 days, newest first, with the failed sends and why."""
        try:
            entries = alert_log.entries()
        except (OSError, UnicodeError):
            raise HTTPException(status_code=503, detail="The alert history file cannot be read. Check that it exists and that the dashboard's user can read it.")
        return {"keep_days": 30, "entries": entries, "summary": alert_summary(entries, live_states())}

    @app.get("/api/changes")
    async def get_changes(since: Optional[int] = Query(None, ge=0, description="Your last visit, in milliseconds since 1970.")):
        """Read-only. What changed since the visit: VMs and containers, backups, sources that could not be read, service alerts.
        Newest first. Needs sign-in (default-deny). Times are in seconds."""
        now = time.time()
        since_t = since / 1000 if since is not None else now - 86400
        try:
            alerts = change_lines(alert_log.entries())
        except (OSError, UnicodeError):
            alerts = []  # the alert history is shown on its own; the other changes still list
        events = [e for e in change_store.events(since_t, now) + alerts if e["time"] > since_t]
        out = changes_summary(events, since_t, now)
        out["items"] = out["items"][:100]
        return out

    morning_state = morning.SummaryState(morning_file)
    def clock() -> datetime:
        # The summary time is in the chosen zone, not the server's clock (#189). Tests pass morning_clock.
        return morning_clock() if morning_clock else morning.local_now(card_env().get("MORNING_SUMMARY_TZ", ""))

    def morning_now() -> morning.Settings:
        env = card_env()
        mode = (env.get("MORNING_SUMMARY", "off") or "off").strip().lower()
        at = morning.parse_time(env.get("MORNING_SUMMARY_TIME", "")) or morning.parse_time("07:30")
        return morning.Settings(mode=mode if mode in morning.MODES else "off", at=at)

    async def morning_items() -> list[str]:
        """The server's own attention list (#166): certificates, storage over the warning level, and services that are down.
        Names and numbers only; no addresses. A source that cannot be read is named in the list as 'Could not check ...',
        so it counts as attention and never reads as all clear."""
        items: list[str] = []
        try:
            for row in certs.rows(settings.cert_warn_days, settings.cert_bad_days):
                if row["state"] in ("warn", "bad") and row["days_left"] is not None:
                    name = next((n for n in row["names"] if not _is_ip_text(n)), None)
                    label = f"Certificate for {name}" if name else "Certificate"
                    items.append(f"{label} has expired" if row["days_left"] < 0 else f"{label} ends in {row['days_left']} days")
                elif row["state"] in ("unknown", "pending"):
                    # Not checked (failed, or no check has finished yet): named, never silent, so never "all clear".
                    name = next((n for n in row["names"] if not _is_ip_text(n)), None)
                    if row["state"] == "unknown":
                        items.append(f"Could not check certificate for {name}" if name else "Could not check a certificate")
                    else:
                        items.append(f"Certificate for {name} not checked yet" if name else "A certificate is not checked yet")
        except Exception:
            log.warning("morning summary: certificates could not be read")
            items.append("Could not check certificates")
        try:
            data = await run_in_threadpool(pve_call, "GET", "/nodes/{node}/storage", HINT_DATASTORE) or []
            for store in [n for n in (normalize_storage(s) for s in data if isinstance(s, dict)) if n]:
                if store.get("used_pct") is not None and store["storage"] not in settings.storage_silent and store["used_pct"] >= settings.storage_warn_pct:
                    items.append(f'Disk "{store["storage"]}" at {round(store["used_pct"])}%')
        except Exception:
            log.warning("morning summary: storage could not be read")
            items.append("Could not check storage")
        try:
            view = load_bookmarks(bookmarks_file)
            unchecked = False
            for item in [link for group in view["groups"] for link in group["links"]] + view["services"]:
                key = status_key(item)
                if not key:
                    continue
                state = checker.status(key)
                if state == "down" and f"{item['name']} is not answering" not in items:
                    items.append(f"{item['name']} is not answering")
                elif state == "unchecked":
                    unchecked = True
            if unchecked:
                items.append("Could not check services yet (no check has finished since the start)")
        except Exception:
            log.warning("morning summary: services could not be read")
            items.append("Could not check services")
        return items

    async def morning_job() -> None:
        """Checks once a minute, sends at most one message a day, and never stops the app if a send fails."""
        while True:
            await asyncio.sleep(morning_tick_s)
            try:
                notifier = alerts_now()
                await morning.run_once(clock(), time.time(), morning_now(), morning_items,
                                       lambda title, body: notifier.deliver(title, body, priority="default", tags="sunrise"),
                                       morning_state)
            except Exception:
                log.exception("morning summary check failed; the app goes on")

    @app.get("/api/morning-summary")
    def get_morning_summary() -> dict[str, Any]:
        """Read-only. The morning summary setting and the last messages (names and numbers only)."""
        current = morning_now()
        return {"mode": current.mode, "time": current.at.strftime("%H:%M"), "log": morning_state.load()["log"]}

    @app.post("/api/ntfy/test")
    async def send_ntfy_test(request: Request):
        """Sends one test message to the ntfy topic, to check the setup. Admins only. The token is never returned."""
        require_admin(request)
        alerts = alerts_now()
        if not alerts.configured:
            return {"ok": False, "error": "NTFY_URL and NTFY_TOPIC are not set in Settings or .env"}
        return await alerts.test()

    @app.get("/api/pihole")
    async def get_pihole():
        """Read-only. Blocked ads and queries today and whether DNS is up, per Pi-hole. Old figures are marked stale."""
        reader = pihole_now()
        if not reader.hosts:
            return {"hosts": []}  # the card stays hidden until a Pi-hole has its token
        rows = await reader.read_all()
        entries = pihole.host_entries(card_env().get("PIHOLE_HOSTS", ""))
        # Every configured Pi-hole gets one DNS question, even one with no token (its figures show as not checked).
        answers = dict(zip([name for name, _ in entries],
                           await asyncio.gather(*(pihole.dns_answers(address) for _, address in entries))))
        return {"hosts": rows, "pair": pihole.pair_report(entries, answers, {r["name"]: r for r in rows})}

    def backup_targets() -> dict[str, Path]:
        """The data file for each name in a backup. Names in an archive are only ever matched against this list."""
        return {"people.json": Path(people_file), "bookmarks.json": Path(bookmarks_file), "chores.json": Path(chores_file),
                "events.json": Path(events_file), "smarthome.json": Path(smarthome_file),
                "restore_tests.json": Path(restore_tests_file)}

    def backup_counts() -> dict[str, Optional[int]]:
        counts: dict[str, Optional[int]] = {}
        for name, path in backup_targets().items():
            try:
                counts[name] = backup_archive.count_of(name, path.read_bytes())
            except (OSError, backup_archive.RestoreError):
                counts[name] = None  # missing or not in the expected shape: shown as "not readable" in the preview
        return counts

    async def backup_body(request: Request) -> bytes:
        if int(request.headers.get("content-length") or 0) > backup_archive.MAX_BYTES:
            raise HTTPException(status_code=413, detail="The file is too large to be a dashboard backup.")
        data = await request.body()
        if len(data) > backup_archive.MAX_BYTES:
            raise HTTPException(status_code=413, detail="The file is too large to be a dashboard backup.")
        return data

    @app.get("/api/backup/download")
    def backup_download(request: Request) -> Response:
        """Admin only. One archive of the dashboard's data files. Secrets, sessions and logs are left out."""
        require_admin(request)
        files = {name: path.read_bytes() for name, path in backup_targets().items() if path.exists()}
        keys = {field.key for field in config_fields.FIELDS}
        settings = {key: value for key, value in effective_env().items() if key in keys}
        name = f"homelab-data-{datetime.now():%Y-%m-%d}.zip"
        return Response(backup_archive.build(files, settings), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.post("/api/backup/inspect")
    async def backup_inspect(request: Request) -> dict[str, Any]:
        """Admin only. Reads the whole file and shows what a restore would do. Changes nothing."""
        require_admin(request)
        data = await backup_body(request)
        try:
            inspected = backup_archive.inspect(data)
        except backup_archive.RestoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"preview_id": inspected["preview_id"], "created": inspected["created"],
                "rows": backup_archive.preview_rows(inspected, backup_counts())}

    @app.post("/api/backup/restore")
    async def backup_restore(request: Request, preview: str = Query("")) -> dict[str, Any]:
        """Admin only. Restores only the file that was previewed (same checksum). Checks first; writes only if all pass."""
        require_admin(request)
        data = await backup_body(request)
        try:
            inspected = backup_archive.inspect(data)
            if not preview or not hmac.compare_digest(inspected["preview_id"], preview):
                raise backup_archive.RestoreError("The file is not the one that was previewed. Nothing was changed. Check the preview again.")
            written = await run_in_threadpool(backup_archive.restore, inspected, backup_targets())
        except backup_archive.RestoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"restored": written, "secrets": "Secrets are not in the file. Enter them again on the Settings tab."}

    def linux_now() -> tuple[linux_machines.LinuxMachineReader, list[str]]:
        env = card_env()
        machines, problems = linux_machines.parse_machines(env.get("LINUX_MACHINES", ""))
        read = ssh_runner or (lambda t, c, s: _run_ssh_capped(t, c, s, linux_machines.MAX_REPLY))
        reader = reader_for("linux-machines", tuple(machines),
                            lambda: linux_machines.LinuxMachineReader(machines, read))
        return reader, problems

    @app.get("/api/linux-machines")
    async def get_linux_machines():
        """Read-only. Standalone Linux machines over SSH (forced lab-report command): status, figures, age. Not available is null."""
        reader, problems = linux_now()
        wakeable = sorted(wake_macs_now(reader)[0])
        links = linux_machines.parse_links(card_env().get("LINUX_VM_LINKS", ""))  # machine name to VM name (#217)
        if not reader.machines:
            return {"machines": [], "problems": problems, "wakeable": wakeable, "links": links}
        return {"machines": await run_in_threadpool(reader.read_all), "problems": problems, "wakeable": wakeable, "links": links}

    def wake_macs_now(reader: linux_machines.LinuxMachineReader) -> tuple[dict[str, bytes], list[str]]:
        names = {name for name, _ in reader.machines}
        return wake.parse_wake_macs(card_env().get("LINUX_WAKE_MACS", ""), names)

    @app.post("/api/linux-machines/{name}/wake")
    def wake_linux_machine(name: str, request: Request) -> dict[str, Any]:
        """Admin only (#168). Sends one magic packet to the machine's MAC. 'sent' is not 'awake': the packet is not
        checked. Logged with who pressed it (#22)."""
        require_admin(request)
        reader, _ = linux_now()
        macs, _ = wake_macs_now(reader)
        if name not in macs:
            raise HTTPException(status_code=400, detail="No MAC address is set for this machine. Add one under Settings, Services.")

        def run() -> dict[str, Any]:
            try:
                wake.send_wake(macs[name], wake_sender)
            except OSError as exc:
                raise HTTPException(status_code=502, detail=f"The wake packet could not be sent: {exc.strerror or 'network error'}.")
            return {"ok": True, "name": name, "result": "sent"}

        return logged(request, f"Linux machine {name}", "wake", run)

    def host_report_folder() -> Path:
        """Where the hourly copy job puts the status and report. Read only (#181); HOST_REPORT_DIR overrides it."""
        if host_report_dir is not None:
            return Path(host_report_dir)
        return Path(os.environ.get("HOST_REPORT_DIR") or host_report.DEFAULT_DIR)

    @app.get("/api/host-report")
    async def get_host_report():
        """Read-only (#181). The copied status of the hosts: state per host and its entries, and the age of the copy."""
        return await run_in_threadpool(host_report.read_status, host_report_folder())

    @app.get("/api/host-report/page")
    async def get_host_report_page():
        """Read-only (#181). The copied HTML report, sent with a restrictive policy so it cannot run scripts or load anything."""
        body = await run_in_threadpool(host_report.read_page, host_report_folder())
        if body is None:
            raise HTTPException(status_code=404, detail="No host report copy found.")
        return Response(content=body, media_type="text/html; charset=utf-8", headers=host_report.PAGE_HEADERS)

    def nzbget_now() -> nzbget.NzbgetReader:
        env = card_env()
        config = (env.get("NZBGET_URL", ""), env.get("NZBGET_USERNAME", "").strip(), env.get("NZBGET_PASSWORD", ""))
        return reader_for("nzbget", config, lambda: nzbget.NzbgetReader(*config, transport=nzbget_transport))

    @app.get("/api/nzbget")
    async def get_nzbget():
        """Read-only. Download speed, queue size and time left from NZBGet. Old figures are marked stale."""
        reader = nzbget_now()
        if not reader.configured:
            return {"configured": False, "row": None}
        return {"configured": True, "row": await reader.read()}

    def speedtracker_now() -> speedtracker.SpeedtestTrackerReader:
        env = card_env()
        config = (env.get("SPEEDTEST_TRACKER_URL", ""), env.get("SPEEDTEST_TRACKER_TOKEN", ""))
        return reader_for("speedtracker", config, lambda: speedtracker.SpeedtestTrackerReader(*config, transport=speedtracker_transport))

    def github_now() -> github.GithubReader:
        token = github_token()
        zone = card_env().get("MORNING_SUMMARY_TZ", "")
        return reader_for("github", (token, zone), lambda: github.GithubReader(token, transport=github_transport, zone=zone))

    @app.get("/api/github")
    async def get_github():
        """Read-only, signed in only. Merges, pull requests and open issues across the owner's repos."""
        reader = github_now()
        if not reader.configured:
            return {"configured": False, "row": None}
        return {"configured": True, "row": await reader.read()}

    @app.get("/api/speedtest-tracker")
    async def get_speedtest_tracker():
        """Read-only. The newest internet speed test from Speedtest Tracker. Old figures are marked stale."""
        reader = speedtracker_now()
        plan = {"down_mbps": _plan_speed(card_env().get("SPEED_PLAN_DOWN_MBPS", "")),
                "up_mbps": _plan_speed(card_env().get("SPEED_PLAN_UP_MBPS", ""))}
        if not reader.configured:
            return {"configured": False, "url": "", "row": None, "plan": plan}
        return {"configured": True, "url": reader.url, "row": await reader.read(), "plan": plan}

    def arr_now() -> arr.ArrReader:
        env = card_env()
        config = tuple(env.get(k, "") for k in ("SONARR_URL", "SONARR_API_KEY", "RADARR_URL", "RADARR_API_KEY"))
        return reader_for("arr", config, lambda: arr.ArrReader(arr.apps_from_env(env), transport=arr_transport))

    # Only a good read is kept, for this long, and only for the same host, node and token. Any error, a missing
    # token or a changed setting clears it, so an old figure or an error never outlives the settings that gave it.
    updates_cache: dict[str, Any] = {"key": None, "at": 0.0, "row": None}

    def updates_key(target: PveHost) -> tuple[str, str, str, str]:
        # The secret is only hashed into the key: it is never stored as such, logged or returned.
        digest = hashlib.sha256(target.token_secret.encode()).hexdigest()
        return (target.host, target.node, target.token_id, digest)

    @app.get("/api/image-updates")
    def get_image_updates():
        """Read-only. Container images with a newer version in their registry. Checked about once a day per host,
        over the existing SSH: no image is pulled. IMAGE_UPDATE_CHECK=off turns the check off."""
        enabled = card_env().get("IMAGE_UPDATE_CHECK", "on").strip().lower() != "off"
        if not settings.podman_hosts:
            return {"configured": False, "enabled": enabled, "hosts": []}
        if not enabled:
            return {"configured": True, "enabled": False, "hosts": []}
        return {"configured": True, "enabled": True, "hosts": image_checker.read(settings.podman_hosts)["hosts"]}

    @app.get("/api/updates")
    def get_updates():
        """Read-only. Packages the Proxmox host would upgrade, security ones first. Nothing is installed or refreshed."""
        target = pve_target(None)
        if not (target.host and target.token_id and target.token_secret):
            updates_cache.update(key=None, at=0.0, row=None)
            return {"configured": False, "row": None}
        key = updates_key(target)
        fresh = time.monotonic() - updates_cache["at"] < UPDATES_CACHE_SECONDS
        if updates_cache["row"] is not None and updates_cache["key"] == key and fresh:
            return {"configured": True, "row": updates_cache["row"]}
        updates_cache.update(key=None, at=0.0, row=None)
        try:
            rows = pve_call("GET", "/nodes/{node}/apt/update", HINT_SYS_AUDIT)
        except HTTPException as exc:
            if exc.status_code == 503:
                return {"configured": False, "row": None}
            if exc.status_code == 403:
                # The token may lack the right to read the list; the Proxmox version rule is not verified here (see PR).
                row = {"ok": False, "error": "Can't check: the token cannot read the update list"}
            else:
                row = {"ok": False, "error": str(exc.detail)}
            return {"configured": True, "row": row}
        try:
            row = {"ok": True, "error": None, **updates.summarise(rows)}
        except updates.UpdatesError as exc:
            return {"configured": True, "row": {"ok": False, "error": str(exc)}}
        updates_cache.update(key=key, at=time.monotonic(), row=row)
        return {"configured": True, "row": row}

    def bindery_now() -> bindery.BinderyReader:
        env = card_env()
        config = (env.get("BINDERY_URL", ""), env.get("BINDERY_API_KEY", ""))
        return reader_for("bindery", config, lambda: bindery.BinderyReader(*config, transport=bindery_transport))

    @app.get("/api/bindery")
    async def get_bindery():
        """Read-only. Queued and stuck downloads, missing books and health warnings from Bindery. Old figures are marked stale."""
        reader = bindery_now()
        if not reader.configured:
            return {"configured": False, "row": None}
        return {"configured": True, "row": await reader.read()}

    @app.get("/api/arr")
    async def get_arr():
        """Read-only. Queued and stuck downloads, recent imports, missing items and warnings for Sonarr and Radarr."""
        reader = arr_now()
        if not reader.configured:
            return {"configured": False, "rows": []}
        return {"configured": True, "rows": await reader.read_all()}

    def plex_now() -> plex.PlexReader:
        env = card_env()
        config = (env.get("PLEX_URL", ""), env.get("PLEX_TOKEN", ""))
        return reader_for("plex", config, lambda: plex.PlexReader(*config, transport=plex_transport))

    @app.get("/api/plex")
    async def get_plex():
        """Read-only. Current streams and viewers, and item counts per library, from Plex. Old figures are marked stale."""
        reader = plex_now()
        if not reader.configured:
            return {"configured": False, "row": None}
        return {"configured": True, "row": await reader.read()}

    def media_now(service: str) -> Any:
        kind, url_key, secret_key, user_key = media.SERVICES[service]
        env = card_env()
        config = (env.get(url_key, ""), env.get(secret_key, ""), env.get(user_key, "") if user_key else "")
        return reader_for(service, config, lambda: kind(*config, transport=(media_transports or {}).get(service)))

    def media_route(service: str) -> None:
        async def get_media():
            """Read-only figures from one media service. Old figures are marked stale."""
            reader = media_now(service)
            if not reader.configured:
                return {"configured": False, "row": None}
            return {"configured": True, "row": await reader.read()}

        app.get(f"/api/{service}")(get_media)

    for service in media.SERVICES:
        media_route(service)

    async def history_sampler() -> None:
        """Every few minutes, keep the numbers the trend lines show. A failed read is skipped, never stored."""
        while True:
            try:
                now = time.time()
                nz = nzbget_now()
                sp = speedtracker_now()
                ar = arr_now()
                cal = media_now("calibre")
                nzbget_row = await nz.read() if nz.configured else None
                speed = {"row": await sp.read()} if sp.configured else None
                arr_rows = await ar.read_all() if ar.configured else []
                calibre_row = await cal.read() if cal.configured else None
                lin = linux_now()[0]
                linux_rows = await run_in_threadpool(lin.read_all) if lin.machines else []
                await run_in_threadpool(service_history.record_readings, trend_log, now, nzbget=nzbget_row,
                                        speedtracker=speed, arr_rows=arr_rows, calibre=calibre_row, linux_rows=linux_rows)
                cap = history_cap.cap_bytes(card_env().get("HISTORY_CAP_MB"))
                alert_log.max_bytes = change_store.max_bytes = cap
                settings_cap = history_cap.cap_bytes(card_env().get("SETTINGS_HISTORY_CAP_MB"), default_mb=0)
                if settings_db is not None and settings_cap:
                    culled_settings = await run_in_threadpool(settings_db.prune_history, settings_cap)
                    if culled_settings:
                        log.info("settings change history: %d oldest changes removed to stay under the size cap", culled_settings)
                culled = await run_in_threadpool(trend_log.prune, now, cap)
                if culled:
                    log.info("service history: %d points removed to stay under the size cap", culled)
            except Exception:
                log.warning("service history sample failed; trying again")
            await asyncio.sleep(service_history.SAMPLE_SECONDS)

    async def container_history_sampler() -> None:
        """Every five minutes, keep each app container's memory, CPU, disk and network for the container history
        pop-up (#196, #224). It reads the hosts itself, so it does not need an open page. A host that fails is
        skipped: nothing is stored for it, so it shows as a gap, not as zero."""
        while True:
            try:
                now = time.time()
                memory_log.cap_bytes = container_history.cap_mb(card_env().get("CONTAINER_HISTORY_CAP_MB")) * 1024 * 1024
                for name, target in list(settings.podman_hosts.items()):
                    try:
                        out = await run_in_threadpool(run_ssh, target, PODMAN_SAMPLE_CMD, HOST_QUERY_TIMEOUT)
                        readings = container_history.readings_from_output(out)
                    except Exception:
                        continue
                    await run_in_threadpool(memory_log.record, name, readings, now)
                await run_in_threadpool(memory_log.cull, time.time())
            except Exception:
                log.warning("container history sample failed; trying again")
            await asyncio.sleep(container_history.SAMPLE_SECONDS)

    async def internet_sampler() -> None:
        """Every minute, when addresses are set: one connection attempt each, and only changes are kept."""
        while True:
            try:
                try:
                    targets = internet_outages.parse_targets(card_env().get("INTERNET_CHECK_TARGETS", ""))
                except ValueError:
                    targets = []
                    log.warning("internet check addresses are not valid; no checks until they are fixed")
                if not targets:
                    # Checks are off: an open outage can no longer be followed, so it is dropped (#167 review).
                    await run_in_threadpool(outage_log.drop_open)
                    outage_monitor.clear()
                else:
                    if outage_monitor and outage_monitor.get("targets") != targets:
                        await run_in_threadpool(outage_log.drop_open)  # the addresses changed: that outage is not known to be the same
                    if outage_monitor.get("targets") != targets:
                        outage_monitor.update(targets=targets, monitor=internet_outages.Monitor(outage_log, targets))
                    monitor = outage_monitor["monitor"]
                    await run_in_threadpool(monitor.run, int(time.time()))
                    culled = await run_in_threadpool(outage_log.prune, time.time(), history_cap.cap_bytes(card_env().get("HISTORY_CAP_MB")))
                    if culled:
                        log.info("internet outage history: %d outages removed to stay under the size cap", culled)
            except Exception:
                log.warning("internet check failed; trying again")
            await asyncio.sleep(60)

    @app.get("/api/container-history")
    async def get_container_history(host: str = Query(""), name: str = Query(""), window: str = Query("day", alias="range")):
        """Read-only, needs sign-in. Memory, CPU, disk and network of one app container over a range (#196, #224).
        Gaps are points with no value, shown as "no data"."""
        if window not in container_history.RANGES:
            raise HTTPException(status_code=400, detail="Use hour, day, week, month or year")
        if host not in settings.podman_hosts:
            raise HTTPException(status_code=404, detail="Unknown container host")
        if not container_history.valid_name(name):
            raise HTTPException(status_code=400, detail="Unknown container name")
        points = await run_in_threadpool(memory_log.query_metrics, host, name, container_history.RANGES[window], time.time())
        view = container_history.history_view(host, name, window, points)
        view["cap_mb"] = container_history.cap_mb(card_env().get("CONTAINER_HISTORY_CAP_MB"))
        return view

    @app.get("/api/internet-outages")
    async def get_internet_outages():
        """Read-only, needs sign-in (not in PUBLIC_API). Whether the line is up or down, and the outages of the last 30 days."""
        now = time.time()
        try:
            targets = internet_outages.parse_targets(card_env().get("INTERNET_CHECK_TARGETS", ""))
        except ValueError:
            return {"configured": False, "error": "The internet check addresses in Settings are not valid.", **internet_outages.state_of(outage_log, now, None)}
        monitor = outage_monitor.get("monitor")
        current = monitor if monitor and outage_monitor.get("targets") == targets else None
        last = current.last_check if current else None
        failing = current.failing if current else 0
        data = await run_in_threadpool(internet_outages.state_of, outage_log, now, last, failing)
        return {"configured": bool(targets), "targets": targets, "error": None, **data}

    @app.get("/api/service-history")
    async def get_service_history():
        """Read-only. Kept numbers for the Services trend lines. No secrets, titles or file names are stored."""
        now = time.time()
        series = {name: {"label": label, "points": await run_in_threadpool(trend_log.points, name, now)}
                  for name, (label, _) in service_history.SERIES.items()}
        return {"keep_days": service_history.KEEP_DAYS, "sample_minutes": service_history.SAMPLE_SECONDS // 60,
                "series": series}

    @app.get("/api/linux-history")
    async def get_linux_history():
        """Read-only, needs sign-in (not in PUBLIC_API). The kept CPU and memory numbers of each Linux machine, 24 hours."""
        now = time.time()
        reader, _ = linux_now()
        out = {}
        for machine in reader.machines:
            name = machine[0]
            cpu, mem = service_history.linux_series("cpu", name), service_history.linux_series("mem", name)
            if cpu is None or mem is None:
                continue
            out[name] = {"cpu": await run_in_threadpool(trend_log.points, cpu, now),
                         "mem": await run_in_threadpool(trend_log.points, mem, now)}
        return {"window_hours": service_history.LINUX_WINDOW // 3600, "sample_minutes": service_history.SAMPLE_SECONDS // 60,
                "machines": out}

    @app.get("/api/certificates")
    async def list_certificates():
        """Read-only. Days left on the certificates of Proxmox and the https bookmarks, from the last daily check."""
        return {"items": certs.rows(settings.cert_warn_days, settings.cert_bad_days), "checked_age": certs.checked_age(),
                "local_ca": await run_in_threadpool(local_ca.summary, local_ca_file)}

    @app.get("/api/local-ca/download")
    async def download_local_ca():
        """Read-only. The local certificate authority as DER, saved as a .crt file. Nothing is returned when none is set."""
        der = await run_in_threadpool(local_ca.download, local_ca_file)
        if der is None:
            return JSONResponse({"detail": "No local certificate authority is set."}, status_code=404)
        return Response(der, media_type="application/x-x509-ca-cert",
                        headers={"Content-Disposition": f'attachment; filename="{local_ca.DOWNLOAD_NAME}"', "Cache-Control": "no-store"})

    @app.put("/api/local-ca")
    async def save_local_ca(request: Request):
        """Body: {"pem": "..."}, the public root certificate. Admins only. A private key is refused and nothing is written."""
        require_admin(request)
        body = await read_json(request, local_ca.MAX_BYTES + 1024)
        pem = body.get("pem")
        if not isinstance(pem, str):
            return JSONResponse({"detail": "Paste the certificate text, or choose a file."}, status_code=400)
        try:
            info = await run_in_threadpool(local_ca.save, local_ca_file, pem)
        except local_ca.LocalCAError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({"detail": "The certificate could not be saved. Check that the dashboard's data folder is writable."}, status_code=500)
        return {**info, "download_name": local_ca.DOWNLOAD_NAME}

    @app.get("/api/certificates/download")
    async def download_certificate(address: str = Query(max_length=300), chain: bool = False):
        """Read-only. The public certificate from the last daily check, as PEM. Only pages on the list are answered; nothing is connected to."""
        found = certs.download(address, chain)
        if found is None:
            return JSONResponse({"detail": "No certificate was read for that page on the last check."}, status_code=404)
        name, body = found
        return Response(body, media_type="application/x-pem-file",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    def backup_reader_for(host: Optional[str]) -> backups.BackupReader:
        if host not in backup_readers:
            backup_readers[host] = backups.BackupReader(lambda path, h=host: pve_call("GET", path, HINT_SYS_AUDIT, host=h))
        return backup_readers[host]

    def skipped_on(host: Optional[str]) -> frozenset[int]:
        return frozenset(vmid for h, vmid in settings.backup_skip_vms if h == host)

    def extra_host_backups(name: str) -> list[dict[str, Any]]:
        """Backups on one PVE_EXTRA_HOSTS host. If that host cannot be read, it is unknown: never OK, never missing."""
        try:
            data = pve_call("GET", "/nodes/{node}/qemu", HINT_SYS_AUDIT, host=name) or []
            rows = backup_reader_for(name).read(
                sorted(vm["vmid"] for vm in data), skipped_on(name),
                settings.backup_warn_days, settings.backup_bad_days, time.time(),
            )
        except (HTTPException, ValueError, KeyError, TypeError):
            return [{"vmid": None, "state": "unknown", "age": None, "failed_age": None, "running": False, "host": name}]
        return [{**row, "host": name} for row in rows]

    @app.get("/api/backups")
    def list_backups():
        """Read-only. How old each VM's last good backup is, from Proxmox's backup tasks and their logs.
        The main host's rows have host None; each PVE_EXTRA_HOSTS host's rows say their host."""
        with backup_lock:  # one reader at a time; the others get its answer
            if backup_cache and time.monotonic() < backup_cache["until"]:
                read_for = time.monotonic() - backup_cache["at"]
                return {"items": [_older(row, read_for) for row in backup_cache["items"]]}
            data = pve_call("GET", "/nodes/{node}/qemu", HINT_SYS_AUDIT) or []
            containers, _ = read_lxc()  # vzdump backs these up too; a refused read is shown by the VM list
            try:
                items = backup_reader_for(None).read(
                    sorted([vm["vmid"] for vm in data] + [ct["vmid"] for ct in containers]), skipped_on(None),
                    settings.backup_warn_days, settings.backup_bad_days, time.time(),
                )
            except (ValueError, KeyError, TypeError):
                raise HTTPException(status_code=502, detail=causes.unexpected_reply(causes.PROXMOX).text)
            items = [{**row, "host": None} for row in items]
            for extra in settings.extra_pve_hosts:
                items += extra_host_backups(extra.name)
            # An unfinished answer is asked for again sooner.
            keep = 15 if any(row["state"] == "unknown" for row in items) else BACKUP_CACHE_SECONDS
            now = time.monotonic()
            backup_cache.update(items=items, at=now, until=now + keep)
            return {"items": items}

    restore_store = restore_tests.RestoreTestStore(restore_tests_file)

    @app.post("/api/jobs/restore-test")
    async def record_restore_test(request: Request) -> dict[str, Any]:
        """Signed in only (#133 step 3). Records a restore test by hand for a listed backup job or item.
        The name is the signed-in person's; the request cannot set it. The action is written to the activity log."""
        person = signed_in(request)
        if person is None:
            raise HTTPException(status_code=401, detail="Sign in to record a restore test.")
        body = await read_json(request, 4096)
        try:
            listed = jobs.load_jobs(jobs_file)
        except jobs.JobsError as exc:
            raise HTTPException(status_code=503, detail=f"{exc}. Nothing was saved.")
        try:
            key, record = restore_tests.check_request(body, listed or [], date.today(), time.time())
        except restore_tests.RestoreTestError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message)
        record["who"] = person["name"]
        entry = action_started(request, f"Restore test {key}", "record")
        try:
            await run_in_threadpool(restore_store.save, key, record)
        except restore_tests.RestoreTestError as exc:
            failure = HTTPException(status_code=exc.status, detail=exc.message)
            action_finished(entry, failure)
            raise failure
        action_finished(entry)
        return {"saved": key}

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        """Read-only. The backup jobs and automations in backup_jobs.json, with the results that can be read."""
        try:
            listed = jobs.load_jobs(jobs_file)
        except jobs.JobsError as exc:
            return {"configured": True, "error": str(exc), "jobs": []}
        if listed is None:
            return {"configured": False, "error": None, "jobs": []}
        all_rows = None
        if any(job["source"] == jobs.PROXMOX for job in listed):
            try:
                all_rows = list_backups()["items"]
            except HTTPException:
                pass  # shown as old data
        now = time.time()
        entries, status_problem = jobs.load_status(job_status_file, now)
        manual, manual_problem = restore_store.load()  # the dashboard's own restore tests (#133 step 3)
        unread = manual_problem is not None
        main_live = {}
        if any(job["source"] == jobs.PROXMOX and job["host"] is None for job in listed):
            main_live = {**jobs.proxmox_status(jobs.host_rows(all_rows, None)), **proxmox_runs(all_rows is not None)}
        out = []
        for job in listed:
            if job["source"] != jobs.PROXMOX:
                out.append(jobs.with_status(job, entries, now, manual, unread))
                continue
            if job["host"] is None:
                live = main_live
            else:  # #54: an extra host's VMs; its schedule and runs are not read here
                live = {**jobs.proxmox_status(jobs.host_rows(all_rows, job["host"])),
                        "schedule": None, "retention": None, "next_run": None, "last_run": None}
            # A schedule Proxmox refuses to give is said to be unread; the hand-written one is not passed off as it.
            schedule = live["schedule"]
            if schedule is None:
                schedule = f"Not read (listed: {job['schedule']})" if job["schedule"] else "Not read"
            out.append(jobs.with_restore({**job, **live, "schedule": schedule}, entries, now, manual, unread))
        for position, row in enumerate(out):  # the position in backup_jobs.json; the log URL uses it (#219)
            row["index"] = position
        return {"configured": True, "error": None, "jobs": out,
                "status_read": entries is not None, "status_problem": status_problem}

    def saved_log(name: str, entry: Any, entries: dict[str, Any]) -> dict[str, Any]:
        """The log a lab script saved for one job or item's last run (job-status.json names the file; see README).
        A refusal is said in ``message``, never raised, so one item cannot hide the others."""
        no_log = {"name": name, "log": None, "truncated": False, "task": None,
                  "message": job_logs.no_log_message(entry, time.time())}
        if not isinstance(entry, dict) or entry.get("log_file") is None:
            return no_log
        lines, reason = job_logs.read_job_log(job_logs_dir, entry.get("log_file"))
        if reason == "missing":
            return {**no_log, "message": "No log has been saved for the last run yet."}
        if reason:
            return {**no_log, "message": "The saved log could not be read"}
        shown, cut = job_logs.clean(lines)
        last, ok = entry.get("last_run"), entry.get("ok")
        started = last if type(last) in (int, float) and 0 < last < 1e11 else None
        return {"name": name, "log": shown, "truncated": cut, "message": None,
                "task": {"started": started, "ended": None,
                         "status": "OK" if ok is True else "Failed" if ok is False else "", "running": False}}

    def saved_job_log(job: dict[str, Any]) -> dict[str, Any]:
        """The log for a job without items. A group gets one entry per item, each with its own saved log (#283)."""
        entries, problem = jobs.load_status(job_status_file, time.time())
        if problem:
            raise HTTPException(status_code=503, detail=problem)
        entries = entries or {}
        if job["items"]:
            rows = []
            for item in job["items"]:
                entry = entries.get(f"{job['name']}/{item['name']}")
                status = jobs.entry_status(entry, time.time())
                reply = saved_log(item["name"], entry, entries)
                rows.append({**reply, "status": status["words"], "state": status["state"], "age": status["age"], "result": status["result"]})
            return {"name": job["name"], "log": None, "truncated": False, "task": None, "message": None, "items": rows}
        return saved_log(job["name"], entries.get(job["name"]), entries)

    @app.get("/api/jobs/{index}/log")
    def job_log(index: int) -> dict[str, Any]:
        """Read-only. The log of the newest backup run of a Proxmox job (#219). Secret-looking lines are
        removed and only the newest lines are returned. A job without a log says so."""
        try:
            listed = jobs.load_jobs(jobs_file)
        except jobs.JobsError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if not listed or not 0 <= index < len(listed):
            raise HTTPException(status_code=404, detail="Unknown job")
        job = listed[index]
        if job["source"] != jobs.PROXMOX:
            return saved_job_log(job)
        try:
            tasks = backups.valid_tasks(pve_call("GET", "/nodes/{node}/tasks?typefilter=vzdump&source=all&limit=20", HINT_SYS_AUDIT))
        except (HTTPException, ValueError):
            raise HTTPException(status_code=503, detail="The backup task list could not be read")
        if not tasks:
            return {"name": job["name"], "log": None, "truncated": False, "task": None,
                    "message": "No backup run is listed yet."}
        task = tasks[0]
        upid = quote(task["upid"], safe="")
        try:  # every page, so the newest lines are the real end of the run
            rows = job_logs.read_all(lambda start, limit: pve_call(
                "GET", f"/nodes/{{node}}/tasks/{upid}/log?start={start}&limit={limit}", HINT_SYS_AUDIT))
        except HTTPException:
            raise HTTPException(status_code=503, detail="The log of the newest run could not be read")
        except job_logs.TooLong:
            raise HTTPException(status_code=503, detail="The log of the newest run is too long to show")
        shown, cut = job_logs.clean(row.get("t") if isinstance(row, dict) else None for row in rows)
        ended = task.get("endtime")
        return {"name": job["name"], "log": shown, "truncated": cut, "message": None,
                "task": {"started": task["starttime"], "ended": ended, "status": task.get("status") or "",
                         "running": backups.is_running(task)}}

    def proxmox_runs(tasks_allowed: bool) -> dict[str, Any]:
        """Schedule, retention, next and last run of the VM backups. Read-only; what is refused is left out."""
        try:
            plan = jobs.proxmox_plan(pve_call("GET", "/cluster/backup", HINT_SYS_AUDIT))
        except HTTPException:
            plan = jobs.proxmox_plan(None)
        last = None
        if tasks_allowed:  # without the permission Proxmox leaves tasks out instead of refusing
            try:
                last = jobs.proxmox_last_run(backups.valid_tasks(
                    pve_call("GET", "/nodes/{node}/tasks?typefilter=vzdump&source=all&limit=20", HINT_SYS_AUDIT)), time.time())
            except (HTTPException, ValueError):
                pass
        return {**plan, "last_run": last}

    @app.get("/api/history/host")
    def host_history(window: Literal["hour", "day", "week"] = Query("hour", alias="range"), host: str = Query("")):
        """Read-only. Host CPU, memory, I/O wait and network over the chosen window, from Proxmox's history.
        host picks one PVE_EXTRA_HOSTS host (#354); empty or "default" is the main host."""
        target = host or None
        avg = pve_call("GET", f"/nodes/{{node}}/rrddata?timeframe={window}&cf=AVERAGE", HINT_SYS_AUDIT, host=target) or []
        mx = pve_call("GET", f"/nodes/{{node}}/rrddata?timeframe={window}&cf=MAX", HINT_SYS_AUDIT, host=target) or []
        status = pve_call("GET", "/nodes/{node}/status", HINT_SYS_AUDIT, host=target) or {}
        return history.build_history("host", pve_target(target).node, "online", window, avg, mx, history.host_live(status))

    @app.get("/api/history/vms/{vmid}")
    def vm_history(vmid: int, window: Literal["hour", "day", "week"] = Query("hour", alias="range"),
                   kind: Literal["vm", "lxc"] = Query("vm", alias="type")):
        """Read-only. One VM's CPU, memory, disk and network over the chosen window."""
        if vmid < 1:
            raise HTTPException(status_code=400, detail="VM ID must be a positive number")
        base = f"/nodes/{{node}}/{'lxc' if kind == 'lxc' else 'qemu'}/{vmid}"
        avg = pve_call("GET", f"{base}/rrddata?timeframe={window}&cf=AVERAGE", HINT_SYS_AUDIT) or []
        mx = pve_call("GET", f"{base}/rrddata?timeframe={window}&cf=MAX", HINT_SYS_AUDIT) or []
        status = pve_call("GET", f"{base}/status/current", HINT_SYS_AUDIT) or {}
        name = status.get("name") or f"vm-{vmid}"
        return history.build_history("vm", name, status.get("status") or "unknown", window, avg, mx, history.vm_live(status))

    def host_targets() -> list[tuple[str, Optional[str], str]]:
        """Each Proxmox host as (key, pve_call host, node label): the main host, then each PVE_EXTRA_HOSTS host (#356)."""
        return [(DEFAULT_PVE_HOST, None, settings.pve_node)] + [(item.name, item.name, item.name) for item in settings.extra_pve_hosts]

    def per_host(read) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Runs read(target, label) for every host and tags each item with its host. Returns (items, hosts). A host that
        fails says why in its own entry; the other hosts still show (#356)."""
        items: list[dict[str, Any]] = []
        hosts: list[dict[str, Any]] = []
        first_error: Optional[HTTPException] = None
        for key, target, label in host_targets():
            entry: dict[str, Any] = {"key": key, "name": label, "ok": True, "error": None}
            try:
                rows = read(target, label)
            except HTTPException as exc:
                entry.update(ok=False, error=str(exc.detail))
                first_error = first_error or exc
            else:
                items.extend({**r, "host": key, "host_name": label} for r in rows)
            hosts.append(entry)
        if first_error is not None and not items and all(not h["ok"] for h in hosts):
            raise first_error  # every host failed: the same status and reason as before, for one host or many
        return items, hosts

    @app.get("/api/disks")
    def list_disks():
        """Read-only. Lists every disk Proxmox returns for each host; nothing is hard-coded."""
        def read(target, label):
            # include-partitions=1 adds each partition as its own entry (type "partition", parent = disk path).
            data = pve_call("GET", "/nodes/{node}/disks/list?include-partitions=1", HINT_SYS_AUDIT, host=target) or []
            rows = [d for d in data if isinstance(d, dict)]
            parts: dict[str, list[dict[str, Any]]] = {}
            for d in rows:
                if d.get("type") == "partition" and d.get("parent"):
                    parts.setdefault(str(d["parent"]), []).append(d)
            disks = [d for d in rows if d.get("type") != "partition"]
            return [normalize_disk(d, parts.get(str(d.get("devpath")), [])) for d in disks]
        items, hosts = per_host(read)
        return {"items": items, "hosts": hosts}

    smart_cache: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]], float]] = {}

    def smart_of(device: str, target: Optional[str]) -> dict[str, Any]:
        """One disk's SMART reading. "access" says why there is no value: refused (403, a permission), failed (any other
        error, such as a timeout), or no_value (the read worked but had no temperature or hours). Never a guess.
        `device` is the full path (/dev/sda); Proxmox answers HTTP 400 to a bare name (#19)."""
        try:
            payload = pve_call("GET", f"/nodes/{{node}}/disks/smart?disk={quote(device, safe='/')}", HINT_SYS_AUDIT, host=target)
        except HTTPException as exc:
            access = "refused" if exc.status_code == 403 else "failed"
            return {**smart_health.not_reported(str(exc.detail)), "access": access}
        reading = smart_health.parse(payload)
        return {**reading, "access": "ok" if reading["state"] == "ok" else "no_value"}

    def smart_read(target: Optional[str], label: str) -> list[dict[str, Any]]:
        """One host's SMART readings. Kept for 30 minutes per host, so the disks are not asked on every refresh. Each
        read may wake a spun-down disk; that is not verified on these disks. A host where every read failed is not kept;
        one with any failed read is kept for a minute only."""
        cache_key = (target or DEFAULT_PVE_HOST, settings.pve_host, label)
        cached = smart_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < cached[2]:
            return cached[1]
        listed = pve_call("GET", "/nodes/{node}/disks/list", HINT_SYS_AUDIT, host=target) or []
        items: list[dict[str, Any]] = []
        for d in listed:
            if not isinstance(d, dict) or d.get("type") == "partition":
                continue
            device = d.get("devpath") or None
            kind = smart_health.disk_kind(d.get("type"), d.get("model"))
            limit = smart_health.limit_for(kind)
            # Proxmox's own rule for the disk parameter of disks/smart (pve-storage API2/Disks.pm)
            if not (isinstance(device, str) and re.fullmatch(r"/dev/[a-zA-Z0-9/]+", device)):
                reading = {**smart_health.not_reported("Disk path is not usable"), "access": "unusable"}
            else:
                reading = smart_of(device, target)
            items.append({"device": device, "kind": kind, "limit_c": limit, "health": d.get("health") or None,
                          "temperature_state": smart_health.temperature_state(reading.get("temperature_c"), limit),
                          **reading})
        failed = [i for i in items if i["access"] == "failed"]
        if not (items and len(failed) == len(items)):
            keep_seconds = 60 if failed else 1800  # a partly failed result is tried again within a minute
            smart_cache[cache_key] = (time.monotonic(), items, keep_seconds)
        return items

    @app.get("/api/disks/smart")
    def disk_smart():
        """Read-only. Temperature, power-on hours and error counts per disk, for each host."""
        items, hosts = per_host(smart_read)
        return {"items": items, "hosts": hosts, "checked_at": datetime.now(timezone.utc).isoformat()}

    drive_state = drive_alerts.DriveState()

    async def drive_check() -> None:
        """Reads the drives through the same cached disk_smart call the page uses (#19), and sends one ntfy
        message per change in a drive's problems. A failed read changes nothing, and a change is kept only once
        its message was delivered, so a failed send is tried again at the next check."""
        try:
            result = await asyncio.to_thread(disk_smart)
        except Exception as exc:  # Proxmox not set up or not answering: keep the last known state
            log.info("drive check skipped: %s", exc.__class__.__name__)
            return
        for change in drive_state.apply(drive_alerts.readings_from(result["items"], DEFAULT_PVE_HOST)):
            alerts = alerts_now()
            if not alerts.configured:
                continue
            device = change["device"]
            if change["event"] == "down":
                title, priority, tags = f"Drive {device} needs attention", "high", "warning"
                message = f"{device}: {change['text']}"
            else:
                title, priority, tags = f"Drive {device} is back within limits", "default", "white_check_mark"
                message = f"{device} is {change['text']}."
            sent, reason = await alerts.deliver(title, message, priority=priority, tags=tags)
            alert_log.record(f"Drive {device}", change["event"], sent, reason)  # never raises
            if sent:
                drive_state.confirm(change)

    async def drive_watch() -> None:
        await asyncio.sleep(60)  # not at start-up, when the page is still loading
        while True:
            await drive_check()
            await asyncio.sleep(drive_alerts.DRIVE_INTERVAL)

    app.state.drive_check = drive_check  # tests run one drive check without waiting

    forecast_cache: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}

    def forecast_of(path: str, hint: str, used_key: str, total_key: str, target: Optional[str]) -> dict[str, Any]:
        """One forecast, or "not_checked" with the reason when the history cannot be read."""
        try:
            rows = pve_call("GET", f"{path}?timeframe=month&cf=AVERAGE", hint, host=target)
        except HTTPException as exc:
            return {"state": "not_checked", "days": None, "basis_days": 0, "reason": str(exc.detail)}
        return diskforecast.forecast(diskforecast.points(rows if isinstance(rows, list) else [], used_key, total_key))

    def forecast_read(target: Optional[str], label: str) -> dict[str, Any]:
        """One host's forecasts, kept for 30 minutes. A result with any failed read is tried again next time."""
        cache_key = (target or DEFAULT_PVE_HOST, settings.pve_host, label)
        cached = forecast_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 1800:
            return cached[1]
        system = forecast_of("/nodes/{node}/rrddata", HINT_SYS_AUDIT, "rootused", "roottotal", target)
        pools: dict[str, dict[str, Any]] = {}
        try:
            listed = pve_call("GET", "/nodes/{node}/storage", HINT_DATASTORE, host=target) or []
            listed_ok = True
        except HTTPException:
            listed, listed_ok = [], False  # pools are unknown, not empty
        for item in listed:
            name = str(item.get("storage") or "") if isinstance(item, dict) else ""
            if name and item.get("active"):
                pools[name] = forecast_of(f"/nodes/{{node}}/storage/{quote(name, safe='')}/rrddata",
                                          HINT_DATASTORE, "used", "total", target)
        result = {"system": system, "pools": pools, "pools_listed": listed_ok}
        failed = (not listed_ok or system["state"] == "not_checked"
                  or any(p["state"] == "not_checked" for p in pools.values()))
        if not failed:
            forecast_cache[cache_key] = (time.monotonic(), result)
        return result

    @app.get("/api/disks/forecast")
    def disk_forecast():
        """Read-only. When the system disk and each pool will be full, for each host. Kept for 30 minutes."""
        hosts: list[dict[str, Any]] = []
        for key, target, label in host_targets():
            entry: dict[str, Any] = {"key": key, "name": label, "ok": True, "error": None}
            try:
                entry.update(forecast_read(target, label))
            except HTTPException as exc:
                entry.update(ok=False, error=str(exc.detail), system=None, pools={}, pools_listed=False)
            hosts.append(entry)
        main = hosts[0]  # the main host also stays at the top level, as before
        return {"system": main.get("system"), "pools": main.get("pools", {}), "pools_listed": main.get("pools_listed", False),
                "hosts": hosts}

    @app.get("/api/storage")
    def list_storage():
        """Read-only. Proxmox lists only the storage this token can audit, for each host."""
        def read(target, label):
            data = pve_call("GET", "/nodes/{node}/storage", HINT_DATASTORE, host=target) or []
            return [n for n in (normalize_storage(s) for s in data if isinstance(s, dict)) if n]
        items, hosts = per_host(read)
        message = None
        if not items:
            message = (
                "No storage is visible to this token. The token needs Datastore.Audit on /storage, "
                "and only storage it can audit is listed."
            )
        return {"items": items, "hosts": hosts, "message": message}

    activity = ActionLog(activity_file)

    def action_started(request: Request, target: str, action: str) -> Optional[str]:
        """Writes the start of an action before it is sent (#22). If it cannot be written, nothing is sent."""
        person = signed_in(request)
        activity.set_max_bytes(config_fields.activity_cap_bytes(card_env().get("ACTIVITY_LOG_CAP_MB")))
        activity.prune_if_due()
        try:
            return activity.begin(person["name"] if person else None, target, action)
        except ActivityError as exc:
            raise HTTPException(status_code=503, detail=f"{exc} Nothing was done.")

    def action_finished(entry: Optional[str], failure: Optional[BaseException] = None) -> None:
        """Writes the result. The detail of a failure is the server's own message, never a token or a request."""
        if entry is None:
            return
        if failure is None:
            activity.finish(entry, True, "Done")
            return
        detail = getattr(failure, "detail", None) or getattr(failure, "message", None)
        activity.finish(entry, False, f"Failed: {detail}" if detail else "Failed: unexpected error, see the server log")

    def logged(request: Request, target: str, action: str, run: Callable[[], Any]) -> Any:
        entry = action_started(request, target, action)
        try:
            result = run()
        except Exception as exc:
            action_finished(entry, exc)
            raise
        action_finished(entry)
        return result

    @app.get("/api/activity")
    def list_activity(request: Request, who: Optional[str] = None, target: Optional[str] = None,
                      day_from: Optional[str] = None, day_to: Optional[str] = None):
        """The action log, newest first. Admins only: it shows who did what. Dates are YYYY-MM-DD, both days included."""
        require_admin(request)
        try:
            lo, hi = day_epoch(day_from), day_epoch(day_to)
        except ActivityError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        items = activity.entries(who=who, target=target, day_from=lo,
                                 day_to=(hi + 86400) if hi is not None else None, limit=ACTIVITY_VIEW_LIMIT)
        # The page filters only what it received, so it must know when older entries were cut off.
        return {"items": items, "limit": ACTIVITY_VIEW_LIMIT, "truncated": len(items) >= ACTIVITY_VIEW_LIMIT}

    @app.post("/api/vms/{vmid}/{action}")
    def control_vm(vmid: int, action: Literal["start", "stop", "shutdown", "reboot"], request: Request, host: str = DEFAULT_PVE_HOST):
        def run() -> dict[str, Any]:
            data = pve_call("POST", f"/nodes/{{node}}/qemu/{vmid}/status/{action}", HINT_VM, host=host)
            real_stop_cache.pop((host, vmid), None)  # the task history changed: read it again next time (#277)
            return {"ok": True, "vmid": vmid, "action": action, "host": host, "task": data}
        return logged(request, f"VM {vmid} on {host}", action, run)

    @app.get("/api/containers")
    def list_containers(request: Request, fresh: bool = False):
        """Each container host's last good list at once, refreshed in the background (#139). `fresh=1` reads every
        host before answering. A host that cannot be read keeps its last list and says so."""
        hosts = settings.podman_hosts
        if not hosts:
            return {"hosts": [], "generated_at": _now(), "refreshing": False}
        data = container_cache.read(hosts, wait_all=fresh)
        latest = stopped_by_lookup(request)
        # Copies, so the cached list never carries who stopped what (#22). The exit time is used for admins'
        # stopped-by line only and is removed from every answer (#277).
        copies = []
        for host in data["hosts"]:
            items = []
            for c in host.get("containers", []):
                exited_at = c.get("exited_at")
                item = {k: v for k, v in c.items() if k != "exited_at"}
                if latest is not None and item.get("status") != "running":
                    found = stop_info_for(latest, f"Container {item['name']} on {host['host']}", exited_at)
                    if found:
                        item["stopped_by"] = found
                items.append(item)
            copies.append({**host, "containers": items})
        return {"hosts": copies, "refreshing": data["refreshing"], "generated_at": _now()}

    @app.get("/api/cleanup")
    def list_cleanup():
        """Clean-up candidates, read-only. Each podman host and the libvirt host is read in parallel; one that
        cannot be read says "not checked" with its reason and the others still show."""
        hosts = settings.podman_hosts
        now = time.time()
        executor = ThreadPoolExecutor(max_workers=min(8, len(hosts) + 1))
        futures: dict[str, Any] = {
            name: executor.submit(cleanup.query_podman_host, name, target, run_ssh, now, settings.cleanup_days,
                                  settings.cleanup_keep, HOST_QUERY_TIMEOUT)
            for name, target in hosts.items()
        }
        if settings.libvirt_host:
            futures["libvirt"] = executor.submit(cleanup.query_libvirt, settings.libvirt_host, run_ssh, now,
                                                 settings.cleanup_days, settings.cleanup_keep,
                                                 settings.cleanup_throwaway, CLEANUP_LIBVIRT_TIMEOUT)
        done, _ = wait(list(futures.values()), timeout=max(HOST_QUERY_TIMEOUT, CLEANUP_LIBVIRT_TIMEOUT) + 1.0)
        executor.shutdown(wait=False, cancel_futures=True)

        def result_for(key: str) -> dict[str, Any]:
            if futures[key] in done and not futures[key].cancelled():
                return futures[key].result()
            return {"ok": False, "error": causes.SLOW_HOST.text}

        host_results = []
        for name, target in hosts.items():
            r = result_for(name)
            r.setdefault("host", name)
            r.setdefault("host_ip", target.split("@", 1)[1] if "@" in target else target)
            host_results.append(r)
        libvirt = result_for("libvirt") if settings.libvirt_host else None
        return {
            "generated_at": _now(),
            "old_days": settings.cleanup_days,
            "keep": sorted(settings.cleanup_keep),
            "prune_note": settings.cleanup_prune_note,
            "hosts": host_results,
            "libvirt": libvirt,
        }

    @app.post("/api/containers/{host_name}/{container_name}/{action}")
    def control_container(host_name: str, container_name: str, action: Literal["start", "stop", "restart"], request: Request):
        def run() -> dict[str, Any]:
            target = target_for(host_name)
            validate_container_name(container_name)
            try:
                run_ssh(target, f"podman {action} {container_name}", 20, merge_stderr=True)
            except SshError as exc:
                raise HTTPException(status_code=504 if exc.timed_out else 500, detail=str(exc))
            container_cache.invalidate(host_name)  # the next list for this host waits for a fresh read (#139)
            return {"ok": True, "host": host_name, "container": container_name, "action": action}
        return logged(request, f"Container {container_name} on {host_name}", action, run)

    @app.get("/api/containers/{host_name}/{container_name}/logs")
    def get_container_logs(
        host_name: str,
        container_name: str,
        tail: int = Query(default=150, ge=10, le=1000),
    ):
        target = target_for(host_name)
        validate_container_name(container_name)
        try:
            out = run_ssh(target, f"podman logs --tail {tail} --timestamps {container_name}", 15, merge_stderr=True)
        except SshError as exc:
            raise HTTPException(status_code=504 if exc.timed_out else 502, detail=str(exc))
        return {"host": host_name, "container": container_name, "tail": tail, "logs": out}

    @app.get("/api/bookmarks")
    def get_bookmarks():
        """The file is read on every request, so an edit needs no restart. Status is the last result, never a new check."""
        try:
            view = load_bookmarks(bookmarks_file)
        except BookmarksError as exc:
            detail = f"bookmarks.json {exc}. Restore a backup in Settings, or fix the file. The Infrastructure tab is not affected."
            raise HTTPException(status_code=500, detail=detail)
        for item in [link for group in view["groups"] for link in group["links"]] + view["services"]:
            item["status"] = checker.status(status_key(item))
            del item["check"]
        return view

    @app.get("/api/bookmarks/settings")
    def bookmarks_for_settings(request: Request):
        """The file as written, with {names} not filled in, and the revision a save must send back. Admins only."""
        require_admin(request)
        return store.for_settings()

    async def changed(action: Callable[..., None], *args: Any) -> dict[str, Any]:
        await run_in_threadpool(action, *args)
        checker.bookmarks_changed()
        certs.bookmarks_changed()
        return await run_in_threadpool(store.for_settings)

    @app.put("/api/bookmarks")
    async def save_bookmarks(request: Request):
        """Body: {"revision": "...", "data": {the whole bookmarks file}}. Admins only."""
        require_admin(request)
        body = await read_json(request, MAX_BOOKMARKS_BYTES)
        return await changed(store.save, body.get("data"), body.get("revision"))

    @app.get("/api/bookmarks/backup")
    def download_backup(request: Request):
        require_admin(request)
        name = f"homelab-bookmarks-{datetime.now():%Y-%m-%d}.json"
        headers = {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"}
        return JSONResponse(store.backup(), headers=headers)

    @app.post("/api/bookmarks/restore")
    async def restore_backup(request: Request, revision: str):
        """Body: a backup file. Also the way out when bookmarks.json is damaged; the damaged file is kept aside. Admins only."""
        require_admin(request)
        return await changed(store.restore, await read_json(request, MAX_BACKUP_BYTES), revision)

    @app.post("/api/bookmarks/previous")
    async def use_previous_version(request: Request, revision: str):
        require_admin(request)
        return await changed(store.use_previous, revision)

    @app.post("/api/icons")
    async def upload_icon(request: Request):
        """Body: the image itself. The server picks the file name from its content. Admins only."""
        require_admin(request)
        return {"icon": await run_in_threadpool(store.add_icon, await read_limited(request, MAX_ICON_BYTES))}

    @app.get("/api/icons/{name}")
    def get_icon(name: str):
        found = store.icon(name)
        if not found:
            raise HTTPException(status_code=404, detail="No such icon")
        headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=31536000, immutable"}
        return Response(found[0], media_type=found[1], headers=headers)

    @app.get("/api/session")
    def get_session(request: Request):
        """Who is signed in on this device (None if nobody). setup_needed is true only while no admin exists."""
        return {"setup_needed": setup_open(), "person": signed_in(request)}

    @app.get("/api/people/public")
    def public_people():
        """Names and colours only, for the sign-in picker. No PINs, no hashes."""
        return {"items": [{"id": p["id"], "name": p["name"], "colour": p["colour"]} for p in people.list()]}

    @app.post("/api/session")
    async def sign_in(request: Request):
        """Body: {"id": "...", "pin": "1234"}. Wrong PINs slow down further tries for that person."""
        body = await read_json(request, 2048)
        person_id, pin = body.get("id"), body.get("pin")
        if not isinstance(person_id, str) or not person_id:
            raise PeopleError(400, "Pick a person first.")
        # Unknown ids are refused without being recorded, so the guard only ever holds real people.
        if await run_in_threadpool(people.get, person_id) is None:
            raise PeopleError(401, "Wrong PIN.")
        ok = await run_in_threadpool(
            guard.try_pin, person_id,
            lambda: isinstance(pin, str) and bool(PIN_RE.match(pin)) and people.verify(person_id, pin),
        )
        if not ok:
            raise PeopleError(401, "Wrong PIN.")
        person = await run_in_threadpool(people.get, person_id)
        if person is None:
            raise PeopleError(401, "Wrong PIN.")
        stay = body.get("stay") is True
        return set_session(JSONResponse({"person": person}), sessions.create(person_id, stay=stay), stay=stay, secure=request.url.scheme == "https")

    @app.delete("/api/session")
    def sign_out(request: Request):
        """Switch person: this device is signed out."""
        sessions.drop(request.cookies.get(SESSION_COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
        return response

    @app.post("/api/setup")
    async def first_admin(request: Request):
        """Makes the first admin. Needs the one-time code from the server log, and only works while no admin exists."""
        body = await read_json(request, 2048)
        if not setup_open():
            raise PeopleError(409, "The first admin is already set up.")
        if not setup.check(body.get("code")):
            raise PeopleError(403, "The setup code is wrong or used up. Copy it again from the server log, or restart the server for a new one.")
        person = await run_in_threadpool(people.add, body.get("name"), body.get("colour"), body.get("pin"), True)
        setup.used()
        stay = body.get("stay") is True
        return set_session(JSONResponse({"person": person}), sessions.create(person["id"], stay=stay), stay=stay, secure=request.url.scheme == "https")

    @app.get("/api/people")
    def list_people(request: Request):
        require_admin(request)
        return {"items": people.list()}

    @app.post("/api/people")
    async def add_person(request: Request):
        require_admin(request)
        body = await read_json(request, 4096)
        return logged(request, f"Person {body.get('name')}", "add",
                      lambda: {"person": people.add(body.get("name"), body.get("colour"), body.get("pin"), body.get("admin", False))})

    @app.patch("/api/people/{person_id}")
    async def edit_person(person_id: str, request: Request):
        require_admin(request)
        body = await read_json(request, 4096)
        changes = {k: body[k] for k in ("name", "colour", "admin") if k in body}
        current = people.get(person_id) or {}
        return logged(request, f"Person {current.get('name', person_id)}", "edit",
                      lambda: {"person": people.update(person_id, changes)})

    @app.post("/api/people/{person_id}/pin")
    async def reset_pin(person_id: str, request: Request):
        """An admin resets a forgotten PIN. The person is signed out everywhere, so they sign in with the new one."""
        require_admin(request)
        body = await read_json(request, 4096)
        current = people.get(person_id) or {}

        def run() -> dict[str, Any]:
            people.set_pin(person_id, body.get("pin"))
            sessions.drop_person(person_id)
            return {"ok": True}
        return logged(request, f"Person {current.get('name', person_id)}", "reset PIN", run)

    @app.delete("/api/people/{person_id}")
    def remove_person(person_id: str, request: Request):
        """Removes the person and signs them out. Their past events and chores stay, marked with their name."""
        require_admin(request)
        current = people.get(person_id) or {}

        def run() -> dict[str, Any]:
            people.remove(person_id)
            sessions.drop_person(person_id)
            return {"ok": True}
        return logged(request, f"Person {current.get('name', person_id)}", "remove", run)

    chores = ChoreStore(chores_file)

    def chore_owner_or_admin(request: Request, chore_id: str) -> dict[str, Any]:
        """Members may tick only their own chores; the server checks it, not the page."""
        person = signed_in(request)
        if person is None:
            raise PeopleError(401, "Sign in to tick a chore.")
        if person["admin"]:
            return person
        mine = [c for c in chores.raw() if c["id"] == chore_id]
        if not mine:
            raise PeopleError(404, "No such chore.")
        if mine[0]["person_id"] != person["id"]:
            raise PeopleError(403, "Members can tick only their own chores.")
        return person

    def known_person(person_id: Any) -> None:
        if not isinstance(person_id, str) or people.get(person_id) is None:
            raise PeopleError(400, "Pick a person from the list.")

    def day_param(value: Optional[str]) -> date:
        return parse_day(value, "Date") if value else date.today()

    def people_for(request: Request) -> list[dict[str, Any]]:
        """The people list for the page. Signed-out visitors get no admin flag, so they cannot see who is admin (#136)."""
        everyone = people.list()
        if signed_in(request) is None:
            return [{k: v for k, v in p.items() if k != "admin"} for p in everyone]
        return everyone

    @app.get("/api/chores")
    def list_chores(request: Request, week: Optional[str] = None):
        """The Monday-to-Sunday week (any day in it works). Everyone can see it; only ticking is limited."""
        today = date.today()
        monday = monday_of(parse_day(week, "Week") if week else today)
        items = chores.week(monday, today)
        totals = total_by_person(items)
        return {
            "week": monday.isoformat(), "today": today.isoformat(), "items": items, "totals": totals,
            "people": people_for(request), "is_current_week": monday == monday_of(today),
        }

    @app.post("/api/chores")
    async def add_chore(request: Request):
        require_admin(request)
        body = await read_json(request, 4096)
        known_person(body.get("person_id"))
        chore = await run_in_threadpool(chores.add, body, date.today())
        return {"chore": chore}

    @app.patch("/api/chores/{chore_id}")
    async def edit_chore(chore_id: str, request: Request):
        """Changes the chore from this week onwards. Past weeks keep the chore as it was."""
        require_admin(request)
        body = await read_json(request, 4096)
        fields = {k: body[k] for k in ("title", "person_id", "points", "due", "repeat") if k in body}
        if "person_id" in fields:
            known_person(fields["person_id"])
        return {"chore": await run_in_threadpool(chores.edit, chore_id, fields, date.today())}

    @app.delete("/api/chores/{chore_id}")
    def remove_chore(chore_id: str, request: Request):
        require_admin(request)
        chores.delete(chore_id, date.today())
        return {"ok": True}

    @app.post("/api/chores/{chore_id}/done")
    def tick_chore(chore_id: str, request: Request, date_: Optional[str] = Query(None, alias="date")):
        person = chore_owner_or_admin(request, chore_id)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        return {"done": chores.tick(chore_id, day_param(date_), person["id"], now, date.today())}

    @app.delete("/api/chores/{chore_id}/done")
    def untick_chore(chore_id: str, request: Request, date_: Optional[str] = Query(None, alias="date")):
        chore_owner_or_admin(request, chore_id)
        chores.untick(chore_id, day_param(date_), date.today())
        return {"ok": True}

    @app.get("/api/chores/backup")
    def download_chores(request: Request):
        require_admin(request)
        name = f"homelab-chores-{datetime.now():%Y-%m-%d}.json"
        headers = {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"}
        return JSONResponse({"version": 1, "chores": chores.raw()}, headers=headers)

    events = EventStore(events_file)

    def event_owner_or_admin(request: Request, event_id: str) -> dict[str, Any]:
        """Members may change only events for themselves; admins any. The server checks it, not the page."""
        person = signed_in(request)
        if person is None:
            raise PeopleError(401, "Sign in to change an event.")
        if person["admin"]:
            return person
        if events.find(event_id)["person_id"] != person["id"]:
            raise PeopleError(403, "Members can change only their own events.")
        return person

    @app.get("/api/calendar")
    async def get_calendar(request: Request, month: Optional[str] = None):
        """One six-week grid, Monday first, for signed-in people. Home Assistant calendar events (#29) are added
        read-only; the page never asks for them without a sign-in."""
        today = date.today()
        first = parse_month(month, today)
        grid_start, grid_end = month_grid(first)
        stored = events.in_range(grid_start, grid_end)
        body: dict[str, Any] = {"month": first.strftime("%Y-%m"), "today": today.isoformat(), "grid_start": grid_start.isoformat()}
        if signed_in(request) is not None:
            outside_part = await outside.grid(grid_start, grid_end)
            body["outside"] = outside_part["calendars"]
            stored = stored + outside_part["events"]
        body["days"] = expand(stored, grid_start, grid_end)
        body["people"] = people_for(request)
        return body

    @app.post("/api/calendar/events")
    async def add_event(request: Request):
        person = signed_in(request)
        if person is None:
            raise PeopleError(401, "Sign in to add an event.")
        body = await read_json(request, 4096)
        if not person["admin"] and body.get("person_id") != person["id"]:
            raise PeopleError(403, "Members can add events only for themselves.")
        known_person(body.get("person_id"))
        return {"event": await run_in_threadpool(events.add, body, person["id"])}

    @app.patch("/api/calendar/events/{event_id}")
    async def edit_event(event_id: str, request: Request):
        person = event_owner_or_admin(request, event_id)
        body = await read_json(request, 4096)
        if not person["admin"] and "person_id" in body and body["person_id"] != person["id"]:
            raise PeopleError(403, "Members can give events only to themselves.")
        # The page always sends the owner back; only a new owner must be a current person.
        if "person_id" in body and body["person_id"] != events.find(event_id)["person_id"]:
            known_person(body["person_id"])
        return {"event": await run_in_threadpool(events.edit, event_id, body)}

    @app.delete("/api/calendar/events/{event_id}")
    def remove_event(event_id: str, request: Request):
        event_owner_or_admin(request, event_id)
        events.delete(event_id)
        return {"ok": True}

    @app.get("/api/calendar/backup")
    def download_events(request: Request):
        require_admin(request)
        name = f"homelab-calendar-{datetime.now():%Y-%m-%d}.json"
        headers = {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"}
        return JSONResponse({"version": 1, "events": events.raw()}, headers=headers)

    def calendar_sources_view(available: list[dict[str, str]], available_error: str) -> dict[str, Any]:
        names = {p["id"]: p["name"] for p in people.list()}
        return {
            "calendars": [{"entity": entity, "person_id": person_id, "person_name": names.get(person_id, "Former member")}
                          for entity, person_id in settings.ha_calendars],
            "available": available, "available_error": available_error,
            "people": [{"id": p["id"], "name": p["name"]} for p in people.list()],
            "saved": settings_db is not None,
        }

    @app.get("/api/calendar/sources")
    async def get_calendar_sources(request: Request) -> dict[str, Any]:
        """Settings (#29): which Home Assistant calendars the family calendar reads, and whom each belongs to. Admins only."""
        require_admin(request)
        if ha_client is None:
            return calendar_sources_view([], "Home Assistant is not set up. Add HA_URL and HA_TOKEN first.")
        try:
            available = await ha_client.calendar_list()
        except HomeAssistantError as exc:
            return calendar_sources_view([], str(exc))
        return calendar_sources_view(available, "")

    @app.put("/api/calendar/sources")
    async def save_calendar_sources(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Replaces the list. Applies at once, no restart. Each calendar appears once; a person must be a current person."""
        person = require_admin(request)
        rows = body.get("calendars")
        if not isinstance(rows, list) or len(rows) > MAX_HA_CALENDARS:
            raise HTTPException(status_code=400, detail=f"Send a list of up to {MAX_HA_CALENDARS} calendars")
        known = {p["id"] for p in people.list()}
        pairs: list[tuple[str, str]] = []
        for row in rows:
            entity = row.get("entity") if isinstance(row, dict) else None
            person_id = row.get("person_id") if isinstance(row, dict) else None
            if not isinstance(entity, str) or not CALENDAR_RE.match(entity) or not isinstance(person_id, str) or person_id not in known:
                raise HTTPException(status_code=400, detail="Each calendar needs a calendar from Home Assistant and a person from the list")
            if entity in {e for e, _ in pairs}:
                raise HTTPException(status_code=400, detail="A calendar can be chosen only once")
            pairs.append((entity, person_id))
        if settings_db is None:
            raise HTTPException(status_code=503, detail="The settings database is not available, so nothing can be saved. Settings come from .env.")
        entry = action_started(request, "Setting HA_CALENDARS", "change")
        try:
            settings_db.set("HA_CALENDARS", format_calendars(tuple(pairs)), source="settings", changed_by=person["name"])
        except config_store.ConfigStoreError:
            failure = HTTPException(status_code=503, detail="The settings database could not be written. Nothing was saved.")
            action_finished(entry, failure)
            raise failure
        action_finished(entry)
        reload_settings()
        return {"ok": True, "calendars": len(pairs)}

    @app.get("/api/smarthome")
    async def get_smarthome():
        """The page's whole view: rooms, items and summary, with only the fields it needs."""
        if ha_cache is None:
            return {"configured": False}
        try:
            home = load_home(smarthome_file)
        except SmartHomeError as exc:
            return {"configured": True, "home": None, "error": {"kind": "config", "message": str(exc)}}
        try:
            states = await ha_cache.get()
        except HomeAssistantError as exc:
            return {"configured": True, "home": None, "error": {"kind": exc.kind, "message": str(exc)}}
        return {"configured": True, "home": home_view(home, states), "error": None}

    @app.post("/api/smarthome/{item_id}")
    async def control_smarthome(item_id: str, request: Request):
        """Body: {"action": "on", "value": ...}. The item id comes from smarthome.json; entity and service never come from the page."""
        if ha_cache is None or ha_client is None:
            raise HTTPException(status_code=503, detail="Home Assistant is not configured (see .env.example)")
        try:
            home = load_home(smarthome_file)
        except SmartHomeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        item = home.item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="No such item")
        body = await read_json(request, 8 * 1024)
        # Every attempt is logged (#22): what was asked, and whether it was refused, failed or done. The value and the
        # request body are not written.
        entry = action_started(request, f"Smart home {item.name}", str(body.get("action") or "action"))
        try:
            result = await run_smart_action(item, body)
        except Exception as exc:
            action_finished(entry, exc)
            raise
        action_finished(entry)
        return result

    async def run_smart_action(item, body):
        """The Home Assistant call and its settle read. Logged by the caller (#22)."""
        try:
            states = await ha_cache.get()
        except HomeAssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        try:
            service, data = check_action(item, body.get("action"), body.get("value"), states)
        except SmartHomeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        domain, name = service.split(".", 1)
        try:
            await ha_client.call(domain, name, data)
        except HomeAssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        # Home Assistant often reports the new state a moment after the action returns.
        # Read once more, so a switch does not flick back until the next 15 s refresh.
        # A TV takes longer to start, so for one of those keep looking for a few seconds.
        wanted = body.get("action") == "on"
        deadline = time.monotonic() + (POWER_WAIT_SECONDS if item.power else 0)
        while True:
            await asyncio.sleep(SETTLE_SECONDS)
            try:
                states = await ha_cache.get(fresh=True)
            except HomeAssistantError:
                states = {}  # the action went through; the page shows Unknown until the next refresh
            view = item_view(item, states)
            if not item.power or (view["known"] and view["on"] == wanted):
                return {"item": view, "message": f"{item.name} sent"}
            if time.monotonic() >= deadline:
                return {"item": view, "message": f"{item.name} sent. It has not reported the change yet"}

    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
    return app


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


app = create_app()
