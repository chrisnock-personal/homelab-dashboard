"""Sample API replies for the browser checks and README screenshots. Placeholder names and 192.0.2.x addresses only."""
import math
import struct
import time
import zlib


HOST = {"node": "pve-node", "cpu": 2.5, "mem_used": 20.8, "mem_total": 30.8, "disk_used": 23.5, "disk_total": 93.9, "uptime": 185000}

VMS = [
    {"vmid": 101, "name": "vm_example_a", "status": "stopped", "cpu": 0, "mem": 0, "maxmem": 8, "uptime": 0, "mem_source": "proxmox", "mem_stale": False, "mem_age": None},
    # guest reading, really low on memory: warns in Needs attention
    {"vmid": 110, "name": "vm_example_b", "status": "running", "cpu": 1.4, "mem": 7.6, "maxmem": 8, "uptime": 4000, "mem_source": "guest", "mem_stale": False, "mem_age": 12},
    # Proxmox figure near 100%, includes cache: labelled, no warning, no amber bar
    {"vmid": 111, "name": "vm_example_c", "status": "running", "cpu": 1.5, "mem": 8.0, "maxmem": 8, "uptime": 180000, "mem_source": "proxmox", "mem_stale": False, "mem_age": None},
    # old guest reading, kept after a failed read: marked old, no warning
    {"vmid": 112, "name": "vm_example_d", "status": "running", "cpu": 3.6, "mem": 1.1, "maxmem": 2, "uptime": 170000, "mem_source": "guest", "mem_stale": True, "mem_age": 1500},
]

BACKUPS = {"items": [
    {"vmid": 101, "state": "skipped", "age": None, "failed_age": None, "running": False},
    {"vmid": 110, "state": "ok", "age": 50400, "failed_age": None, "running": False},
    {"vmid": 111, "state": "warn", "age": 270000, "failed_age": 50400, "running": False},
    {"vmid": 112, "state": "ok", "age": 50400, "failed_age": None, "running": False},
]}

_DAY = 86400
_NOW = int(time.time())


def cert(name, address, state, kind, days, signer=None, **extra):
    """One row of /api/certificates. days=None: it could not be read."""
    return {"names": [name], "address": address, "state": state, "problem": None, "kind": kind, "signer": signer,
            "not_after": None if days is None else _NOW + days * _DAY + 3600, "days_left": days, "early": False, "name_ok": True, "changed_at": None, **extra}


CERTIFICATES = {"items": [
    cert("Photos", "photos.example.com:443", "warn", "known", 21, "Example Public CA"),
    cert("Proxmox", "192.0.2.10:8006", "ok", "private", 540, "Example Proxmox CA"),
    cert("Router", "192.0.2.1:443", "ok", "self", 3100, "router", name_ok=False),
], "checked_age": 5 * 3600 + 60}

DISKS = [
    {"device": "/dev/sda", "model": "EXAMPLE SSD 1000", "type": "ssd", "size_gb": 931.5, "used": "LVM", "health": "PASSED", "wear": 97, "serial": "EX-0001"},
    {"device": "/dev/sdb", "model": "EXAMPLE HDD 4000", "type": "hdd", "size_gb": 3725.3, "used": "ext4", "health": "PASSED", "wear": None, "serial": None},
    {"device": "/dev/sdc", "model": None, "type": "usb", "size_gb": None, "used": None, "health": None, "wear": None, "serial": None},
]

STORAGE = {"items": [
    {"storage": "local", "type": "dir", "content": "iso,vztmpl", "active": True, "total_gb": 93.9, "used_gb": 23.5, "used_pct": 25.0},
    {"storage": "backup-store", "type": "pbs", "content": "backup", "active": True, "total_gb": 4000, "used_gb": 1200, "used_pct": 30.0},
], "message": None}

HOSTS = {"hosts": [
    {"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None, "containers": [
        {"host": "container-host-a", "host_ip": "192.0.2.10", "id": "abcdef123456", "name": "app_example_d", "image": "docker.io/app_example_d/app_example_d", "status": "running", "ports": [{"host_port": 11434, "container_port": 11434, "protocol": "tcp"}], "cpu": 3.2, "mem_pct": 0.1, "mem_usage": "9MB / 8GB"},
        {"host": "container-host-a", "host_ip": "192.0.2.10", "id": "1111222233334444", "name": "app_example_c", "image": "localhost/app_example_c", "status": "running", "ports": [{"host_port": 8081, "container_port": 8081, "protocol": "tcp"}], "cpu": 3.5, "mem_pct": 1.2, "mem_usage": "93MB / 8GB"},
    ]},
    {"host": "container-host-b", "host_ip": "192.0.2.11", "ok": True, "error": None, "containers": [
        {"host": "container-host-b", "host_ip": "192.0.2.11", "id": "9999888877776666", "name": "app_example_a", "image": "ghcr.io/example/app_example_a", "status": "running", "ports": [], "cpu": None, "mem_pct": 4.0, "mem_usage": "1.3GB / 8GB"},
        {"host": "container-host-b", "host_ip": "192.0.2.11", "id": "5555444433332222", "name": "app_example_b", "image": "ghcr.io/example/music", "status": "exited", "ports": [], "cpu": 0, "mem_pct": 0, "mem_usage": "0B / 8GB"},
    ]},
], "generated_at": "2026-12-20T09:30:00+00:00"}

