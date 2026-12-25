"""Stopped-by line (#22, #277): a stopped VM or container shows who stopped it and when, and admins only get it.
The real stop time comes from Proxmox task history (VMs) or podman's exit time (containers), read only.
The logged person is named only when a dashboard stop matches that time. A different time shows the time alone,
as stopped outside this dashboard. No readable time means no line."""
import json
import time

from fastapi.testclient import TestClient

from activity_log import ActionLog
from app import create_app, podman_epoch
from conftest import NODE, PODMAN_OK, SITE, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings
from people import PeopleStore


def make_app(tmp_path, transport=None, ssh=None, settings=None):
    return create_app(
        settings or pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json",
        chores_file=tmp_path / "chores.json", events_file=tmp_path / "events.json",
        activity_file=tmp_path / "activity.jsonl",
        pve_transport=transport or make_pve_transport(healthy_routes()),
        ssh_runner=ssh,
    )


def task_routes(*tasks, extra=None):
    routes = healthy_routes()
    routes[f"/api2/json/nodes/{NODE}/tasks"] = list(tasks)
    routes.setdefault("/api2/json/access/permissions", {f"/nodes/{NODE}": {"Sys.Audit": 1}})
    routes.update(extra or {})
    return routes


def stop_task(vmid, endtime, kind="qmstop", status="OK", starttime=None):
    return {"id": str(vmid), "type": kind, "status": status, "endtime": endtime,
            "starttime": starttime if starttime is not None else endtime - 20}


def vm_rows(client):
    return {row["vmid"]: row for row in client.get("/api/vms").json()}


# ---------- the pure rule ----------

def test_podman_exit_time_reads_epoch_iso_and_placeholders():
    assert podman_epoch(1_800_000_000) == 1_800_000_000.0
    assert podman_epoch("2026-12-01T10:00:00Z") is not None
    assert podman_epoch("0001-01-01T00:00:00Z") is None
    assert podman_epoch(0) is None and podman_epoch("") is None and podman_epoch(None) is None


# ---------- VMs ----------

def test_a_stop_that_matches_the_dashboard_names_the_person_at_the_real_time(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now + 30))))
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/vms/101/stop").status_code == 200
    info = vm_rows(admin)[101]["stopped_by"]
    assert info["who"] == "Owner" and info["time"] == now + 30


def test_a_shutdown_that_finishes_minutes_later_still_matches(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now + 300, kind="qmshutdown"))))
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/101/shutdown")
    assert vm_rows(admin)[101]["stopped_by"]["who"] == "Owner"


def test_a_stop_at_a_different_time_does_not_name_the_logged_person(tmp_path):
    now = time.time()
    # Stopped again elsewhere, hours after the dashboard stop: the time is shown, the name is not.
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now + 3 * 3600))))
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/101/stop")
    info = vm_rows(admin)[101]["stopped_by"]
    assert info == {"outside": True, "time": now + 3 * 3600}


def test_a_stop_with_no_dashboard_entry_shows_the_time_outside_the_dashboard(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now - 7200))))
    admin = admin_client(tmp_path / "people.json", app)
    assert vm_rows(admin)[101]["stopped_by"] == {"outside": True, "time": now - 7200}


def test_no_readable_time_means_no_line_even_with_a_dashboard_stop(tmp_path):
    transport = make_pve_transport(task_routes(), status_overrides={"/tasks": 403})
    app = make_app(tmp_path, transport=transport)
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/101/stop")
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_last_task_that_was_a_start_means_no_line(tmp_path):
    now = time.time()
    tasks = task_routes(stop_task(101, now - 600), {"id": "101", "type": "qmstart", "status": "OK",
                                                   "endtime": now - 60, "starttime": now - 80})
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, transport=make_pve_transport(tasks)))
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_stop_task_that_failed_means_no_line(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now, status="command failed"))))
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/101/stop")
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_running_vm_has_no_line_even_after_a_stop(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(111, now))))
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/111/stop")
    assert "stopped_by" not in vm_rows(admin)[111]  # VM 111 is running in the test data


def test_a_dashboard_stop_with_no_result_is_not_named(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now))))
    admin = admin_client(tmp_path / "people.json", app)
    ActionLog(tmp_path / "activity.jsonl").begin("Sam", "VM 101 on default", "stop")  # the dashboard stopped mid-action
    info = vm_rows(admin)[101]["stopped_by"]
    assert "who" not in info and info["outside"] is True  # the unknown result never names anyone


def test_task_history_is_read_once_per_five_minutes_not_on_every_refresh(tmp_path):
    now = time.time()
    record = []
    transport = make_pve_transport(task_routes(stop_task(101, now)), record=record)
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, transport=transport))
    for _ in range(4):
        admin.get("/api/vms")
    reads = [path for _, path, _ in record if path.endswith(f"/nodes/{NODE}/tasks")]
    assert len(reads) == 1


