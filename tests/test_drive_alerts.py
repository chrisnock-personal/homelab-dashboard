"""Drive warnings (#19): one message per change in a drive's problems, a change is kept only once delivered,
health is read as Proxmox reports it (FAILED!, a SAS sentence, healthy words), and a failed read keeps the
last state. Sample figures only (placeholder devices)."""
import asyncio

import httpx
from fastapi.testclient import TestClient

import drive_alerts
from app import create_app
from conftest import NODE, SITE, sign_in_admin, healthy_routes, make_pve_transport, pve_settings
from test_disk_smart import hot_sata

SAS_TEXT = "SMART Health Status: FAILURE PREDICTED - replace this disk soon"


def item(device="/dev/sda", access="ok", health="PASSED", state="ok", temperature=40, limit=50):
    return {"device": device, "access": access, "health": health, "temperature_state": state,
            "temperature_c": temperature, "limit_c": limit}


def settle(state, readings):
    """Apply a read and confirm every change as delivered, the way the app does after a successful send."""
    changes = state.apply(readings)
    for change in changes:
        state.confirm(change)
    return changes


def test_a_new_problem_sends_once_and_the_same_problem_sends_nothing():
    state = drive_alerts.DriveState()
    hot = drive_alerts.readings_from([item(state="over", temperature=55)])
    assert settle(state, hot) == [{"device": "/dev/sda", "event": "down", "state": {"temperature": "55 °C, over the 50 °C limit"},
                                   "text": "55 °C, over the 50 °C limit"}]
    assert settle(state, hot) == []


def test_a_higher_reading_of_the_same_problem_is_not_a_new_message():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(state="over", temperature=55)]))
    assert settle(state, drive_alerts.readings_from([item(state="over", temperature=57)])) == []
    assert state.active["/dev/sda"] == {"temperature": "57 °C, over the 50 °C limit"}


def test_recovery_is_sent_once_and_a_return_is_sent_again():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(state="over", temperature=55)]))
    assert settle(state, drive_alerts.readings_from([item(temperature=44)])) == [
        {"device": "/dev/sda", "event": "recovered", "state": {}, "text": "back within limits"}]
    assert settle(state, drive_alerts.readings_from([item(temperature=44)])) == []
    assert settle(state, drive_alerts.readings_from([item(state="over", temperature=51)]))[0]["event"] == "down"


def test_a_failed_health_check_is_its_own_problem_and_both_problems_are_listed():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(state="over", temperature=55)]))
    changes = settle(state, drive_alerts.readings_from([item(health="FAILED", state="over", temperature=55)]))
    assert changes == [{"device": "/dev/sda", "event": "down", "state": {
        "health": "health check reports FAILED", "temperature": "55 °C, over the 50 °C limit"},
        "text": "health check reports FAILED; 55 °C, over the 50 °C limit"}]


def test_proxmox_failed_with_an_exclamation_mark_is_a_problem():
    """Proxmox stores smartctl's text, and a failing ATA or NVMe drive reads FAILED! (with the mark)."""
    state = drive_alerts.DriveState()
    changes = settle(state, drive_alerts.readings_from([item(health="FAILED!")]))
    assert changes == [{"device": "/dev/sda", "event": "down", "state": {"health": "health check reports FAILED!"},
                        "text": "health check reports FAILED!"}]


def test_a_sas_style_failure_sentence_is_a_problem_with_its_text():
    state = drive_alerts.DriveState()
    changes = settle(state, drive_alerts.readings_from([item(health=SAS_TEXT)]))
    assert changes[0]["event"] == "down"
    assert changes[0]["text"] == f"health check reports {SAS_TEXT}"


def test_passed_and_ok_are_healthy_so_a_failed_drive_that_passes_again_recovers():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(health="FAILED!")]))
    assert settle(state, drive_alerts.readings_from([item(health="OK")])) == [
        {"device": "/dev/sda", "event": "recovered", "state": {}, "text": "back within limits"}]


def test_values_that_say_nothing_keep_the_previous_state():
    for word in ("UNKNOWN", "", "SMART Disabled", "  "):
        state = drive_alerts.DriveState()
        settle(state, drive_alerts.readings_from([item(health="FAILED!")]))
        assert settle(state, drive_alerts.readings_from([item(health=word)])) == [], word
        assert state.active["/dev/sda"] == {"health": "health check reports FAILED!"}, word


