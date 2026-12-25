"""Action log (#22): every action writes its start before it is sent and its result after; only admins read it."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from activity_log import ANONYMOUS, UNKNOWN, ActionLog, ActivityError, day_epoch
from app import create_app
from conftest import SITE, admin_client, sign_in_admin, make_pve_transport, pve_settings, healthy_routes
from people import PeopleStore


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


# ---------- the store ----------

def test_a_finished_action_shows_its_result(tmp_path):
    log = ActionLog(tmp_path / "a.jsonl", clock=Clock())
    entry = log.begin("Sam", "VM 101 on pve", "stop")
    log.finish(entry, True, "Done")
    [row] = log.entries()
    assert row["who"] == "Sam" and row["target"] == "VM 101 on pve" and row["action"] == "stop"
    assert row["ok"] is True and row["result"] == "Done"


def test_a_start_with_no_result_is_unknown_after_a_restart_in_the_middle(tmp_path):
    path = tmp_path / "a.jsonl"
    ActionLog(path, clock=Clock()).begin("Sam", "VM 101 on pve", "reboot")  # then the process dies
    [row] = ActionLog(path, clock=Clock()).entries()
    assert row["ok"] is None and row["result"] == UNKNOWN


def test_newest_first_and_filters_by_person_target_and_date(tmp_path):
    clock = Clock(1_000_000.0)
    log = ActionLog(tmp_path / "a.jsonl", clock=clock)
    log.finish(log.begin("Sam", "VM 101 on pve", "start"), True, "Done")
    clock.now += 3600
    log.finish(log.begin("Mia", "Container app_example_d on host-a", "restart"), False, "Failed: timed out")
    clock.now += 86400
    log.begin(None, "VM 111 on pve", "stop")
    rows = log.entries()
    assert [r["who"] for r in rows] == [ANONYMOUS, "Mia", "Sam"]
    assert [r["who"] for r in log.entries(who="Mia")] == ["Mia"]
    assert [r["target"] for r in log.entries(target="container")] == ["Container app_example_d on host-a"]
    assert [r["who"] for r in log.entries(day_from=1_000_000.0 + 3000, day_to=1_000_000.0 + 3700)] == ["Mia"]


def test_prune_drops_entries_older_than_the_retention_period(tmp_path):
    clock = Clock(1_000_000.0)
    log = ActionLog(tmp_path / "a.jsonl", clock=clock, retention_days=90)
    log.finish(log.begin("Sam", "VM 101 on pve", "start"), True, "Done")
    clock.now += 91 * 86400
    recent = log.begin("Mia", "VM 111 on pve", "start")
    log.finish(recent, True, "Done")
    assert log.prune() == 2
    assert [r["who"] for r in log.entries()] == ["Mia"]


def test_a_torn_last_line_is_skipped_not_shown(tmp_path):
    path = tmp_path / "a.jsonl"
    log = ActionLog(path, clock=Clock())
    log.finish(log.begin("Sam", "VM 101 on pve", "start"), True, "Done")
    with path.open("a") as fh:
        fh.write('{"kind":"started","id":"x"')  # cut short by a crash
    assert [r["who"] for r in log.entries()] == ["Sam"]


def test_an_entry_after_a_torn_line_is_shown(tmp_path):
    path = tmp_path / "a.jsonl"
    log = ActionLog(path, clock=Clock())
    with path.open("a") as fh:
        fh.write('{"kind":"started","id":"x"')  # cut short by a crash, no newline
    log.finish(log.begin("Sam", "VM 101 on pve", "start"), True, "Done")
    log.begin("Mia", "VM 111 on pve", "stop")  # the action after the crash
    assert sorted(r["who"] for r in log.entries()) == ["Mia", "Sam"]


def test_prune_runs_at_most_once_a_day_and_a_failure_is_ignored(tmp_path):
    clock = Clock(1_000_000.0)
    log = ActionLog(tmp_path / "a.jsonl", clock=clock, retention_days=90)
    log.finish(log.begin("Sam", "VM 101 on pve", "start"), True, "Done")
    clock.now += 91 * 86400
    log.prune_if_due()
    assert log.entries() == []
    log.finish(log.begin("Mia", "VM 111 on pve", "start"), True, "Done")
    clock.now += 3600
    log.prune_if_due()  # not due yet, nothing is read or removed
    clock.now -= 91 * 86400
    assert [r["who"] for r in log.entries()] == ["Mia"]
    bad = ActionLog(tmp_path / "b.jsonl", clock=clock)
    bad.prune = lambda: (_ for _ in ()).throw(OSError("disk gone"))
    bad.prune_if_due()  # must not raise


def test_begin_raises_when_the_log_cannot_be_written(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    log = ActionLog(blocker / "a.jsonl", clock=Clock())
    with pytest.raises(ActivityError):
        log.begin("Sam", "VM 101 on pve", "start")


def test_day_epoch_takes_a_date_and_refuses_other_text():
    assert day_epoch(None) is None
    assert day_epoch("2026-12-23") is not None
    with pytest.raises(ActivityError):
        day_epoch("23/12/2026")


# ---------- over HTTP ----------

def make_app(tmp_path, transport=None, activity_file=None):
    return create_app(
        pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json",
        chores_file=tmp_path / "chores.json", events_file=tmp_path / "events.json",
        activity_file=activity_file or tmp_path / "activity.jsonl",
        pve_transport=transport or make_pve_transport(healthy_routes()),
    )


def test_vm_actions_are_logged_with_who_and_the_result(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/vms/111/start").status_code == 200
    # A signed-out visitor cannot stop a VM at all (#108), so nothing is logged for them.
    anon = TestClient(app, base_url=SITE)
    assert anon.post("/api/vms/101/stop").status_code == 401
    assert admin.post("/api/vms/101/stop").status_code == 200
    rows = admin.get("/api/activity").json()["items"]
    assert [(r["who"], r["target"], r["action"], r["result"]) for r in rows] == [
        ("Owner", "VM 101 on default", "stop", "Done"),
        ("Owner", "VM 111 on default", "start", "Done"),
    ]


def test_a_failed_action_is_logged_as_failed(tmp_path):
    transport = make_pve_transport(healthy_routes(), status_overrides={"/status/start": 403})
    app = make_app(tmp_path, transport=transport)
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/vms/111/start").status_code == 403
    [row] = admin.get("/api/activity").json()["items"]
    assert row["ok"] is False and row["result"].startswith("Failed: ")


def test_an_action_prunes_entries_older_than_90_days(tmp_path):
    path = tmp_path / "activity.jsonl"
    old = ActionLog(path, clock=Clock(1.0))  # a start in 1970
    old.finish(old.begin("Old Person", "VM 1 on default", "start"), True, "Done")
    app = make_app(tmp_path, activity_file=path)
    assert sign_in_admin(TestClient(app, base_url=SITE)).post("/api/vms/111/start").status_code == 200
    assert "Old Person" not in path.read_text(encoding="utf-8")
    assert "VM 111" in path.read_text(encoding="utf-8")


def test_an_action_is_not_sent_when_its_start_cannot_be_written(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    record: list = []
    app = make_app(tmp_path, transport=make_pve_transport(healthy_routes(), record=record), activity_file=blocker / "activity.jsonl")
    r = sign_in_admin(TestClient(app, base_url=SITE)).post("/api/vms/111/start")
    assert r.status_code == 503 and "Nothing was done" in r.json()["detail"]
    assert not [call for call in record if call[0] == "POST"]


def test_only_admins_read_the_log(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    admin.post("/api/vms/111/start")
    member = TestClient(app, base_url=SITE)
    sam = PeopleStore(people_path).add("Sam", "#cc6633", "2222", False)
    assert member.post("/api/session", json={"id": sam["id"], "pin": "2222"}).status_code == 200
    assert member.get("/api/activity").status_code == 403
    assert TestClient(app, base_url=SITE).get("/api/activity").status_code == 401


def test_the_log_filters_by_person_and_refuses_a_bad_date(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/111/start")
    assert len(admin.get("/api/activity", params={"who": "Owner"}).json()["items"]) == 1
    assert admin.get("/api/activity", params={"who": "Nobody"}).json()["items"] == []
    assert admin.get("/api/activity", params={"day_from": "23-12-2026"}).status_code == 400


def test_adding_a_person_is_logged_by_name_without_the_pin(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/people", json={"name": "Lee", "colour": "#336699", "pin": "5566", "admin": False}).status_code == 200
    [row] = admin.get("/api/activity").json()["items"]
    assert row["target"] == "Person Lee" and row["action"] == "add" and row["result"] == "Done"
    raw = (tmp_path / "activity.jsonl").read_text()
    assert "5566" not in raw
    assert json.loads(raw.splitlines()[0])["kind"] == "started"


# ---------- size cap (#195) ----------

def test_no_size_cap_by_default_keeps_every_recent_entry(tmp_path):
    clock = Clock()
    log = ActionLog(tmp_path / "a.jsonl", clock=clock)
    for i in range(20):
        log.finish(log.begin("Sam", f"VM {i} on pve", "stop"), True, "Done")
        clock.now += 1
    assert log.prune() == 0
    assert len(log.entries(limit=100)) == 20


def test_size_cap_drops_the_oldest_finished_actions_first(tmp_path):
    clock = Clock()
    path = tmp_path / "a.jsonl"
    log = ActionLog(path, clock=clock)
    for i in range(30):
        log.finish(log.begin("Sam", f"VM {i} on pve", "stop"), True, "Done")
        clock.now += 1
    before = path.stat().st_size
    capped = ActionLog(path, clock=clock, max_bytes=before // 2)
    removed = capped.prune()
    assert removed > 0
    assert path.stat().st_size <= before // 2
    rows = capped.entries(limit=100)
    assert rows, "newest entries must remain"
    # The newest entry survives; the oldest is the one removed.
    assert any(r["target"] == "VM 29 on pve" for r in rows)
    assert not any(r["target"] == "VM 0 on pve" for r in rows)


def test_size_cap_never_drops_an_action_still_running(tmp_path):
    clock = Clock()
    path = tmp_path / "a.jsonl"
    log = ActionLog(path, clock=clock)
    running = log.begin("Sam", "VM 1 on pve", "stop")  # no finish yet
    clock.now += 1
    for i in range(10):
        log.finish(log.begin("Sam", f"VM {i + 2} on pve", "stop"), True, "Done")
        clock.now += 1
    capped = ActionLog(path, clock=clock, max_bytes=1)
    capped.prune()
    rows = capped.entries(limit=100)
    assert [r["id"] for r in rows] == [running]
    assert rows[0]["result"] == UNKNOWN


def test_the_activity_cap_setting_accepts_zero_for_off_and_refuses_out_of_range():
    from config_fields import activity_cap_bytes, check_activity_cap
    assert check_activity_cap("0") == "0"
    assert check_activity_cap("200") == "200"
    for bad in ("-1", "10241", "many", ""):
        with pytest.raises(ValueError):
            check_activity_cap(bad)
    assert activity_cap_bytes(None) == 0
    assert activity_cap_bytes("0") == 0
    assert activity_cap_bytes("junk") == 0
    assert activity_cap_bytes("2") == 2 * 1024 * 1024


def test_changing_the_cap_applies_at_the_next_prune(tmp_path):
    clock = Clock()
    path = tmp_path / "a.jsonl"
    log = ActionLog(path, clock=clock)
    for i in range(30):
        log.finish(log.begin("Sam", f"VM {i} on pve", "stop"), True, "Done")
        clock.now += 1
    size = path.stat().st_size
    assert log.prune() == 0  # off by default
    log.set_max_bytes(size // 2)
    assert log.prune() > 0
    assert path.stat().st_size <= size // 2


def test_the_admin_view_keeps_more_than_200_entries_and_says_when_it_is_cut(tmp_path, monkeypatch):
    import app as app_module
    path = tmp_path / "activity.jsonl"
    log = ActionLog(path, clock=Clock())
    for i in range(250):
        log.finish(log.begin("Owner", f"VM {i} on default", "start"), True, "Done")
    app = make_app(tmp_path, activity_file=path)
    admin = admin_client(tmp_path / "people.json", app)
    body = admin.get("/api/activity").json()
    assert len(body["items"]) == 250 and body["truncated"] is False and body["limit"] == app_module.ACTIVITY_VIEW_LIMIT
    monkeypatch.setattr(app_module, "ACTIVITY_VIEW_LIMIT", 5)
    cut = admin.get("/api/activity").json()
    assert len(cut["items"]) == 5 and cut["truncated"] is True
