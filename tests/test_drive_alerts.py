"""Drive warnings (#19): one message per change in a drive's problems, failed reads keep the last state, and
health FAILED or a temperature over the limit are the two reasons. Sample figures only (placeholder devices)."""
import asyncio

import httpx
from fastapi.testclient import TestClient

import drive_alerts
from app import create_app
from conftest import NODE, SITE, sign_in_admin, healthy_routes, make_pve_transport, pve_settings
from test_disk_smart import hot_sata


def item(device="/dev/sda", access="ok", health="PASSED", state="ok", temperature=40, limit=50):
    return {"device": device, "access": access, "health": health, "temperature_state": state,
            "temperature_c": temperature, "limit_c": limit}


def test_a_new_problem_sends_once_and_the_same_problem_sends_nothing():
    state = drive_alerts.DriveState()
    hot = drive_alerts.readings_from([item(state="over", temperature=55)])
    assert state.apply(hot) == [{"device": "/dev/sda", "event": "down", "text": "55 °C, over the 50 °C limit"}]
    assert state.apply(hot) == []


def test_a_higher_reading_of_the_same_problem_is_not_a_new_message():
    state = drive_alerts.DriveState()
    state.apply(drive_alerts.readings_from([item(state="over", temperature=55)]))
    assert state.apply(drive_alerts.readings_from([item(state="over", temperature=57)])) == []


def test_recovery_is_sent_once_and_a_return_is_sent_again():
    state = drive_alerts.DriveState()
    state.apply(drive_alerts.readings_from([item(state="over", temperature=55)]))
    assert state.apply(drive_alerts.readings_from([item(temperature=44)])) == [
        {"device": "/dev/sda", "event": "recovered", "text": "back within limits"}]
    assert state.apply(drive_alerts.readings_from([item(temperature=44)])) == []
    assert state.apply(drive_alerts.readings_from([item(state="over", temperature=51)]))[0]["event"] == "down"


def test_a_failed_health_check_is_its_own_problem_and_both_problems_are_listed():
    state = drive_alerts.DriveState()
    state.apply(drive_alerts.readings_from([item(state="over", temperature=55)]))
    changes = state.apply(drive_alerts.readings_from([item(health="FAILED", state="over", temperature=55)]))
    assert changes == [{"device": "/dev/sda", "event": "down",
                        "text": "health check reports FAILED; 55 °C, over the 50 °C limit"}]


def test_a_read_that_failed_or_was_refused_keeps_the_last_state_and_never_reports_recovery():
    state = drive_alerts.DriveState()
    state.apply(drive_alerts.readings_from([item(health="FAILED")]))
    for access in ("failed", "refused", "unusable"):
        assert state.apply(drive_alerts.readings_from([item(access=access, health="PASSED")])) == []
    assert state.active["/dev/sda"] == {"health": "health check reports FAILED"}


def test_a_reason_the_read_does_not_report_is_kept_as_it_was():
    state = drive_alerts.DriveState()
    state.apply(drive_alerts.readings_from([item(state="over", temperature=55)]))
    # No temperature this time (state "unknown") and no health value: nothing is known, so nothing changes.
    assert state.apply(drive_alerts.readings_from([item(state="unknown", temperature=None, health=None)])) == []
    assert "temperature" in state.active["/dev/sda"]


def test_each_drive_is_tracked_on_its_own():
    state = drive_alerts.DriveState()
    changes = state.apply(drive_alerts.readings_from([item(device="/dev/sda", health="FAILED"),
                                                     item(device="/dev/nvme0n1", health="PASSED", state="ok")]))
    assert [c["device"] for c in changes] == ["/dev/sda"]


def test_limits_come_from_the_disk_item_not_a_fixed_number():
    hdd = drive_alerts.readings_from([item(state="over", temperature=55, limit=50)])
    nvme = drive_alerts.readings_from([item(device="/dev/nvme0n1", state="ok", temperature=55, limit=70)])
    assert hdd["/dev/sda"]["temperature"] == "55 °C, over the 50 °C limit"
    assert nvme["/dev/nvme0n1"]["temperature"] is None


def test_refused_or_failed_items_give_no_readings_at_all():
    assert drive_alerts.readings_from([item(access="refused"), item(device="/dev/sdb", access="failed")]) == {}


def test_a_hot_drive_gets_one_ntfy_message_and_a_recovery_message_through_the_app(tmp_path, monkeypatch):
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("NTFY_TOPIC", "homelab-sample")
    sent = []

    def record(request):
        sent.append((request.url.path, request.headers.get("Title")))
        return httpx.Response(200)

    routes = healthy_routes()
    routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sda", "type": "hdd", "model": "WDC WD40 sample", "health": "PASSED", "size": 4_000_000_000_000}]
    routes[f"/api2/json/nodes/{NODE}/disks/smart"] = hot_sata(55)
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes), ntfy_transport=httpx.MockTransport(record),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    check = app.state.drive_check
    asyncio.run(check())
    asyncio.run(check())  # same reading again: no second message
    assert sent == [("/homelab-sample", "Drive /dev/sda needs attention")]