def test_a_member_is_never_sent_the_line_the_time_or_the_name(tmp_path):
    now = time.time()
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now - 7200))))
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    admin.post("/api/vms/101/stop")
    sam = PeopleStore(people_path).add("Sam", "#cc6633", "2222", False)
    member = TestClient(app, base_url=SITE)
    assert member.post("/api/session", json={"id": sam["id"], "pin": "2222"}).status_code == 200
    body = member.get("/api/vms").text
    assert "stopped_by" not in body and "Owner" not in body and "outside" not in body
    assert "stopped_by" not in TestClient(app, base_url=SITE).get("/api/vms").text


def test_without_sys_audit_on_the_node_there_is_no_vm_line_even_with_task_history(tmp_path):
    now = time.time()
    no_audit = {"/api2/json/access/permissions": {f"/nodes/{NODE}": {"VM.Audit": 1}}}
    app = make_app(tmp_path, transport=make_pve_transport(task_routes(stop_task(101, now - 7200), extra=no_audit)))
    admin = admin_client(tmp_path / "people.json", app)
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_failed_sys_audit_check_means_no_vm_line(tmp_path):
    now = time.time()
    transport = make_pve_transport(task_routes(stop_task(101, now - 7200)), status_overrides={"/permissions": 403})
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, transport=transport))
    assert "stopped_by" not in vm_rows(admin)[101]


def test_the_sys_audit_check_is_read_once_per_five_minutes(tmp_path):
    record = []
    transport = make_pve_transport(task_routes(), record=record)
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, transport=transport))
    for _ in range(4):
        admin.get("/api/vms")
    checks = [path for _, path, _ in record if path.endswith("/access/permissions")]
    assert len(checks) == 1


def test_a_start_between_the_logged_stop_and_the_real_stop_is_not_the_same_stop(tmp_path):
    now = time.time()
    tasks = task_routes(stop_task(101, now + 120), stop_task(101, now + 30, kind="qmstart"))
    app = make_app(tmp_path, transport=make_pve_transport(tasks))
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/vms/101/stop").status_code == 200
    info = vm_rows(admin)[101]["stopped_by"]
    assert info.get("outside") is True and "who" not in info
    assert info["time"] == now + 120


# ---------- containers ----------

def podman_output(exited_at):
    boxes = json.loads(PODMAN_OK.split("---STATS---")[0])
    for box in boxes:
        if box["Names"] == ["app_example_c"]:
            box["ExitedAt"] = exited_at
    return json.dumps(boxes) + "\n---STATS---" + PODMAN_OK.split("---STATS---")[1]


def container_rows(client):
    return {c["name"]: c for h in client.get("/api/containers?fresh=1").json()["hosts"] for c in h["containers"]}


def test_a_stopped_container_shows_the_real_exit_time_and_the_person_when_it_matches(tmp_path):
    settings = pve_settings()
    host = next(iter(settings.podman_hosts))
    target = settings.podman_hosts[host]
    now = int(time.time())
    ssh = fake_ssh({target: podman_output(now + 20)})
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, ssh=ssh, settings=settings))
    assert admin.post(f"/api/containers/{host}/app_example_c/stop").status_code == 200
    rows = container_rows(admin)
    assert rows["app_example_c"]["stopped_by"]["who"] == "Owner"
    assert rows["app_example_c"]["stopped_by"]["time"] == now + 20
    assert "stopped_by" not in rows["app_example_d"]  # running
    assert "exited_at" not in rows["app_example_c"]  # the raw time is never sent


def test_a_container_exit_at_another_time_shows_the_time_outside_the_dashboard(tmp_path):
    settings = pve_settings()
    host = next(iter(settings.podman_hosts))
    target = settings.podman_hosts[host]
    now = int(time.time())
    ssh = fake_ssh({target: podman_output(now - 9000)})
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, ssh=ssh, settings=settings))
    assert admin.post(f"/api/containers/{host}/app_example_c/stop").status_code == 200
    assert container_rows(admin)["app_example_c"]["stopped_by"] == {"outside": True, "time": now - 9000}


def test_a_container_with_no_exit_time_has_no_line(tmp_path):
    settings = pve_settings()
    host = next(iter(settings.podman_hosts))
    target = settings.podman_hosts[host]
    ssh = fake_ssh({target: podman_output("0001-01-01T00:00:00Z")})
    admin = admin_client(tmp_path / "people.json", make_app(tmp_path, ssh=ssh, settings=settings))
    assert admin.post(f"/api/containers/{host}/app_example_c/stop").status_code == 200
    assert "stopped_by" not in container_rows(admin)["app_example_c"]


def test_a_member_gets_the_container_list_without_any_stop_time(tmp_path):
    settings = pve_settings()
    host = next(iter(settings.podman_hosts))
    target = settings.podman_hosts[host]
    ssh = fake_ssh({target: podman_output(int(time.time()) - 9000)})
    app = make_app(tmp_path, ssh=ssh, settings=settings)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    admin.post(f"/api/containers/{host}/app_example_c/stop")
    sam = PeopleStore(people_path).add("Sam", "#cc6633", "2222", False)
    member = TestClient(app, base_url=SITE)
    assert member.post("/api/session", json={"id": sam["id"], "pin": "2222"}).status_code == 200
    body = member.get("/api/containers?fresh=1")
    assert body.status_code == 200 and "app_example_c" in body.text
    assert "stopped_by" not in body.text and "exited_at" not in body.text and "Owner" not in body.text
