"""Disk SMART (#19): parsing SATA, NVMe and SAS replies, limits by disk type, refused reads and the 30-minute cache.
Sample figures only (placeholder devices, example values)."""
import httpx
from fastapi.testclient import TestClient

import app as app_module
import smart_health
from app import create_app
from conftest import NODE, SITE, sign_in_admin, healthy_routes, make_pve_transport, pve_settings

SATA = {"type": "sata", "health": "PASSED", "attributes": [
    {"id": 5, "name": "Reallocated_Sector_Ct", "raw": "0"},
    {"id": 9, "name": "Power_On_Hours", "raw": "18342"},
    {"id": 194, "name": "Temperature_Celsius", "raw": "41 (Min/Max 22/55)"},
    {"id": 197, "name": "Current_Pending_Sector", "raw": "2"},
]}
NVME = {"type": "nvme", "text": "SMART/Health Information\nTemperature:  68 Celsius\nPower On Hours:  9,120\n"
                                "Media and Data Integrity Errors:  0\n"}
SAS = {"type": "sas", "text": "Current Drive Temperature:     33 C\nAccumulated power on time, hours:minutes 4000:12\n"
                              "Elements in grown defect list: 7\n"}


def test_sata_attributes_give_temperature_hours_and_errors():
    reading = smart_health.parse(SATA)
    assert reading["state"] == "ok" and reading["temperature_c"] == 41 and reading["power_on_hours"] == 18342
    assert reading["errors"] == {"reallocated_sector_ct": 0, "current_pending_sector": 2}


def test_nvme_text_gives_temperature_and_hours_with_thousands_separator():
    reading = smart_health.parse(NVME)
    assert reading["temperature_c"] == 68 and reading["power_on_hours"] == 9120
    assert reading["errors"] == {"media_and_data_integrity_errors": 0}


def test_sas_text_gives_temperature_hours_and_defects():
    reading = smart_health.parse(SAS)
    assert reading["temperature_c"] == 33 and reading["power_on_hours"] == 4000
    assert reading["errors"] == {"grown_defect_list": 7}


def test_missing_or_refused_values_are_not_reported_not_guessed():
    assert smart_health.parse({"type": "sata", "attributes": []})["state"] == "not_reported"
    assert smart_health.parse({"type": "nvme", "text": "no numbers here"})["temperature_c"] is None
    assert smart_health.parse(None)["state"] == "not_reported"
    refused = smart_health.not_reported("denied")
    assert refused["state"] == "not_reported" and refused["temperature_c"] is None


def test_limits_depend_on_disk_type():
    assert smart_health.limit_for(smart_health.disk_kind("nvme", None)) == 70
    assert smart_health.limit_for(smart_health.disk_kind("ssd", "Samsung SSD 870")) == 70
    assert smart_health.limit_for(smart_health.disk_kind("hdd", "WDC WD40")) == 50
    assert smart_health.limit_for(smart_health.disk_kind("unknown", None)) is None


def test_temperature_state_is_over_at_the_limit_and_unknown_without_one():
    assert smart_health.temperature_state(70, 70) == "over"
    assert smart_health.temperature_state(69, 70) == "ok"
    assert smart_health.temperature_state(None, 70) == "unknown"
    assert smart_health.temperature_state(40, None) == "unknown"


def client(tmp_path, routes, **kwargs):
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes, **kwargs),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    return sign_in_admin(TestClient(app, base_url=SITE))


def disk_routes(smart_reply):
    routes = healthy_routes()
    routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sda", "type": "hdd", "model": "WDC WD40 sample", "size": 4_000_000_000_000},
        {"devpath": "/dev/nvme0n1", "type": "nvme", "model": "Sample NVMe 1TB", "size": 1_000_000_000_000},
    ]
    # The mock answers by path only, so both disks get the same SMART reply; their limits still differ.
    routes[f"/api2/json/nodes/{NODE}/disks/smart"] = smart_reply
    return routes


def hot_sata(celsius):
    return dict(SATA, attributes=[dict(a, raw=f"{celsius} (Min/Max 22/60)") if a["name"] == "Temperature_Celsius" else a
                                  for a in SATA["attributes"]])


