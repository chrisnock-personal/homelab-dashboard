"""Stopped-by line (#22): a stopped VM or container shows who stopped it, from the action log.
Only admins are sent this. A running item, a start after a stop, a failed or unknown stop, or no entry gives no line."""
from fastapi.testclient import TestClient

from activity_log import ActionLog
from app import create_app
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, make_pve_transport, healthy_routes, pve_settings
from people import PeopleStore


def make_app(tmp_path, transport=None, ssh=None, settings=None):
    return create_app(
        settings or pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json",
        chores_file=tmp_path / "chores.json", events_file=tmp_path / "events.json",
        activity_file=tmp_path / "activity.jsonl",
        pve_transport=transport or make_pve_transport(healthy_routes()),
        ssh_runner=ssh,
    )


def vm_rows(client):
    return {row["vmid"]: row for row in client.get("/api/vms").json()}


def test_an_admin_sees_who_stopped_a_stopped_vm(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/vms/101/stop").status_code == 200
    row = vm_rows(admin)[101]
    assert row["status"] == "stopped"
    assert row["stopped_by"]["who"] == "Owner" and isinstance(row["stopped_by"]["time"], float)


def test_a_running_vm_has_no_line_even_after_a_stop(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/111/stop")
    assert "stopped_by" not in vm_rows(admin)[111]  # VM 111 is running in the test data


def test_a_start_after_a_stop_removes_the_line(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    admin.post("/api/vms/101/stop")
    admin.post("/api/vms/101/start")
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_failed_stop_gives_no_line(tmp_path):
    app = make_app(tmp_path, transport=make_pve_transport(healthy_routes(), status_overrides={"/status/stop": 403}))
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/vms/101/stop").status_code == 403
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_stop_with_no_result_after_a_restart_gives_no_line(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    ActionLog(tmp_path / "activity.jsonl").begin("Sam", "VM 101 on default", "stop")  # the dashboard stopped mid-action
    assert "stopped_by" not in vm_rows(admin)[101]


def test_a_member_is_never_sent_the_line_or_the_name(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    admin.post("/api/vms/101/stop")
    sam = PeopleStore(people_path).add("Sam", "#cc6633", "2222", False)
    member = TestClient(app, base_url=SITE)
    assert member.post("/api/session", json={"id": sam["id"], "pin": "2222"}).status_code == 200
    body = member.get("/api/vms").text
    assert "stopped_by" not in body and "Owner" not in body
    assert "stopped_by" not in TestClient(app, base_url=SITE).get("/api/vms").text


def test_a_stopped_container_shows_who_and_a_member_does_not_get_it(tmp_path):
    settings = pve_settings()
    host = next(iter(settings.podman_hosts))
    target = settings.podman_hosts[host]
    ssh = fake_ssh({target: PODMAN_OK})
    app = make_app(tmp_path, ssh=ssh, settings=settings)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    assert admin.post(f"/api/containers/{host}/app_example_c/start").status_code == 200
    assert admin.post(f"/api/containers/{host}/app_example_c/stop").status_code == 200
    rows = [c for h in admin.get("/api/containers?fresh=1").json()["hosts"] for c in h["containers"]]
    stopped = next(c for c in rows if c["name"] == "app_example_c")
    assert stopped["stopped_by"]["who"] == "Owner"
    running = next(c for c in rows if c["name"] == "app_example_d")
    assert "stopped_by" not in running
    sam = PeopleStore(people_path).add("Sam", "#cc6633", "2222", False)
    member = TestClient(app, base_url=SITE)
    assert member.post("/api/session", json={"id": sam["id"], "pin": "2222"}).status_code == 200
    body = member.get("/api/containers?fresh=1")
    assert body.status_code == 200 and "app_example_c" in body.text  # the list still comes back for a member
    assert "stopped_by" not in body.text and "Owner" not in body.text
