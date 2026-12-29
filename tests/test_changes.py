"""What changed since your last visit (#21): snapshots, changes, gaps and the top of the list. Sample names and 192.0.2.x only."""
import json

import pytest

from changes import ChangeStore, ChangeWatcher, build_snapshot, diff, from_alerts, summary, task_events, timeline


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def vm(vmid, name, status="running", uptime=3600, host="pve-a"):
    return {"host": host, "vmid": vmid, "name": name, "status": status, "uptime": uptime}


def ct(name, status="running", host="pod-a"):
    return {"host": host, "name": name, "status": status}


def bk(vmid, state="ok", failed=False):
    return {"vmid": vmid, "state": state, "failed": failed}


OK = {"pve:pve-a": True, "podman:pod-a": True}


def snap(prev=None, vms=(), cts=(), backups=(), sources=OK):
    return build_snapshot(prev, list(vms), list(cts), None if backups is None else list(backups), dict(sources))


def kinds(events):
    return [(e["kind"], e["subject"]) for e in events]


# ---- first visit and first snapshot ---------------------------------------------------------

def test_first_snapshot_writes_no_changes(tmp_path):
    clock = Clock()
    rows = {"vms": [vm(101, "web")], "containers": [ct("dns")], "backups": [bk(101)], "sources": OK}
    watcher = ChangeWatcher(ChangeStore(tmp_path / "changes.json", clock), lambda: rows, clock)
    assert watcher.poll_once() == []
    state = watcher.store.state()
    assert state["last_poll"] == clock.t
    assert "web" not in json.dumps(state["events"])


def test_quiet_list_is_empty(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK}
    watcher = ChangeWatcher(store, lambda: rows, clock)
    watcher.poll_once()
    clock.t += 60
    watcher.poll_once()
    out = summary(store.events(since=0, now=clock.t), since=0, now=clock.t)
    assert out == {"since": 0, "now": clock.t, "total": 0, "lines": [], "items": []}


# ---- VMs and containers --------------------------------------------------------------------

def test_vm_stop_then_start_are_written():
    prev = snap(vms=[vm(101, "web")])
    stopped = snap(prev, vms=[vm(101, "web", status="stopped", uptime=0)])
    assert kinds(diff(prev, stopped, 1)) == [("stopped", "web")]
    started = snap(stopped, vms=[vm(101, "web", uptime=5)])
    assert kinds(diff(stopped, started, 2)) == [("started", "web")]


def test_vm_restart_is_seen_from_a_lower_uptime():
    prev = snap(vms=[vm(101, "web", uptime=9000)])
    now = snap(prev, vms=[vm(101, "web", uptime=40)])
    assert kinds(diff(prev, now, 1)) == [("restarted", "web")]


def test_new_and_removed_containers():
    prev = snap(cts=[ct("dns")], vms=[vm(101, "web")])
    now = snap(prev, cts=[ct("dns"), ct("ntp")], vms=[vm(101, "web")])
    assert kinds(diff(prev, now, 1)) == [("new", "ntp")]
    gone = snap(now, cts=[ct("dns")], vms=[vm(101, "web")])
    assert kinds(diff(now, gone, 2)) == [("removed", "ntp")]


def test_container_stop_is_written():
    prev = snap(cts=[ct("dns")])
    now = snap(prev, cts=[ct("dns", status="exited")])
    assert kinds(diff(prev, now, 1)) == [("stopped", "dns")]


# ---- sources that cannot be read -----------------------------------------------------------

def test_unreadable_host_is_not_all_vms_stopped():
    prev = snap(vms=[vm(101, "web"), vm(102, "mail")])
    # pve-a could not be read this time: the VM list is empty for it.
    now = snap(prev, vms=[], sources={"pve:pve-a": False, "podman:pod-a": True})
    events = diff(prev, now, 1)
    assert ("source_down", "pve-a") in kinds(events)
    assert not any(e["kind"] in ("stopped", "removed") for e in events)


