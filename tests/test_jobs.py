"""The Backups tab: reading backup_jobs.json and what can be said about the VM backups. Sample data only."""
import json
import time

import pytest
from fastapi.testclient import TestClient

import jobs
from app import create_app
from conftest import NODE, SITE, sign_in_admin, healthy_routes, make_pve_transport, pve_settings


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
                     people_file=tmp_path / "people.json", jobs_file=path,
                     job_status_file=tmp_path / "job-status.json")
    return sign_in_admin(TestClient(app, base_url=SITE))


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


NOW = 1_798_000_000


def entry(hours_ago=1, ok=True, limit=26, words="done"):
    return {"last_run": NOW - hours_ago * 3600, "ok": ok, "words": words, "max_age_hours": limit}


@pytest.mark.parametrize("given,state", [
    (entry(), "ok"), (entry(30), "missed"), (entry(ok=False), "failed"), ({"ok": False}, "failed"),
    (None, "not_checked"), ([], "not_checked"), ({}, "not_checked"), (entry(ok="yes"), "not_checked"),
    (entry(ok=1), "not_checked"), (entry(-2), "not_checked"), ({**entry(), "last_run": "now"}, "not_checked"),
    ({**entry(), "max_age_hours": float("inf")}, "not_checked"), ({**entry(), "last_run": float("nan")}, "not_checked")])
def test_one_status_entry(given, state):
    assert jobs.entry_status(given, NOW)["state"] == state


def test_status_words_are_cut_and_cleaned():
    assert jobs.entry_status(entry(words="a\x00\nb" + "c" * 1000), NOW)["result"] == "ab" + "c" * (jobs.MAX_TEXT - 4)
    assert jobs.entry_status(entry(words={"x": 1}), NOW)["result"] == ""


def test_a_group_takes_its_worst_item():
    job = {"name": "Checks", "items": [{"name": "a"}, {"name": "b"}]}
    both = lambda a, b: jobs.with_status(job, {"Checks/a": a, "Checks/b": b}, NOW)
    assert both(entry(), entry(2))["words"] == "OK: 2 of 2" and both(entry(), entry(2))["age"] == 7200
    assert both(entry(), None)["state"] == "not_checked"
    assert both(entry(30), None)["state"] == "missed"
    assert both(entry(30), entry(ok=False))["words"] == "Failed: 1 of 2"


@pytest.mark.parametrize("content", [
    "not json", "[]", '{"jobs": {}}', '{"generated": "now", "jobs": {}}', f'{{"generated": {NOW}, "jobs": []}}',
    f'{{"generated": {NOW - 4 * 3600}, "jobs": {{}}}}', f'{{"generated": {NOW + 3600}, "jobs": {{}}}}',
    "[" * 50_000, " " * (jobs.MAX_FILE_BYTES + 1)])
def test_a_bad_or_old_status_file_is_not_used(tmp_path, content):
    path = tmp_path / "job-status.json"
    path.write_text(content)
    entries, problem = jobs.load_status(path, NOW)
    assert entries is None and problem


def test_no_status_file_or_a_folder(tmp_path):
    assert jobs.load_status(tmp_path / "job-status.json", NOW) == (None, None)
    assert jobs.load_status(tmp_path, NOW)[1]


def test_api_uses_the_status_file(tmp_path):
    client = client_for(tmp_path, healthy_routes(), write(tmp_path, {"name": "Proxy"}, {"name": "Absent"}))
    got = client.get("/api/jobs").json()
    assert got["status_read"] is False and got["status_problem"] is None and got["jobs"][0]["state"] == "not_checked"
    now = time.time()
    (tmp_path / "job-status.json").write_text(json.dumps({"generated": now, "jobs": {
        "Proxy": {"last_run": now - 60, "ok": False, "words": "no space", "max_age_hours": 26}}}))
    got = client.get("/api/jobs").json()
    assert got["status_read"] is True
    assert (got["jobs"][0]["state"], got["jobs"][0]["result"]) == ("failed", "no space")
    assert got["jobs"][1]["state"] == "not_checked"


def test_off_and_waiting():
    off = {"ok": None, "state": "off", "words": "Turned off by owner"}
    got = jobs.entry_status(off, NOW)
    assert (got["state"], got["words"]) == ("off", "Turned off by owner")
    assert jobs.entry_status({"ok": None, "state": "waiting"}, NOW)["words"] == "Waiting"
    for bad in ({"ok": None}, {"ok": None, "state": "fine"}, {"ok": None, "state": []}, {"state": "off"}):
        assert jobs.entry_status(bad, NOW)["state"] == "not_checked"
    assert jobs.entry_status({**entry(), "state": "off"}, NOW)["state"] == "ok"
    job = {"name": "Checks", "items": [{"name": "a"}, {"name": "b"}]}
    assert jobs.with_status(job, {"Checks/a": entry(), "Checks/b": off}, NOW)["words"] == "OK: 1 of 2"
    waiting = {"ok": None, "state": "waiting", "words": "First run due 27 Dec"}
    got = jobs.with_status(job, {"Checks/a": entry(), "Checks/b": waiting}, NOW)
    assert (got["state"], got["words"]) == ("waiting", "First run due 27 Dec")