def test_hdd_over_its_limit_is_flagged_and_nvme_at_the_same_reading_is_not(tmp_path):
    items = client(tmp_path, disk_routes(hot_sata(55))).get("/api/disks/smart").json()["items"]
    by_device = {i["device"]: i for i in items}
    hdd, nvme = by_device["/dev/sda"], by_device["/dev/nvme0n1"]
    assert hdd["kind"] == "hdd" and hdd["limit_c"] == 50 and hdd["temperature_c"] == 55
    assert hdd["temperature_state"] == "over"
    assert nvme["kind"] == "nvme" and nvme["limit_c"] == 70 and nvme["temperature_c"] == 55
    assert nvme["temperature_state"] == "ok"


def test_refused_smart_read_is_not_reported_and_the_listing_still_works(tmp_path):
    body = client(tmp_path, disk_routes(None), status_overrides={"/disks/smart": 403}).get("/api/disks/smart").json()
    assert len(body["items"]) == 2
    assert all(i["state"] == "not_reported" and i["temperature_c"] is None for i in body["items"])
    assert all(i["temperature_state"] == "unknown" for i in body["items"])
    assert all(isinstance(i["reason"], str) and i["reason"] for i in body["items"])


def test_smart_is_read_once_per_thirty_minutes_not_on_every_refresh(tmp_path):
    record = []
    web = client(tmp_path, disk_routes(SATA), record=record)
    web.get("/api/disks/smart")
    first = len([p for _, p, _ in record if p.endswith("/disks/smart")])
    web.get("/api/disks/smart")
    second = len([p for _, p, _ in record if p.endswith("/disks/smart")])
    assert first == 2  # one read per disk on the first call
    assert second == first  # the second call is served from the 30-minute cache


def test_refused_and_failed_reads_are_told_apart(tmp_path):
    refused = client(tmp_path, disk_routes(None), status_overrides={"/disks/smart": 403}).get("/api/disks/smart").json()
    assert {i["access"] for i in refused["items"]} == {"refused"}
    failed = client(tmp_path, disk_routes(None), status_overrides={"/disks/smart": 500}).get("/api/disks/smart").json()
    assert {i["access"] for i in failed["items"]} == {"failed"}


def test_a_result_where_every_read_failed_is_not_kept(tmp_path):
    record = []
    web = client(tmp_path, disk_routes(None), status_overrides={"/disks/smart": 500}, record=record)
    web.get("/api/disks/smart")
    first = len([p for _, p, _ in record if p.endswith("/disks/smart")])
    web.get("/api/disks/smart")
    second = len([p for _, p, _ in record if p.endswith("/disks/smart")])
    assert second == first * 2  # the failed result was not cached, so the second call asked again


def test_access_is_ok_for_a_good_read(tmp_path):
    items = client(tmp_path, disk_routes(SATA)).get("/api/disks/smart").json()["items"]
    assert {i["access"] for i in items} == {"ok"}


def test_a_partly_failed_read_is_tried_again_within_a_minute(tmp_path, monkeypatch):
    """One disk's read fails, the other works: the result is kept one minute, so the failed disk is asked again soon."""
    record = []
    inner = make_pve_transport(disk_routes(SATA))

    def handler(request: httpx.Request) -> httpx.Response:
        record.append((request.method, request.url.path, None))
        if request.url.path.endswith("/disks/smart") and request.url.params.get("disk") == "/dev/sda":
            return httpx.Response(500, text="timeout")
        return inner.handle_request(request)

    class Clock:
        now = 1000.0

    class FakeTime:
        def __getattr__(self, name):
            return getattr(__import__("time"), name)

        def monotonic(self):
            return Clock.now

    monkeypatch.setattr(app_module, "time", FakeTime())
    app = create_app(pve_settings(), pve_transport=httpx.MockTransport(handler),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    web = sign_in_admin(TestClient(app, base_url=SITE))

    def smart_reads():
        return len([p for _, p, _ in record if p.endswith("/disks/smart")])

    first = web.get("/api/disks/smart").json()["items"]
    assert {i["device"]: i["access"] for i in first} == {"/dev/sda": "failed", "/dev/nvme0n1": "ok"}
    assert smart_reads() == 2
    Clock.now += 30
    web.get("/api/disks/smart")
    assert smart_reads() == 2  # still within the one minute
    Clock.now += 31
    again = web.get("/api/disks/smart").json()["items"]
    assert smart_reads() == 4  # tried again after a minute
    assert {i["device"]: i["access"] for i in again} == {"/dev/sda": "failed", "/dev/nvme0n1": "ok"}