def test_items_of_an_unreadable_host_keep_their_state():
    prev = snap(vms=[vm(101, "web")])
    down = snap(prev, vms=[], sources={"pve:pve-a": False, "podman:pod-a": True})
    assert down["vms"]["pve-a/101"]["running"] is True
    back = snap(down, vms=[vm(101, "web")])
    assert kinds(diff(down, back, 2)) == [("source_up", "pve-a")]


def test_a_host_that_comes_back_running_again_is_not_a_start():
    prev = snap(vms=[vm(101, "web")])
    down = snap(prev, vms=[], sources={"pve:pve-a": False, "podman:pod-a": True})
    back = snap(down, vms=[vm(101, "web")])
    assert "started" not in [e["kind"] for e in diff(down, back, 2)]


def test_unreadable_backup_list_keeps_last_backups():
    prev = snap(backups=[bk(101, "ok")])
    now = snap(prev, backups=None)
    assert now["backups"] == prev["backups"]
    assert diff(prev, now, 1) == []


# ---- gaps ----------------------------------------------------------------------------------

def test_restart_after_a_gap_shows_a_gap_not_guessed_changes(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    first = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK}
    ChangeWatcher(store, lambda: first, clock).poll_once()
    # The dashboard was stopped for an hour; the VM was stopped meanwhile.
    clock.t += 3600
    later = {"vms": [vm(101, "web", status="stopped", uptime=0)], "containers": [], "backups": [], "sources": OK}
    events = ChangeWatcher(store, lambda: later, clock).poll_once()
    assert [e["kind"] for e in events] == ["gap"]
    assert "not checking" in events[0]["detail"]
    # After the gap the next poll compares with the gap's snapshot and reports real changes only.
    clock.t += 60
    after = {"vms": [vm(101, "web", status="stopped", uptime=0)], "containers": [], "backups": [], "sources": OK}
    assert ChangeWatcher(store, lambda: after, clock).poll_once() == []


