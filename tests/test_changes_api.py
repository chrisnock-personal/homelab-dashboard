"""/api/changes (#21): signed in only, newest first, only what came after the last visit. Sample names only."""
import asyncio
import time

import httpx
from fastapi.testclient import TestClient

from alert_history import AlertHistory
from app import create_app
from changes import ChangeStore
from conftest import SITE, pve_settings, sign_in_admin


def make(tmp_path, people_file):
    app = create_app(pve_settings(), people_file=people_file, bookmarks_file=tmp_path / "bookmarks.json",
                     alert_history_file=tmp_path / "alert_history.jsonl", changes_file=tmp_path / "changes.json",
                     ntfy_transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    return app, TestClient(app, base_url=SITE)


def test_changes_need_sign_in_once_an_admin_exists(tmp_path, people_file):
    app, client = make(tmp_path, people_file)
    app.state.people.add("Owner", "#336699", "1234", True)
    assert client.get("/api/changes").status_code == 401


def test_signed_in_list_is_newest_first_and_only_after_the_visit(tmp_path, people_file):
    app, client = make(tmp_path, people_file)
    now = time.time()
    store = ChangeStore(tmp_path / "changes.json")
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, now - 7200, [
        {"time": now - 7200, "kind": "stopped", "target": "#vms", "subject": "old-vm", "detail": ""}])
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, now - 600, [
        {"time": now - 600, "kind": "stopped", "target": "#vms", "subject": "web", "detail": ""},
        {"time": now - 300, "kind": "source_down", "target": "#containers", "subject": "pod-a", "detail": ""}])
    AlertHistory(tmp_path / "alert_history.jsonl").record("Plex", "down", True)
    app.state.people.add("Owner", "#336699", "1234", True)
    sign_in_admin(client)
    visit_ms = int((now - 3600) * 1000)
    body = client.get("/api/changes", params={"since": visit_ms}).json()
    subjects = [line["subject"] for line in body["items"]]
    assert "old-vm" not in subjects
    assert subjects[0] == "Plex"  # the service alert is the newest
    assert set(subjects) == {"Plex", "pod-a", "web"}
    assert body["total"] == 3
    assert body["lines"][1]["word"] == "Could not be read"
    assert body["lines"][2]["target"] == "#vms"


def test_no_visit_time_means_the_last_day(tmp_path, people_file):
    app, client = make(tmp_path, people_file)
    app.state.people.add("Owner", "#336699", "1234", True)
    sign_in_admin(client)
    body = client.get("/api/changes").json()
    assert body["total"] == 0
    assert body["lines"] == []


def test_one_real_check_reads_vms_containers_and_sources(tmp_path, people_file):
    import json

    from conftest import NODE, PODMAN_OK, fake_ssh, healthy_routes, make_pve_transport

    routes = {**healthy_routes(), f"/api2/json/nodes/{NODE}/lxc": [],  # no containers on the Proxmox host
              "/api2/json/access/permissions": {"/vms": {"VM.Audit": 1}}}

    changes = tmp_path / "changes.json"
    app = create_app(pve_settings(), people_file=people_file, bookmarks_file=tmp_path / "bookmarks.json",
                     alert_history_file=tmp_path / "alert_history.jsonl", changes_file=changes,
                     ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
                     pve_transport=make_pve_transport(routes))
    asyncio.run(asyncio.to_thread(app.state.change_watcher.poll_once))
    saved = json.loads(changes.read_text(encoding="utf-8"))
    snapshot = saved["snapshot"]
    assert snapshot["vms"], "the VM list should be recorded"
    assert all(src is True for src in snapshot["sources"].values()) and snapshot["sources"]
    assert saved["events"] == []  # the first check only records the starting state


def test_a_stop_task_between_two_real_checks_is_listed_with_its_own_time(tmp_path, people_file):
    import json

    from conftest import NODE, PODMAN_OK, fake_ssh, healthy_routes, make_pve_transport

    routes = {**healthy_routes(), f"/api2/json/nodes/{NODE}/lxc": [], "/api2/json/access/permissions": {"/vms": {"VM.Audit": 1}}}
    changes = tmp_path / "changes.json"
    app = create_app(pve_settings(), people_file=people_file, bookmarks_file=tmp_path / "bookmarks.json",
                     alert_history_file=tmp_path / "alert_history.jsonl", changes_file=changes,
                     ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
                     pve_transport=make_pve_transport(routes))
    routes[f"/api2/json/nodes/{NODE}/tasks"] = []  # the task list is readable from the first check
    asyncio.run(asyncio.to_thread(app.state.change_watcher.poll_once))  # first check: records the starting state
    stopped_at = int(time.time()) - 30
    routes[f"/api2/json/nodes/{NODE}/tasks"] = [
        {"upid": "UPID:pve-node:0001", "type": "qmstop", "id": "111", "starttime": stopped_at - 5, "endtime": stopped_at, "status": "OK"},
        {"upid": "UPID:pve-node:0002", "type": "vzdump", "id": "111", "starttime": stopped_at - 90, "endtime": stopped_at - 80, "status": "OK"},
    ]
    asyncio.run(asyncio.to_thread(app.state.change_watcher.poll_once))
    saved = json.loads(changes.read_text(encoding="utf-8"))
    lines = [(e["kind"], e["subject"], e["time"]) for e in saved["events"]]
    assert lines == [("stopped", "vm_example_c", float(stopped_at))]
    assert saved["snapshot"]["tasks_seen"] == ["UPID:pve-node:0001", "UPID:pve-node:0002"]