def test_a_failed_send_is_tried_again_at_the_next_check_until_it_is_delivered():
    state = drive_alerts.DriveState()
    reading = drive_alerts.readings_from([item(health="FAILED!")])
    first = state.apply(reading)  # the send is refused: not confirmed
    assert [c["event"] for c in first] == ["down"]
    again = state.apply(reading)
    assert again == first  # same change again, because nothing was kept
    state.confirm(again[0])
    assert state.apply(reading) == []


def test_a_failed_recovery_message_is_tried_again_too():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(health="FAILED!")]))
    recovered = state.apply(drive_alerts.readings_from([item(health="PASSED")]))  # not delivered
    assert [c["event"] for c in recovered] == ["recovered"]
    assert [c["event"] for c in state.apply(drive_alerts.readings_from([item(health="PASSED")]))] == ["recovered"]


def test_a_read_that_failed_keeps_the_last_state_and_never_reports_recovery():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(health="FAILED")]))
    # The SMART read failed and disk list says nothing: nothing is known, so nothing changes.
    for access in ("failed", "refused", "unusable"):
        assert settle(state, drive_alerts.readings_from([item(access=access, health=None)])) == [], access
    assert state.active["/dev/sda"] == {"health": "health check reports FAILED"}


def test_health_is_used_even_when_the_smart_read_failed():
    """A dying drive can be why the read failed, so the disk list's health still counts."""
    state = drive_alerts.DriveState()
    changes = settle(state, drive_alerts.readings_from([item(access="refused", health="FAILED!")]))
    assert changes[0]["text"] == "health check reports FAILED!"


def test_temperature_is_not_used_when_the_smart_read_was_not_ok():
    readings = drive_alerts.readings_from([item(access="failed", state="over", temperature=55)])
    assert "temperature" not in readings["/dev/sda"]
    assert readings["/dev/sda"] == {"health": None}  # the healthy health value still counts


def test_a_reason_the_read_does_not_report_is_kept_as_it_was():
    state = drive_alerts.DriveState()
    settle(state, drive_alerts.readings_from([item(state="over", temperature=55)]))
    # No temperature this time (state "unknown") and no health value: nothing is known, so nothing changes.
    assert settle(state, drive_alerts.readings_from([item(state="unknown", temperature=None, health=None)])) == []
    assert "temperature" in state.active["/dev/sda"]


def test_each_drive_is_tracked_on_its_own():
    state = drive_alerts.DriveState()
    changes = settle(state, drive_alerts.readings_from([item(device="/dev/sda", health="FAILED!"),
                                                        item(device="/dev/nvme0n1", health="PASSED", state="ok")]))
    assert [c["device"] for c in changes] == ["/dev/sda"]


def test_limits_come_from_the_disk_item_not_a_fixed_number():
    hdd = drive_alerts.readings_from([item(state="over", temperature=55, limit=50)])
    nvme = drive_alerts.readings_from([item(device="/dev/nvme0n1", state="ok", temperature=55, limit=70)])
    assert hdd["/dev/sda"]["temperature"] == "55 °C, over the 50 °C limit"
    assert nvme["/dev/nvme0n1"]["temperature"] is None


def test_an_item_without_a_device_gives_no_readings():
    assert drive_alerts.readings_from([{"health": "FAILED!", "access": "ok"}]) == {}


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


def test_a_refused_message_is_sent_again_at_the_next_check(tmp_path, monkeypatch):
    """ntfy refuses the first send (HTTP 500), so the drive's problem is not kept and the next check sends it again."""
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("NTFY_TOPIC", "homelab-sample")
    replies = iter([500, 200])
    sent = []

    def record(request):
        sent.append(request.headers.get("Title"))
        return httpx.Response(next(replies))

    routes = healthy_routes()
    routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sda", "type": "hdd", "model": "WDC WD40 sample", "health": "FAILED!", "size": 4_000_000_000_000}]
    routes[f"/api2/json/nodes/{NODE}/disks/smart"] = hot_sata(40)
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes), ntfy_transport=httpx.MockTransport(record),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    check = app.state.drive_check
    asyncio.run(check())  # refused by ntfy
    asyncio.run(check())  # tried again and delivered
    asyncio.run(check())  # delivered already: no third message
    assert sent == ["Drive /dev/sda needs attention", "Drive /dev/sda needs attention"]


def test_the_same_path_on_two_hosts_is_two_drives():
    items = [{"device": "/dev/sda", "health": "PASSED", "host": "default", "host_name": "one"},
             {"device": "/dev/sda", "health": "FAILED!", "host": "two", "host_name": "two"}]
    readings = drive_alerts.readings_from(items, "default")
    assert readings == {"/dev/sda": {"health": None}, "/dev/sda on two": {"health": "health check reports FAILED!"}}
