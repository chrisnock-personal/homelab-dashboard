"""Disk SMART (#19): Proxmox's disks/smart only accepts a full device path (/dev/...), so the read must send the path,
not the bare name. The fake Proxmox below refuses anything that does not match Proxmox's own rule with HTTP 400.
Sample figures only (placeholder devices)."""
import re

import httpx
from fastapi.testclient import TestClient

from app import create_app
from conftest import NODE, SITE, healthy_routes, make_pve_transport, pve_settings, sign_in_admin

# Proxmox's rule for the disk parameter of disks/smart (pve-storage API2/Disks.pm)
PROXMOX_DISK = re.compile(r"^/dev/[a-zA-Z0-9\/]+$")
SATA = {"type": "sata", "health": "PASSED", "attributes": [
    {"id": 9, "name": "Power_On_Hours", "raw": "18342"},
    {"id": 194, "name": "Temperature_Celsius", "raw": "41 (Min/Max 22/55)"},
]}


class StrictProxmox(httpx.MockTransport):
    """Like the shared fake, but a disks/smart call whose disk does not match Proxmox's rule gets a 400."""

    def __init__(self, routes, seen):
        inner = make_pve_transport(routes, record=None)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/disks/smart"):
                disk = request.url.params.get("disk", "")
                seen.append(disk)
                if not PROXMOX_DISK.match(disk):
                    return httpx.Response(400, json={"message": "disk: invalid value"})
            return inner.handle_request(request)

        super().__init__(handler)


def client(tmp_path, seen):
    routes = healthy_routes()
    routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sda", "type": "sata", "model": "EXAMPLE SATA 4TB", "size": 4_000_000_000_000},
        {"devpath": "/dev/disk/../bad", "type": "sata", "model": "Odd path", "size": 1},
    ]
    routes[f"/api2/json/nodes/{NODE}/disks/smart"] = SATA
    app = create_app(pve_settings(), pve_transport=StrictProxmox(routes, seen),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    return sign_in_admin(TestClient(app, base_url=SITE))


def test_smart_read_sends_the_full_device_path_and_gets_a_value(tmp_path):
    seen = []
    items = client(tmp_path, seen).get("/api/disks/smart").json()["items"]
    good = next(i for i in items if i["device"] == "/dev/sda")
    assert "/dev/sda" in seen and "sda" not in seen
    assert good["access"] == "ok" and good["temperature_c"] == 41 and good["power_on_hours"] == 18342


def test_a_path_proxmox_would_refuse_is_not_sent(tmp_path):
    seen = []
    items = client(tmp_path, seen).get("/api/disks/smart").json()["items"]
    bad = next(i for i in items if i["device"] == "/dev/disk/../bad")
    assert bad["access"] == "unusable"
    assert all(PROXMOX_DISK.match(d) for d in seen)
