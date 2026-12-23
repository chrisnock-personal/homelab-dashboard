"""The Backups tab: reading backup_jobs.json and what can be said about the VM backups. Sample data only."""
import json
import time

import pytest
from fastapi.testclient import TestClient

import jobs
from app import create_app
from conftest import NODE, SITE, healthy_routes, make_pve_transport, pve_settings


def row(state="ok", age=1000, failed_age=None):
    return {"vmid": 101, "state": state, "age": age, "failed_age": failed_age, "running": False}


def write(tmp_path, *entries):
    path = tmp_path / "backup_jobs.json"
    path.write_text(json.dumps({"jobs": list(entries)}))
    return path


def test_the_example_file_loads():
    assert jobs.load_jobs(__import__("pathlib").Path(__file__).parent.parent / "backup_jobs.example.json")


def test_no_file_is_not_an_error(tmp_path):
    assert jobs.load_jobs(tmp_path / "none.json") is None


@pytest.mark.parametrize("entry", [{}, {"name": "a", "kind": "other"}, {"name": "a", "source": "ssh"},
                                   {"name": "a", "destination": "192.0.2.5:/backups"}, {"name": "a", "items": [{}]}])
def test_bad_entries_are_refused(tmp_path, entry):
    with pytest.raises(jobs.JobsError):
        jobs.load_jobs(write(tmp_path, entry))


@pytest.mark.parametrize("rows,state", [
    (None, "not_checked"), ([], "not_checked"), ([row("skipped")], "not_checked"),
    ([row()], "ok"), ([row(), row("warn", 300000)], "old"), ([row("unknown", None)], "not_checked"),
    ([row(age=5000, failed_age=100)], "failed"), ([row(age=100, failed_age=5000)], "ok")])
def test_result_of_the_vm_backups(rows, state):
    assert jobs.proxmox_status(rows)["state"] == state


def test_plan_from_proxmox():
    plan = jobs.proxmox_plan([{"schedule": "sun 01:00", "next-run": 1798333200, "prune-backups": "keep-weekly=1"},
                              {"schedule": "daily", "next-run": 1798000000, "enabled": 0}])
    assert plan == {"schedule": "sun 01:00", "retention": "Keep 1 weekly", "next_run": 1798333200}
    assert jobs.proxmox_plan([{"schedule": "daily", "prune-backups": {"keep-last": 3}}])["retention"] == "Keep 3 last"
    assert jobs.proxmox_plan(None)["schedule"] is None
    assert jobs.proxmox_plan([])["next_run"] is None


def client_for(tmp_path, routes, path, **kwargs):
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes, **kwargs),
                     people_file=tmp_path / "people.json", jobs_file=path)
    return TestClient(app, base_url=SITE)


VM_JOB = {"name": "VM backups", "source": jobs.PROXMOX, "schedule": "Weekly"}


def test_api_reads_schedule_and_last_run(tmp_path):
    routes = healthy_routes()
    start = time.time() - 3600
    routes["/api2/json/cluster/backup"] = [{"schedule": "sun 01:00", "next-run": 1798333200, "prune-backups": "keep-weekly=1"}]
    routes[f"/api2/json/nodes/{NODE}/tasks"] = [
        {"upid": "UPID:a", "type": "vzdump", "id": "101", "starttime": start, "endtime": start + 60, "status": "OK"}]
    got = client_for(tmp_path, routes, write(tmp_path, VM_JOB, {"name": "Other"})).get("/api/jobs").json()["jobs"]
    assert (got[0]["schedule"], got[0]["retention"], got[0]["last_run"]["words"]) == ("sun 01:00", "Keep 1 weekly", "OK")
    assert got[1]["state"] == "not_checked"


def test_api_says_not_read_when_refused(tmp_path):
    client = client_for(tmp_path, healthy_routes(), write(tmp_path, VM_JOB), status_overrides={"/cluster/backup": 403, "/tasks": 403})
    got = client.get("/api/jobs").json()["jobs"][0]
    assert got["state"] == "not_checked" and got["schedule"] == "Not read (listed: Weekly)"
    assert got["last_run"] is None and got["retention"] is None