def test_a_gap_line_shows_in_the_list(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    rows = {"vms": [], "containers": [], "backups": [], "sources": OK}
    watcher = ChangeWatcher(store, lambda: rows, clock)
    watcher.poll_once()
    clock.t += 1200
    watcher.poll_once()
    out = summary(store.events(since=0, now=clock.t), since=0, now=clock.t)
    assert out["lines"][0]["kind"] == "gap"
    assert out["lines"][0]["word"] == "Not checked"


# ---- backups -------------------------------------------------------------------------------

def test_backup_going_out_of_date_and_failing():
    prev = snap(backups=[bk(101, "ok", failed=False)])
    now = snap(prev, backups=[bk(101, "bad", failed=True)])
    assert sorted(kinds(diff(prev, now, 1))) == [("backup_failed", "VM 101"), ("backup_old", "VM 101")]


def bk_on(host, vmid, state="ok", failed=False):
    return {"host": host, "vmid": vmid, "state": state, "failed": failed}


def test_same_vm_id_on_two_hosts_is_tracked_apart():
    # Two hosts can both have a VM 101. Only the one on pve2 goes bad.
    prev = snap(backups=[bk(101, "ok"), bk_on("pve2", 101, "ok")])
    now = snap(prev, backups=[bk(101, "ok"), bk_on("pve2", 101, "bad", failed=True)])
    assert sorted(kinds(diff(prev, now, 1))) == [("backup_failed", "VM 101 on pve2"), ("backup_old", "VM 101 on pve2")]
    assert set(now["backups"]) == {"101", "pve2/101"}


def test_unreadable_extra_host_keeps_its_last_backups_and_writes_nothing():
    prev = snap(backups=[bk(101, "ok"), bk_on("pve2", 101, "ok")])
    unknown = {"host": "pve2", "vmid": None, "state": "unknown", "failed": False}
    now = snap(prev, backups=[bk(101, "ok"), unknown])
    assert diff(prev, now, 1) == []
    assert now["backups"]["pve2/101"]["state"] == "ok"


def test_main_host_keys_and_labels_are_unchanged():
    prev = snap(backups=[bk(101, "ok")])
    now = snap(prev, backups=[bk(101, "bad", failed=True)])
    assert "101" in now["backups"]
    assert sorted(kinds(diff(prev, now, 1))) == [("backup_failed", "VM 101"), ("backup_old", "VM 101")]


def test_an_unknown_backup_state_writes_nothing():
    prev = snap(backups=[bk(101, "ok")])
    now = snap(prev, backups=[bk(101, "unknown")])
    assert diff(prev, now, 1) == []


# ---- service lines and grouping ------------------------------------------------------------

def test_service_alerts_become_lines_and_group_within_ten_minutes():
    entries = [
        {"time": 1000, "event": "down", "service": "Pi-hole"},
        {"time": 1060, "event": "down", "service": "Plex"},
        {"time": 1120, "event": "down", "service": "Books"},
        {"time": 5000, "event": "recovered", "service": "Pi-hole"},
    ]
    lines = timeline(from_alerts(entries))
    assert [line["kind"] for line in lines] == ["service_up", "service_down"]
    assert lines[1]["text"] == "3 services: offline"
    assert lines[1]["detail"] == "Books, Plex, Pi-hole"


def test_one_service_line_names_it():
    lines = timeline(from_alerts([{"time": 1000, "event": "down", "service": "Pi-hole"}]))
    assert lines[0]["text"] == "Pi-hole: offline"


def test_summary_keeps_newest_five_and_the_total():
    events = [{"time": 100 + i, "kind": "stopped", "target": "#vms", "subject": f"vm{i}", "detail": ""} for i in range(7)]
    out = summary(events, since=0, now=200)
    assert out["total"] == 7
    assert [line["subject"] for line in out["lines"]] == ["vm6", "vm5", "vm4", "vm3", "vm2"]


def test_only_changes_after_the_last_visit_are_listed(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, 100, [
        {"time": 100, "kind": "stopped", "target": "#vms", "subject": "old", "detail": ""},
        {"time": 300, "kind": "started", "target": "#vms", "subject": "new", "detail": ""},
    ])
    out = summary(store.events(since=200, now=400), since=200, now=400)
    assert [line["subject"] for line in out["lines"]] == ["new"]


# ---- store ---------------------------------------------------------------------------------

def test_store_drops_old_and_caps_the_count(tmp_path):
    clock = Clock(10 * 86400.0)
    store = ChangeStore(tmp_path / "changes.json", clock, keep_days=14, max_events=3)
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, 0, [
        {"time": 0, "kind": "stopped", "target": None, "subject": "ancient", "detail": ""}])
    events = [{"time": 9 * 86400.0 + i, "kind": "stopped", "target": None, "subject": f"n{i}", "detail": ""} for i in range(5)]
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, 10 * 86400.0, events)
    kept = [e["subject"] for e in store.state()["events"]]
    assert kept == ["n2", "n3", "n4"]


def test_a_damaged_file_starts_again_without_crashing(tmp_path):
    path = tmp_path / "changes.json"
    path.write_text("{not json", encoding="utf-8")
    store = ChangeStore(path, Clock())
    assert store.state() == {"last_poll": None, "snapshot": None, "events": []}


def test_a_failed_poll_writes_nothing(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)

    def broken():
        raise RuntimeError("boom")

    watcher = ChangeWatcher(store, broken, clock)
    with pytest.raises(RuntimeError):
        watcher.poll_once()
    assert store.state()["last_poll"] is None


# ---- review of #131: LXC and QEMU readable separately, gaps, sources never read ---------------

def lxc(vmid, name, status="running", uptime=3600, host="pve-a"):
    return {**vm(vmid, name, status=status, uptime=uptime, host=host), "type": "lxc"}


LXC_DOWN = {"pve:pve-a": True, "lxc:pve-a": False, "podman:pod-a": True}
ALL_UP = {"pve:pve-a": True, "lxc:pve-a": True, "podman:pod-a": True}


def test_an_lxc_only_error_does_not_hide_a_qemu_stop():
    prev = snap(vms=[vm(101, "web"), lxc(201, "box")], sources=ALL_UP)
    # The token can list QEMU VMs but not LXC containers on pve-a.
    now = snap(prev, vms=[vm(101, "web", status="stopped", uptime=0)], sources=LXC_DOWN)
    events = kinds(diff(prev, now, 1))
    assert ("stopped", "web") in events
    assert ("source_down", "pve-a LXC containers") in events
    assert not any(kind in ("stopped", "removed") and subject == "box" for kind, subject in events)