LOGS = "2026-12-20T09:29:01Z starting\n2026-12-20T09:29:02Z listening on 0.0.0.0:11434\n2026-12-20T09:29:40Z model loaded\n"


def icon_png(draw, size=64):
    """A PNG made here, so no real logo is ever in the repo. draw(x, y) gives (red, green, blue, opacity) for -1..1."""
    rows = b"".join(
        b"\0" + b"".join(bytes(draw(2 * x / size - 1, 2 * y / size - 1)) for x in range(size)) for y in range(size)
    )

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _ring(*colour):
    return lambda x, y: (*colour, 255 if 0.5 < (x * x + y * y) ** 0.5 < 0.95 else 0)


# A coloured shape, a white and a blue version of one shape, and one that fills its square.
ICONS = {
    "a" * 32 + ".png": icon_png(_ring(214, 90, 60)),
    "b" * 32 + ".png": icon_png(_ring(255, 255, 255)),
    "c" * 32 + ".png": icon_png(_ring(30, 90, 190)),
    "d" * 32 + ".png": icon_png(lambda x, y: (240, 180, 40, 255) if abs(y) < 0.9 * (0.5 - x) and x > -0.5 else (35, 40, 50, 255)),
}


def _reading(key, name, state, unit="", group="", words=None, **extra):
    return {"key": key, "name": name, "state": state, "unit": unit, "group": group, "words": words or {},
            "domain": extra.pop("domain", ""), "responding": state != "unavailable",
            "known": state not in (None, "unknown", "unavailable"), **extra}


def _item(item_id, name, room, kind, state, actions, **extra):
    return {"id": item_id, "name": name, "room": room, "type": kind, "state": state, "actions": actions,
            "responding": state not in (None, "unavailable"), "known": state not in (None, "unknown", "unavailable"), **extra}


# The Smart home view, as the server sends it: invented names, 192.0.2.x only.
SMART_HOME = {
    "rooms": [
        {"name": "Lounge", "temperature": _reading("t", "t", "15.0", "°C"), "humidity": _reading("h", "h", "48", "%")},
        {"name": "Hallway", "temperature": _reading("t", "t", "19.7", "°C"), "humidity": _reading("h", "h", "55", "%")},
        {"name": "Bedroom", "temperature": _reading("t", "t", "20.7", "°C"), "humidity": _reading("h", "h", "67", "%")},
        {"name": "Kitchen", "temperature": None, "humidity": None},
        {"name": "Office", "temperature": None, "humidity": None},
        {"name": "Guest room", "temperature": _reading("t", "t", "18.2", "°C"), "humidity": None},
    ],
    "items": [
        _item("lounge-lamp", "Lamp", "Lounge", "light", "on", ["off", "on"], on=True),
        _item("lounge-co2", "CO2", "Lounge", "sensor", "612", []),
        _item("lounge-air-con", "Air con", "Lounge", "climate", "heat", ["set_mode", "set_temperature"],
              mode="heat", action="cooling", current=19.2, target=19.5, minimum=16, maximum=30, step=0.5, modes=["off", "heat", "cool"]),
        _item("lounge-speaker", "Speaker", "Lounge", "media_player", "playing", ["pause", "play", "volume"], volume=18, playing=True),
        _item("lounge-tv", "TV", "Lounge", "media_player", "unavailable", ["pause", "play", "volume"], volume=None, playing=False),
        _item("hall-lights", "Lights", "Hallway", "light", "unavailable", ["off", "on"], on=False),
        _item("hall-motion", "Motion", "Hallway", "binary_sensor", None, []),
        _item("hall-scene-bright", "Bright", "Hallway", "scene", "2026-12-20T10:00:00", ["activate"]),
        _item("hall-scene-dimmed", "Dimmed", "Hallway", "scene", "2026-12-20T10:00:00", ["activate"]),
        _item("hall-scene-night", "Nightlight", "Hallway", "scene", "unknown", ["activate"]),
        _item("hall-heating", "Heating", "Hallway", "climate", "heat", ["set_mode", "set_temperature"],
              mode="heat", action="heating", current=19.4, target=19.4, minimum=5, maximum=30, step=0.5, modes=["off", "heat"]),
        _item("bedroom-heating", "Heating", "Bedroom", "climate", "heat", ["set_mode", "set_temperature"],
              mode="heat", action="idle", current=18.4, target=18.5, minimum=5, maximum=30, step=0.5, modes=[]),
        _item("bedroom-speaker", "Speaker", "Bedroom", "media_player", "paused", ["pause", "play", "volume"], volume=40, playing=False),
        _item("bedroom-tv", "TV", "Bedroom", "media_player", "on", ["off", "on"], power=True, on=True),
        _item("guest-tv", "TV", "Guest room", "media_player", "off", ["off"], power=True, on=False),
        _item("kitchen-speaker", "Speaker", "Kitchen", "media_player", "paused", ["pause", "play", "volume"], volume=None, playing=False),
        _item("office-screen", "Screen", "Office", "switch", "on", ["off", "on"], on=True),
    ],
    "people": [_reading("alex", "Alex", "home"), _reading("sam", "Sam", "not_home", words={"home": "Home", "not_home": "Away"})],
    "internet": [_reading("download", "Download", "99.2", "Mbit/s"), _reading("upload", "Upload", "69", "Mbit/s"),
                 _reading("ping", "Ping", "43", "ms")],
    "whole_house": [
        _reading("air-con-power", "Using now", "0", "W", "Air con energy"),
        _reading("air-con-energy", "Total so far", "95", "kWh", "Air con energy"),
        _reading("internet-link", "Internet link", "on", group="Network", words={"on": "Online", "off": "Offline"}),
        _reading("updates", "Updates", "0", group="Other", words={"0": "Up to date"}),
        _reading("shopping", "Shopping list", "unknown", group="Other"),
    ],
    "alarm": _reading("alarm", "Alarm", "disarmed"),
    "weather": _reading("weather", "Outside", "partlycloudy", temperature=5.7, humidity=91, domain="weather"),
    "ha_link": "http://192.0.2.30:8123",
}


