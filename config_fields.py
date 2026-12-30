"""The non-secret settings the Settings tab can change, with their checks.

Every value is checked before it is saved. A bad value is refused with a plain message and nothing is written.
Secrets (tokens) are not listed here: they stay in .env until issue 52.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

from config_store import STORED_KEYS
from ntfy import TOPIC_RE

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+![A-Za-z0-9._-]+$")
SSH_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+$")
SSH_USER_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$")
LIST_NAME_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,200}$")
VMID_RE = re.compile(r"^[1-9][0-9]{0,8}$")


def _split(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def check_ntfy_topic(text: str) -> str:
    # The same pattern ntfy.from_env uses; a topic it would drop must be refused here.
    if text and not TOPIC_RE.match(text):
        raise ValueError("Use letters, digits, _ or - only, up to 64 characters, or leave empty")
    return text


def check_plain_text(text: str) -> str:
    if len(text) > 120 or any(ord(ch) < 32 for ch in text):
        raise ValueError("Use one line of up to 120 characters")
    return text


def check_internet_targets(text: str) -> str:
    from internet_outages import parse_targets
    parse_targets(text)  # raises ValueError with a plain message
    return ", ".join(parse_targets(text))


def check_url(text: str, schemes: tuple[str, ...]) -> str:
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme not in schemes or not parts.hostname or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError(f"Use an address like {schemes[0]}://host:port, with no path")
    check_port(parts, text)
    return text.rstrip("/")


def check_port(parts, text: str) -> None:
    """A port must be a number from 1 to 65535. Without this, a bad port is saved and the card fails later (#305)."""
    try:
        parts.port
    except ValueError:
        raise ValueError(f"The port in {text} is not a number from 1 to 65535")
    if parts.port == 0:
        raise ValueError(f"The port in {text} is not a number from 1 to 65535")


HOST_PORT_RE = re.compile(r"^[A-Za-z0-9.-]+(:\d+)?(/\S*)?$")


def with_scheme(text: str) -> str:
    """A bare host or host:port (with an optional path) gets http:// in front; anything else is left for the checks."""
    if text and "://" not in text and HOST_PORT_RE.match(text):
        return "http://" + text
    return text


def check_http_url(text: str) -> str:
    """An http or https address. A host:port typed without a scheme is saved with http://."""
    return check_url(with_scheme(text), ("http", "https"))


def check_card_url(text: str) -> str:
    """A card address: http or https, no user name or password in it (they would be shown on the page)."""
    text = with_scheme(text)
    if text and "@" in urlsplit(text).netloc:
        raise ValueError("Leave out the user name and password. Put a token in its own field instead")
    return check_url(text, ("http", "https"))


def check_name(text: str) -> str:
    if not text:
        return ""
    if not NAME_RE.match(text):
        raise ValueError("Use letters, digits, dots, dashes or underscores, up to 64 characters")
    return text


def check_token_id(text: str) -> str:
    if not text:
        return ""
    if not TOKEN_ID_RE.match(text):
        raise ValueError("Use the form user@realm!tokenname")
    return text


def check_cap_mb(text: str) -> str:
    try:
        value = int(text)
    except ValueError:
        raise ValueError("Use a whole number of megabytes") from None
    if value < 20 or value > 10240:
        raise ValueError("Use a number from 20 up to 10240")
    return str(value)


def check_history_cap(text: str) -> str:
    """Size cap for the trend and outage history: 0 is no limit. The default is 200 MB (history_cap.DEFAULT_MB)."""
    return check_activity_cap(text)


def check_activity_cap(text: str) -> str:
    """0 switches the size cap off (the default). Otherwise 1 to 10240 MB."""
    try:
        value = int(text)
    except ValueError:
        raise ValueError("Use a whole number of megabytes, or 0 for no limit") from None
    if value < 0 or value > 10240:
        raise ValueError("Use 0 for no limit, or a number from 1 up to 10240")
    return str(value)


def activity_cap_bytes(text: Optional[str]) -> int:
    """The activity log cap in bytes. Missing or bad text means no cap (the owner decides, #195)."""
    try:
        value = int((text or "0").strip() or "0")
    except ValueError:
        return 0
    return value * 1024 * 1024 if 0 < value <= 10240 else 0


def check_bool(text: str) -> str:
    if text.lower() not in ("true", "false"):
        raise ValueError("Choose true or false")
    return text.lower()


def check_on_off(text: str) -> str:
    value = (text or "").strip().lower()
    if value not in ("", "on", "off"):
        raise ValueError("Use on or off")
    return value or "on"


def check_file(text: str) -> str:
    if not text:
        return ""
    if not os.path.isabs(text) or not os.path.isfile(text):
        raise ValueError("Use the full path of a file that exists on the server")
    return text


def _refuse_repeats(names: list[str], what: str) -> None:
    """Refuses a value that names the same host, machine or VM twice. The app would use one and ignore the other,
    with no message on the page (#306)."""
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ValueError(f"{what} {name} is listed twice. Keep one entry for each")
        seen.add(name)


def check_hosts(text: str) -> str:
    items = _split(text)
    for item in items:
        if ":" not in item:
            raise ValueError("Use name:user@address pairs, comma separated")
        name, target = (part.strip() for part in item.split(":", 1))
        if not NAME_RE.match(name) or not SSH_RE.match(target):
            raise ValueError(f"Check the entry for {name or 'a host'}: use name:user@address")
    _refuse_repeats([part.split(":", 1)[0].strip() for part in items], "Container host")
    return ",".join(items)


PVE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PIHOLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def check_linux_machines(text: str) -> str:
    """LINUX_MACHINES: name|user@address, comma separated. Refuses the whole value if any entry is bad."""
    import linux_machines
    _, problems = linux_machines.parse_machines(text)
    if problems:
        raise ValueError(problems[0] + ("" if len(problems) == 1 else f" (and {len(problems) - 1} more)"))
    return text.strip()


def check_morning_mode(text: str) -> str:
    value = (text or "").strip().lower()
    if value not in ("", "off", "attention", "always"):
        raise ValueError("Use off, attention or always")
    return value or "off"


def check_morning_zone(text: str) -> str:
    import morning
    value = (text or "").strip()
    if morning.parse_zone(value) is None:
        raise ValueError("Use a time zone name such as Europe/London")
    return value


def check_morning_time(text: str) -> str:
    import morning
    value = (text or "").strip()
    if morning.parse_time(value) is None:
        raise ValueError("Use the time as HH:MM, for example 07:30")
    return value
def check_wake_macs(text: str) -> str:
    """LINUX_WAKE_MACS: name=MAC, comma separated. Refuses the whole value if any entry has a bad form.
    Whether a name is a Linux machine is checked by the card when it reads the value."""
    import linux_machines
    import wake
    names: list[str] = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, mac_text = part.partition("=")
        if not sep or not linux_machines.NAME_RE.match(name.strip()):
            raise ValueError(f"'{part}' is not name=MAC (for example lab-box-02=00:00:5E:00:53:01)")
        if wake.parse_mac(mac_text) is None:
            raise ValueError(f"'{mac_text.strip()}' is not a MAC address (six pairs, for example 00:00:5E:00:53:01)")
        names.append(name.strip())
    _refuse_repeats(names, "Wake-on-LAN machine")
    return text.strip()


def check_vm_links(text: str) -> str:
    """LINUX_VM_LINKS: machine=VM name, comma separated. Refuses the whole value if any entry has a bad form.
    Use it when a Linux machine and its VM have different names (#217)."""
    import linux_machines
    machines: list[str] = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        machine, sep, vm = part.partition("=")
        if not sep or not linux_machines.NAME_RE.match(machine.strip()) or not linux_machines.NAME_RE.match(vm.strip()):
            raise ValueError(f"'{part}' is not machine=VM name (for example pi-01=homelab-pi)")
        machines.append(machine.strip())
    _refuse_repeats(machines, "Linux machine")
    return text.strip()


def check_pihole_hosts(text: str) -> str:
    """Pi-hole hosts: name|https://address. Each token is entered in its own field, never here."""
    items = _split(text)
    pihole_names: list[str] = []
    for item in items:
        parts = [part.strip() for part in item.split("|")]
        if len(parts) != 2 or not all(parts):
            raise ValueError("Use name|https://address, comma separated")
        name, address = parts
        if name in pihole_names:
            raise ValueError(f"Pi-hole {name} is listed twice. Keep one entry for each")
        pihole_names.append(name)
        if not PIHOLE_NAME_RE.match(name):
            raise ValueError(f"Check the name {name}: lower-case letters, digits and dashes")
        if not address.startswith(("https://", "http://")) or any(c.isspace() for c in address):
            raise ValueError(f"Check the address for {name}: it must start with https:// or http://")
        if "@" in urlsplit(address).netloc:
            raise ValueError(f"Leave out the user name and password for {name}. Put a token in its own field instead")
        if not urlsplit(address).hostname:
            raise ValueError(f"Check the address for {name}: it needs a host name or address after https://")
        check_port(urlsplit(address), address)
    return ",".join(items)


def check_pve_hosts(text: str) -> str:
    """Other Proxmox hosts: name|https://address:8006|node|tokenid. The token secret is never typed here."""
    items = _split(text)
    pve_names: list[str] = []
    for item in items:
        parts = [part.strip() for part in item.split("|")]
        if len(parts) != 4 or not all(parts):
            raise ValueError("Use name|https://address|node|tokenid, comma separated")
        name, address, node, token_id = parts
        if not PVE_NAME_RE.match(name) or name == "default":
            raise ValueError(f"Check the name {name}: lower-case letters, digits and dashes, not 'default'")
        if not address.startswith("https://") or any(c.isspace() for c in address):
            raise ValueError(f"Check the address for {name}: it must start with https://")
        if not urlsplit(address).hostname:
            raise ValueError(f"Check the address for {name}: it needs a host name or address after https://")
        check_port(urlsplit(address), address)
        if name in pve_names:
            raise ValueError(f"Proxmox host {name} is listed twice. Keep one entry for each")
        pve_names.append(name)
    return ",".join(items)


def check_vm_memory(text: str) -> str:
    items = _split(text)
    for item in items:
        if ":" not in item:
            raise ValueError("Use vmid:host-name pairs, comma separated")
        vmid, host = (part.strip() for part in item.split(":", 1))
        if not VMID_RE.match(vmid) or not NAME_RE.match(host):
            raise ValueError(f"Check the entry for VM {vmid or '?'}: use vmid:host-name")
    _refuse_repeats([item.split(":", 1)[0].strip() for item in items], "VM")
    return ",".join(items)


def vm_memory_unknown_hosts(text: str, known_names: set[str]) -> list[tuple[str, str]]:
    """The (vmid, host name) pairs whose host name is not one of the container hosts, so they would be skipped."""
    unknown = []
    for item in _split(text):
        vmid, host = (part.strip() for part in item.split(":", 1))
        if host not in known_names:
            unknown.append((vmid, host))
    return unknown


BACKUP_SKIP_RE = re.compile(r"^(?:([A-Za-z0-9][A-Za-z0-9_.-]{0,62}):)?([1-9][0-9]{0,8})$")


def check_backup_skip(text: str) -> str:
    """VM IDs, or host:VM ID for a PVE_EXTRA_HOSTS host (a bare ID is on the main host)."""
    items = _split(text)
    for item in items:
        if not BACKUP_SKIP_RE.match(item):
            raise ValueError("Use VM IDs (numbers), or host:VM ID for an extra host, comma separated")
    return ",".join(items)


def check_names(text: str) -> str:
    items = _split(text)
    if len(items) > 100:
        raise ValueError("Up to 100 names")
    for item in items:
        if not LIST_NAME_RE.match(item):
            raise ValueError(f"Name {item[:40]!r} has characters that are not allowed")
    return ",".join(items)


def check_allowed_hosts(text: str) -> str:
    items = [item.lower().rstrip(".") for item in _split(text)]
    for item in items:
        if not re.match(r"^[a-z0-9][a-z0-9.-]{0,252}$", item):
            raise ValueError(f"Name {item[:40]!r} is not a valid host name")
    return ",".join(items)


def check_ssh(text: str) -> str:
    if not text:
        return ""
    if not SSH_USER_RE.match(text):
        raise ValueError("Use user@address, for example deploy@192.0.2.12")
    return text


def check_plan_mbps(text: str) -> str:
    """An optional plan speed in Mbit/s. Empty means not set: the speed card then shows figures with no "of plan" text."""
    if not text:
        return ""
    try:
        value = float(text)
    except ValueError:
        raise ValueError("Use a speed in Mbit/s, such as 100") from None
    if not (1 <= value <= 100000):
        raise ValueError("Use a speed from 1 to 100000 Mbit/s")
    return f"{value:g}"


def check_days(lo: float, hi: float, above_zero: bool = False) -> Callable[[str], str]:
    """A number of days from lo to hi. With above_zero, lo itself is refused (the parsers in
    app.py need more than 0, so a saved 0 would be dropped for the defaults)."""
    def check(text: str) -> str:
        try:
            value = float(text)
        except ValueError:
            raise ValueError("Use a number of days") from None
        if not math.isfinite(value):  # "nan" and "inf" pass the comparisons below, so refuse them first
            raise ValueError("Use a number of days")
        if above_zero and value <= lo or not above_zero and value < lo or value > hi:
            if above_zero:
                raise ValueError(f"Use a number above {lo:g} up to {hi:g}")
            raise ValueError(f"Use a number from {lo:g} to {hi:g}")
        return f"{value:g}"
    return check


def check_int_days(text: str) -> str:
    if not text.isdigit() or not (1 <= int(text) <= 3650):
        raise ValueError("Use a whole number of days from 1 to 3650")
    return str(int(text))


def check_pct(text: str) -> str:
    if not text.isdigit() or not (1 <= int(text) <= 100):
        raise ValueError("Use a whole percentage from 1 to 100")
    return str(int(text))


def check_cert_notice(text: str) -> str:
    value = text.strip().lower()
    if value not in ("all", "unexpected", "off"):
        raise ValueError("Use all, unexpected or off")
    return value


def check_note(text: str) -> str:
    if "\n" in text or "\r" in text:
        raise ValueError("One line only")
    if len(text) > 300:
        raise ValueError("Up to 300 characters")
    return text.strip()


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    group: str
    kind: str  # "text", "bool" or "number"
    check: Callable[[str], str]
    help: str = ""


FIELDS: tuple[Field, ...] = (
    Field("PVE_HOST", "Proxmox address", "Proxmox", "text", lambda t: check_url(t, ("https",)), "For example https://pve.example.com:8006"),
    Field("PVE_NODE", "Proxmox node name", "Proxmox", "text", check_name),
    Field("PVE_TOKEN_ID", "Proxmox token id", "Proxmox", "text", check_token_id, "The token id only. The secret stays in .env"),
    Field("PVE_VERIFY_SSL", "Check the Proxmox certificate", "Proxmox", "bool", check_bool),
    Field("PVE_CA_FILE", "Proxmox CA file", "Proxmox", "text", check_file, "Full path on the server, or empty"),
    Field("PODMAN_HOSTS", "Container hosts", "Hosts", "text", check_hosts, "name:user@address, comma separated"),
    Field("CONTAINER_HISTORY_CAP_MB", "Container memory history size cap (MB)", "Hosts", "number", check_cap_mb,
          "Default 200. When the history is over this size, the oldest points go first."),
    Field("IMAGE_UPDATE_CHECK", "Container image update checks", "Hosts", "text", check_on_off,
          "on (default) checks container images about once a day against their registries; off turns the check off"),
    Field("ACTIVITY_LOG_CAP_MB", "Activity log size cap (MB)", "Logs", "number", check_activity_cap,
          "Default 0 (no size limit). The 90-day age limit always applies. The oldest finished actions go first."),
    Field("HISTORY_CAP_MB", "History size cap (MB)", "Logs", "number", check_history_cap,
          "Default 200 MB. Applies to each of the four stores on its own, not as a total: trend history, outage history, alert history and the changes list. Their age limits always apply too. 0 = no size limit. The oldest go first; the newest point and any running outage stay."),
    Field("SETTINGS_HISTORY_CAP_MB", "Settings change history size cap (MB)", "Logs", "number", check_activity_cap,
          "Off by default (0). Otherwise 1 to 10240 MB: the oldest changes go first. Nothing else removes them."),
    Field("PVE_EXTRA_HOSTS", "More Proxmox hosts", "Proxmox", "text", check_pve_hosts, "name|https://address:8006|node|tokenid, comma separated. Token secret: PVE_TOKEN_SECRET_<NAME> in .env"),
    Field("VM_MEMORY_HOSTS", "VM memory from hosts", "Hosts", "text", check_vm_memory, "vmid:host-name, comma separated"),
    Field("BACKUP_WARN_DAYS", "Backup turns amber after (days)", "Backups", "number", check_days(0, 3650, above_zero=True)),
    Field("BACKUP_BAD_DAYS", "Backup turns red after (days)", "Backups", "number", check_days(0, 3650, above_zero=True)),
    Field("BACKUP_SKIP_VMS", "VMs not backed up on purpose", "Backups", "text", check_backup_skip, "VM IDs, comma separated. For an extra host: host:VM ID"),
    Field("CERT_WARN_DAYS", "Certificate turns amber under (days left)", "Certificates", "number", check_days(0, 3650, above_zero=True)),
    Field("CERT_BAD_DAYS", "Certificate turns red under (days left)", "Certificates", "number", check_days(0, 3650, above_zero=True)),
    Field("STORAGE_WARN_PCT", "Storage turns amber at (% full)", "Storage", "number", check_pct, "Default 90"),
    Field("STORAGE_BAD_PCT", "Storage turns red at (% full)", "Storage", "number", check_pct, "Default 95"),
    Field("STORAGE_SILENT", "Storage not to warn about", "Storage", "text", check_names, "Storage names, comma separated, for example a NAS that is meant to be full"),
    Field("MEMORY_WARN_PCT", "Memory turns amber at (% used)", "Warnings", "number", check_pct, "Default 90. Also used for memory bars"),
    Field("CERT_CHANGED_NOTICE", "Certificate changed notice", "Certificates", "text", check_cert_notice, "all (default), unexpected (only when the authority changes), or off"),
    Field("CERT_SILENT", "Certificates not to warn about", "Certificates", "text", check_names, "Certificate names, comma separated, as the page shows them"),
    Field("ALLOWED_HOSTS", "Names you open the dashboard by", "Access", "text", check_allowed_hosts, "Comma separated. IP addresses always work"),
    Field("HA_URL", "Home Assistant address", "Smart home", "text", check_http_url, "Empty hides the Smart home tab"),
    Field("INTERNET_CHECK_TARGETS", "Internet check addresses", "Services", "text", check_internet_targets,
          "Up to 5 host names or IPv4 addresses, comma separated. Empty turns checks off. While set, the server contacts these addresses every minute (a connection to port 443)."),
    Field("PLEX_URL", "Plex address", "Cards", "text", check_card_url, "Changing it needs the Plex token entered again"),
    Field("NZBGET_URL", "NZBGet address", "Cards", "text", check_card_url, "Changing it needs the NZBGet password entered again"),
    Field("NZBGET_USERNAME", "NZBGet user name", "Cards", "text", check_plain_text, "The password is set in the secret field"),
    Field("SPEEDTEST_TRACKER_URL", "Speedtest Tracker address", "Cards", "text", check_card_url, "Changing it needs the Speedtest Tracker token entered again"),
    Field("SPEED_PLAN_DOWN_MBPS", "Plan download speed (Mbit/s)", "Cards", "number", check_plan_mbps, "Optional. Empty shows the speeds with no comparison"),
    Field("SPEED_PLAN_UP_MBPS", "Plan upload speed (Mbit/s)", "Cards", "number", check_plan_mbps, "Optional. Empty shows the speeds with no comparison"),
    Field("SONARR_URL", "Sonarr address", "Cards", "text", check_card_url, "Changing it needs the Sonarr API key entered again"),
    Field("RADARR_URL", "Radarr address", "Cards", "text", check_card_url, "Changing it needs the Radarr API key entered again"),
    Field("BINDERY_URL", "Bindery address", "Cards", "text", check_card_url, "Changing it needs the Bindery API key entered again"),
    Field("JELLYFIN_URL", "Jellyfin address", "Cards", "text", check_card_url, "Changing it needs the Jellyfin API key entered again"),
    Field("QBITTORRENT_URL", "qBittorrent address", "Cards", "text", check_card_url, "Changing it needs the qBittorrent password entered again"),
    Field("QBITTORRENT_USERNAME", "qBittorrent user name", "Cards", "text", check_plain_text, "The password is set in the secret field"),
    Field("CALIBRE_URL", "Calibre address", "Cards", "text", check_card_url, "The calibre Content server, not Calibre-Web. Changing it needs any password entered again"),
    Field("CALIBRE_USERNAME", "Calibre user name", "Cards", "text", check_plain_text, "Empty if the server has no accounts"),
    Field("MUSICASSISTANT_URL", "Music Assistant address", "Cards", "text", check_card_url, "Changing it needs the Music Assistant token entered again"),
    Field("NTFY_URL", "ntfy address", "Cards", "text", check_card_url, "Changing it needs the ntfy token entered again, if one is set"),
    Field("MORNING_SUMMARY", "Morning summary", "Cards", "text", check_morning_mode, "off, attention (only when something needs attention) or always. Sent by ntfy, once a day"),
    Field("MORNING_SUMMARY_TIME", "Morning summary time", "Cards", "text", check_morning_time, "HH:MM, local time, for example 07:30"),
    Field("MORNING_SUMMARY_TZ", "Morning summary time zone", "Cards", "text", check_morning_zone, "Time zone for the time above, for example Europe/London. Blank means Europe/London"),
    Field("NTFY_TOPIC", "ntfy topic", "Cards", "text", check_ntfy_topic, "The topic name only, for example homelab-alerts"),
    Field("PIHOLE_HOSTS", "Pi-hole hosts", "Cards", "text", check_pihole_hosts, "name|https://address, comma separated. Each token is entered in its own field"),
    Field("LINUX_MACHINES", "Linux machines", "Cards", "text", check_linux_machines, "name|user@address, comma separated. Each machine runs the lab-report command; see docs/linux-machines.md"),
    Field("LINUX_WAKE_MACS", "Wake-on-LAN MAC addresses", "Cards", "text", check_wake_macs, "name=MAC, comma separated, for machines in Linux machines. Empty turns Wake off"),
    Field("LINUX_VM_LINKS", "Linux machine to VM name", "Cards", "text", check_vm_links, "machine=VM name, comma separated, for a Linux machine that runs as a VM with another name. Names that match are linked without this"),
    Field("PIHOLE_CA_FILE", "Pi-hole CA file", "Cards", "text", check_file, "Full path on the server, or empty"),
    Field("CLEANUP_OLD_DAYS", "Clean-up: days before an item is flagged", "Clean-up", "number", check_int_days),
    Field("CLEANUP_KEEP", "Clean-up: names to keep", "Clean-up", "text", check_names, "Comma separated, as the tables show them"),
    Field("CLEANUP_THROWAWAY", "Clean-up: throwaway VM names", "Clean-up", "text", check_names, "Comma separated"),
    Field("CLEANUP_PRUNE_NOTE", "Clean-up: note at the top", "Clean-up", "text", check_note),
    Field("LIBVIRT_HOST", "Libvirt host (SSH)", "Clean-up", "text", check_ssh, "user@address, or empty"),
)

BY_KEY = {field.key: field for field in FIELDS}

# Saved here, but the running app reads these only at start, so a restart is needed.
RESTART_KEYS = frozenset({"HA_URL", "ALLOWED_HOSTS"})

# Pairs that must stay in order: (first, second, rule). Backup ages: amber must come before red.
# Certificate days left: amber must be above red.
ORDER_RULES = (
    ("BACKUP_WARN_DAYS", "BACKUP_BAD_DAYS", "lt", "Amber must be less than red for backups"),
    ("CERT_WARN_DAYS", "CERT_BAD_DAYS", "gt", "Amber must be more than red for certificates"),
    ("STORAGE_WARN_PCT", "STORAGE_BAD_PCT", "lt", "Amber must be less than red for storage"),
)


def validate(key: str, text: str) -> str:
    """Return the normalised value, or raise ValueError with a message for the page."""
    if key not in BY_KEY or key not in STORED_KEYS:
        raise KeyError(key)
    value = text.strip()
    return BY_KEY[key].check(value)


# The defaults the dashboard uses when a value is not set anywhere (see settings_from_env).
DEFAULTS = {"BACKUP_WARN_DAYS": "2", "BACKUP_BAD_DAYS": "7", "CERT_WARN_DAYS": "30", "CERT_BAD_DAYS": "7",
            "STORAGE_WARN_PCT": "90", "STORAGE_BAD_PCT": "95"}


def check_order(values: dict[str, str]) -> None:
    """Raise ValueError if a pair in ORDER_RULES is out of order, using the default for an unset half."""
    for first, second, rule, message in ORDER_RULES:
        a = values.get(first) or DEFAULTS.get(first, "")
        b = values.get(second) or DEFAULTS.get(second, "")
        if not a or not b:
            continue
        if (rule == "lt" and not float(a) < float(b)) or (rule == "gt" and not float(a) > float(b)):
            raise ValueError(message)