def test_an_lxc_source_is_recorded_separately_from_qemu():
    rows = snap(vms=[{**lxc(201, "box"), "host": "pve-a"}], sources=LXC_DOWN)
    assert rows["vms"]["pve-a/201"]["src"] == "lxc:pve-a"
    assert snap(vms=[vm(101, "web")], sources=ALL_UP)["vms"]["pve-a/101"]["src"] == "pve:pve-a"


def test_gap_keeps_items_of_an_unreadable_source_so_they_are_not_new_later(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    ChangeWatcher(store, lambda: {"vms": [lxc(201, "box")], "containers": [], "backups": [], "sources": ALL_UP}, clock).poll_once()
    clock.t += 3600  # a gap, and the LXC list cannot be read at the first poll after it
    gap = ChangeWatcher(store, lambda: {"vms": [], "containers": [], "backups": [], "sources": LXC_DOWN}, clock).poll_once()
    assert [e["kind"] for e in gap] == ["gap"]
    assert "pve-a/201" in store.state()["snapshot"]["vms"]
    clock.t += 120  # the LXC list answers again: the container is not "new", only the source is back
    again = ChangeWatcher(store, lambda: {"vms": [lxc(201, "box")], "containers": [], "backups": [], "sources": ALL_UP}, clock).poll_once()
    assert kinds(again) == [("source_up", "pve-a LXC containers")]


def test_a_source_never_read_gives_no_new_items_and_no_answers_again():
    prev = snap(vms=[vm(101, "web")], sources=LXC_DOWN)
    now = snap(prev, vms=[vm(101, "web"), lxc(201, "box")], sources=ALL_UP)
    assert diff(prev, now, 1) == []
    assert "lxc:pve-a" in now["read"]


def test_a_readable_lxc_source_still_reports_new_containers():
    prev = snap(vms=[lxc(201, "box")], sources=ALL_UP)
    now = snap(prev, vms=[lxc(201, "box"), lxc(202, "shed")], sources=ALL_UP)
    assert kinds(diff(prev, now, 1)) == [("new", "shed")]


def test_service_lines_point_at_the_services_tab():
    lines = from_alerts([{"time": 100, "event": "down", "service": "nas"}])
    assert lines[0]["target"] == "#services"


# ---- Proxmox task history (#21) --------------------------------------------------------------

def task(upid, kind, vmid, end, status="OK"):
    return {"upid": upid, "type": kind, "id": str(vmid), "endtime": end, "starttime": end - 5, "status": status}


def test_a_start_and_stop_between_two_checks_are_both_written(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": []}
    watcher = ChangeWatcher(store, lambda: rows, clock)
    watcher.poll_once()  # first snapshot records which tasks exist
    clock.t += 120
    rows["tasks"] = [task("upid-2", "qmstart", 101, clock.t - 30), task("upid-1", "qmstop", 101, clock.t - 60)]
    events = watcher.poll_once()
    assert sorted(kinds(events)) == [("started", "web"), ("stopped", "web")]
    assert all(e["target"] == "#vms" for e in events)


def test_a_task_is_written_once(tmp_path):
    clock = Clock()
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": []}
    watcher = ChangeWatcher(ChangeStore(tmp_path / "changes.json", clock), lambda: rows, clock)
    watcher.poll_once()
    clock.t += 120
    rows["tasks"] = [task("upid-1", "qmreboot", 101, clock.t - 60)]
    assert kinds(watcher.poll_once()) == [("restarted", "web")]
    clock.t += 120
    assert watcher.poll_once() == []  # the same task is still in the list, but it is not written again


def test_a_task_the_state_diff_already_reported_is_not_repeated(tmp_path):
    clock = Clock()
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": []}
    watcher = ChangeWatcher(ChangeStore(tmp_path / "changes.json", clock), lambda: rows, clock)
    watcher.poll_once()
    clock.t += 120
    rows["vms"] = [vm(101, "web", status="stopped", uptime=0)]
    rows["tasks"] = [task("upid-9", "qmstop", 101, clock.t - 20)]
    assert kinds(watcher.poll_once()) == [("stopped", "web")]


def test_an_unread_task_list_writes_nothing_and_keeps_what_was_seen(tmp_path):
    clock = Clock()
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": None}
    watcher = ChangeWatcher(ChangeStore(tmp_path / "changes.json", clock), lambda: rows, clock)
    watcher.poll_once()
    clock.t += 120
    rows["tasks"] = [task("upid-1", "qmstart", 101, clock.t - 10)]
    assert kinds(watcher.poll_once()) == [("started", "web")]
    clock.t += 120
    rows["tasks"] = None
    assert watcher.poll_once() == []
    assert "upid-1" in watcher.store.state()["snapshot"]["tasks_seen"]


def test_failed_and_unrelated_tasks_are_not_changes_and_unknown_ids_show_the_id():
    names = {"101": "web"}
    rows = [task("a", "qmstart", 101, 100, status="start failed: lock"), task("b", "vzdump", 101, 100),
            task("c", "qmreboot", 999, 100), task("d", "qmstop", 101, 90)]
    out, seen = task_events(rows, names, 200.0, [])
    assert [(e["kind"], e["subject"]) for e in out] == [("restarted", "VM 999"), ("stopped", "web")]
    assert set(seen) == {"a", "b", "c", "d"}
    assert out[0]["time"] == 100.0  # the task's own time, not the check's


def test_the_first_snapshot_writes_no_task_lines(tmp_path):
    clock = Clock()
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": [task("old", "qmstop", 101, clock.t - 900)]}
    watcher = ChangeWatcher(ChangeStore(tmp_path / "changes.json", clock), lambda: rows, clock)
    assert watcher.poll_once() == []
    assert watcher.store.state()["snapshot"]["tasks_seen"] == ["old"]


def test_a_task_still_running_is_written_when_it_finishes(tmp_path):
    clock = Clock()
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": []}
    watcher = ChangeWatcher(ChangeStore(tmp_path / "changes.json", clock), lambda: rows, clock)
    watcher.poll_once()
    clock.t += 120
    running = {"upid": "upid-run", "type": "qmstop", "id": "101", "starttime": clock.t - 3, "status": "running"}
    rows["tasks"] = [running]  # no end time yet
    assert watcher.poll_once() == []
    assert "upid-run" not in watcher.store.state()["snapshot"]["tasks_seen"]
    clock.t += 120
    rows["tasks"] = [task("upid-run", "qmstop", 101, clock.t - 5)]
    assert kinds(watcher.poll_once()) == [("stopped", "web")]


def test_after_an_upgrade_old_finished_tasks_are_not_listed_but_new_ones_are(tmp_path):
    clock = Clock()
    store = ChangeStore(tmp_path / "changes.json", clock)
    rows = {"vms": [vm(101, "web")], "containers": [], "backups": [], "sources": OK, "tasks": None}
    watcher = ChangeWatcher(store, lambda: rows, clock)
    watcher.poll_once()  # the snapshot as an older version wrote it: no seen list
    snap = store.state()["snapshot"]
    snap.pop("tasks_seen", None)
    store.save(snap, clock.t, [])
    clock.t += 120
    rows["tasks"] = [task("old", "qmstart", 101, clock.t - 200), task("new", "qmstop", 101, clock.t - 10)]
    assert kinds(watcher.poll_once()) == [("stopped", "web")]
    assert set(store.state()["snapshot"]["tasks_seen"]) == {"old", "new"}


def test_a_busy_feed_from_several_hosts_is_not_listed_again_after_the_list_is_trimmed():
    feed = [task(f"u{i}", "qmstart", 101, 1000 + i) for i in range(600)]
    out, seen = task_events(feed, {"101": "web"}, 2000.0, [])
    assert len(out) == 600 and len(seen) == 600  # nothing dropped from the remembered list
    again, _ = task_events(feed, {"101": "web"}, 2100.0, seen)
    assert again == []