def smart_action(item_id, body):
    """What the fake server answers to one control: the item as Home Assistant now reports it."""
    items = [dict(x) for x in SMART_HOME["items"]]
    item = next((x for x in items if x["id"] == item_id), None)
    if item is None:
        return {"detail": "No such item"}
    action, value = (body or {}).get("action"), (body or {}).get("value")
    if action in ("on", "off"):
        item.update(state=action, on=action == "on")
    elif action == "set_mode":
        item.update(mode=value, state=value)
    elif action == "set_temperature":
        item.update(target=value)
    elif action == "volume":
        item.update(volume=value)
    elif action in ("play", "pause"):
        item.update(playing=action == "play", state="playing" if action == "play" else "paused")
    return {"item": item, "message": f"{item['name']} sent"}

HISTORY_SPAN = {"hour": 3600, "day": 86400, "week": 604800}
HISTORY_METRICS = {
    "host": [("cpu", "CPU", "%"), ("mem", "Memory", "%"), ("disk", "Disk I/O wait", "%"), ("net", "Network", "MB/s")],
    "vm": [("cpu", "CPU", "%"), ("mem", "Memory", "%"), ("disk", "Disk", "MB/s"), ("net", "Network", "MB/s")],
}


def history(subject, name, status, window):
    """Sample history in the shape the API returns: 60 points, one gap (host), none when the VM is off."""
    span = HISTORY_SPAN[window]
    step = span // 60
    t0 = 1766232000
    metrics = []
    for idx, (key, label, unit) in enumerate(HISTORY_METRICS[subject]):
        points = []
        for i in range(60):
            if subject == "vm" and status != "running":
                v = None
            elif subject == "host" and i == 40:
                v = None  # a gap, shown as a break in the line, never as zero
            else:
                base = {"cpu": 22, "mem": 55, "disk": 1.2, "net": 2.5}[key]
                v = round(base + base * 0.4 * math.sin(i / 5 + idx), 1)
            points.append({"t": t0 + i * step, "v": v})
        vals = [q["v"] for q in points if q["v"] is not None]
        peak = round(max(vals) * 1.15, 1) if vals else None
        average = round(sum(vals) / len(vals), 1) if vals else None
        metrics.append({"key": key, "label": label, "unit": unit, "points": points, "average": average,
                        "peak": peak, "current": vals[-1] if vals else None,
                        "current_source": "live" if vals and key in ("cpu", "mem") else ("saved" if vals else None)})
    return {"subject": subject, "name": name if subject == "vm" else "pve-node", "status": status if subject == "vm" else "online",
            "range": window, "time_zone": "UTC", "step_seconds": step, "metrics": metrics}
