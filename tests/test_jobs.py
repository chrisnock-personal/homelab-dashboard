"""The Backups tab: reading backup_jobs.json and what can be said about the VM backups. Sample data only."""
import json
import time

import pytest
from fastapi.testclient import TestClient

import job_logs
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


def client_for(tmp_path, routes, path, logs_dir=None, **kwargs):
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes, **kwargs),
                     people_file=tmp_path / "people.json", jobs_file=path,
                     job_status_file=tmp_path / "job-status.json",
                     job_logs_dir=logs_dir or tmp_path / "job-logs")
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


def test_api_returns_the_log_of_the_newest_backup_run(tmp_path):
    routes = healthy_routes()
    start = time.time() - 3600
    routes[f"/api2/json/nodes/{NODE}/tasks"] = [
        {"upid": "UPID:a", "type": "vzdump", "id": "101", "starttime": start, "endtime": start + 60, "status": "OK"}]
    routes[f"/api2/json/nodes/{NODE}/tasks/UPID:a/log"] = [{"n": 1, "t": "INFO: start"}, {"n": 2, "t": "password=VALUE"}]
    client = client_for(tmp_path, routes, write(tmp_path, VM_JOB, {"name": "Other"}))
    reply = client.get("/api/jobs/0/log")
    assert reply.status_code == 200
    assert reply.json()["log"] == ["INFO: start", "[line removed: it may hold a secret]"]
    assert reply.json()["task"]["running"] is False and reply.json()["task"]["status"] == "OK"
    other = client.get("/api/jobs/1/log").json()
    assert other["log"] is None and other["message"] == "The log has not been collected yet."


PROXY = {"name": "Proxy config backup", "kind": "backup"}


def saved(tmp_path, entry, generated=None, files=None):
    """A job-status.json with one entry for the proxy job, and any log files the test writes."""
    status = {"generated": generated or time.time(), "jobs": {"Proxy config backup": entry}}
    (tmp_path / "job-status.json").write_text(json.dumps(status))
    logs = tmp_path / "job-logs"
    logs.mkdir(exist_ok=True)
    for name, text in (files or {}).items():
        (logs / name).write_text(text)
    return logs


def test_api_shows_the_log_a_script_saved_for_a_job(tmp_path):
    logs = saved(tmp_path, {"last_run": time.time() - 100, "ok": True, "words": "done", "max_age_hours": 26, "log_file": "proxy.log"},
                 files={"proxy.log": "INFO: copied\npass=VALUE\nINFO: done\n"})
    client = client_for(tmp_path, healthy_routes(), write(tmp_path, VM_JOB, PROXY), logs_dir=logs)
    reply = client.get("/api/jobs/1/log").json()
    assert reply["log"] == ["INFO: copied", "[line removed: it may hold a secret]", "INFO: done"]
    assert reply["task"]["status"] == "OK" and reply["task"]["started"] and reply["task"]["ended"] is None


@pytest.mark.parametrize("entry,files,detail", [
    ({"ok": True, "log_file": "missing.log"}, {}, "No log has been saved"),
    ({"ok": True, "log_file": "../secret.log"}, {}, "No log has been saved"),
    ({"ok": True}, {}, "finished OK and wrote no output"),
    ({"ok": True, "log_file": "link.log"}, {"target.txt": "INFO: linked"}, "could not be read"),
])
def test_saved_log_refusals_are_said_plainly(tmp_path, entry, files, detail):
    logs = saved(tmp_path, entry, files=files)
    if entry.get("log_file") == "link.log":
        (logs / "link.log").symlink_to(logs / "target.txt")
    client = client_for(tmp_path, healthy_routes(), write(tmp_path, VM_JOB, PROXY), logs_dir=logs)
    reply = client.get("/api/jobs/1/log")
    assert reply.status_code == 200 and detail in reply.json()["message"]


def test_saved_log_with_an_old_status_file_is_not_shown(tmp_path):
    logs = saved(tmp_path, {"ok": True, "log_file": "proxy.log"}, generated=time.time() - 5 * 3600, files={"proxy.log": "INFO: x"})
    client = client_for(tmp_path, healthy_routes(), write(tmp_path, VM_JOB, PROXY), logs_dir=logs)
    assert client.get("/api/jobs/1/log").status_code == 503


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
    assert jobs.with_status(job, {"Checks/a": entry(), "Checks/b": off}, NOW)["words"] == "OK: 1 of 1, 1 off"
    waiting = {"ok": None, "state": "waiting", "words": "First run due 27 Dec"}
    got = jobs.with_status(job, {"Checks/a": entry(), "Checks/b": waiting}, NOW)
    assert (got["state"], got["words"]) == ("waiting", "First run due 27 Dec")


def test_an_item_turned_off_does_not_count_in_the_group(): # #289
    off = {"ok": None, "state": "off", "words": "Turned off by owner"}
    job = {"name": "Checks", "items": [{"name": "a"}, {"name": "b"}, {"name": "c"}, {"name": "d"}]}
    got = jobs.with_status(job, {"Checks/a": entry(), "Checks/b": entry(), "Checks/c": entry(), "Checks/d": off}, NOW)
    assert (got["state"], got["words"]) == ("ok", "OK: 3 of 3, 1 off")
    everything_off = {f"Checks/{x}": off for x in "abcd"}
    got = jobs.with_status(job, everything_off, NOW)
    assert (got["state"], got["words"]) == ("off", "Off: 4 of 4")
    unread = jobs.with_status(job, {"Checks/a": entry(), "Checks/d": off}, NOW)
    assert unread["state"] == "not_checked" and unread["words"].endswith(", 1 off") and "OK" not in unread["words"]


# Restore tests (#133, step 1): read from an optional restore_test on a job or item in job-status.json.
RNOW = 1_800_000_000.0


@pytest.mark.parametrize("raw, state, label", [
    (None, "never", "Never tested"),
    ({"at": RNOW - 3 * 86400, "ok": True, "scope": "stored", "words": "25 tables, 0 errors"}, "tested", "Restore tested 3 days ago"),
    ({"at": RNOW - 3 * 86400, "ok": True, "scope": "method"}, "method", "Method tested only, 3 days ago"),
    ({"at": RNOW - 3 * 86400, "ok": False, "scope": "stored"}, "failed", "Restore test failed 3 days ago"),
    ({"at": RNOW - 100 * 86400, "ok": True, "scope": "stored"}, "due", "Restore test due, last 100 days ago"),
    ({"at": RNOW - 2 * 3600, "ok": True, "scope": "stored"}, "tested", "Restore tested 2 h ago"),
    ({"at": RNOW - 60, "ok": True, "scope": "stored"}, "tested", "Restore tested less than an hour ago"),
])
def test_restore_states(raw, state, label):
    got = jobs.restore_status(raw, RNOW)
    assert (got["state"], got["label"]) == (state, label)


def test_restore_default_is_90_days_and_can_be_set():
    stored = {"at": RNOW - 70 * 86400, "ok": True, "scope": "stored"}
    assert jobs.restore_status(stored, RNOW)["state"] == "tested"
    assert jobs.restore_status({**stored, "max_age_days": 60}, RNOW)["state"] == "due"
    assert jobs.restore_status({**stored, "max_age_days": 0}, RNOW)["state"] == "tested"  # out of range: the default


@pytest.mark.parametrize("raw", [
    {"at": RNOW, "ok": True},  # no scope
    {"at": RNOW, "ok": "yes", "scope": "stored"},  # ok is not a true or false
    {"at": RNOW, "ok": True, "scope": "everything"},
    {"at": None, "ok": True, "scope": "stored"},
    {"at": RNOW + 3600, "ok": True, "scope": "stored"},  # a time in the future
    "not a record",
])
def test_bad_restore_records_count_as_never_tested(raw):
    assert jobs.restore_status(raw, RNOW)["state"] == "never"


def test_restore_words_keep_ip_addresses_off_the_page():
    got = jobs.restore_status({"at": RNOW, "ok": True, "scope": "stored", "words": "restored to 192.0.2.10"}, RNOW)
    assert got["detail"] == ""
    got = jobs.restore_status({"at": RNOW, "ok": True, "scope": "stored", "words": "25 tables, 0 errors"}, RNOW)
    assert got["detail"] == "25 tables, 0 errors"


def test_a_group_takes_its_worst_restore_test():
    job = {"name": "Weekly", "items": [{"name": "A"}, {"name": "B"}]}
    entries = {"Weekly/A": {"restore_test": {"at": RNOW, "ok": True, "scope": "stored"}},
                "Weekly/B": {"restore_test": {"at": RNOW - 100 * 86400, "ok": True, "scope": "stored"}}}
    got = jobs.with_restore(job, entries, RNOW)
    assert got["restore"]["state"] == "due"
    assert [item["restore"]["state"] for item in got["items"]] == ["tested", "due"]


def test_automation_jobs_have_no_restore_test():
    job = {"name": "Tidy-up", "kind": "automation", "items": [{"name": "Old logs"}]}
    assert jobs.with_restore(job, {}, RNOW) == job


def test_api_shows_restore_tests_and_old_files_still_work(tmp_path):
    client = client_for(tmp_path, healthy_routes(), write(tmp_path, {"name": "Proxy"}, {"name": "Group", "items": [{"name": "Files"}]}))
    now = time.time()
    (tmp_path / "job-status.json").write_text(json.dumps({"generated": now, "jobs": {
        "Proxy": {"last_run": now - 60, "ok": True, "max_age_hours": 26, "restore_test": {"at": now - 86400, "ok": True, "scope": "stored", "words": "3 files"}},
        "Group/Files": {"last_run": now - 60, "ok": True, "max_age_hours": 26}}}))
    got = client.get("/api/jobs").json()
    proxy, group = got["jobs"]
    assert (proxy["state"], proxy["restore"]["state"], proxy["restore"]["label"]) == ("ok", "tested", "Restore tested 1 day ago")
    assert group["items"][0]["restore"]["state"] == "never" and group["restore"]["state"] == "never"


def test_grouped_job_returns_each_items_own_log(tmp_path):
    """#283: a group's log reply has one entry per item, each read from its own saved log. One bad item does not hide the rest."""
    now = time.time()
    status = {"generated": now, "jobs": {
        "Sample group/sample-one": {"ok": True, "last_run": now - 100, "max_age_hours": 26, "words": "12 of 12 names", "log_file": "dns.log"},
        "Sample group/sample-two": {"ok": False, "last_run": now - 200, "max_age_hours": 26, "log_file": "ssh.log"},
        "Sample group/sample-three": {"ok": None, "state": "waiting", "words": "Waiting for its first run"},
        "Sample group/sample-four": {"ok": True, "last_run": now - 300, "max_age_hours": 26, "log_file": "gone.log"},
    }}
    (tmp_path / "job-status.json").write_text(json.dumps(status))
    logs = tmp_path / "job-logs"
    logs.mkdir()
    (logs / "dns.log").write_text("INFO: 12 of 12 names\npassword=VALUE\n")
    (logs / "ssh.log").write_text("connect timed out\n")
    group = {"name": "Sample group", "kind": "automation", "items": [{"name": n} for n in
             ("sample-one", "sample-two", "sample-three", "sample-four")]}
    (tmp_path / "backup_jobs.json").write_text(json.dumps({"jobs": [group]}))
    client = client_for(tmp_path, healthy_routes(), tmp_path / "backup_jobs.json", logs_dir=logs)
    reply = client.get("/api/jobs/0/log").json()
    rows = {row["name"]: row for row in reply["items"]}
    assert rows["sample-one"]["log"] == ["INFO: 12 of 12 names", "[line removed: it may hold a secret]"]
    assert rows["sample-one"]["state"] == "ok" and rows["sample-one"]["task"]["status"] == "OK"
    assert rows["sample-one"]["result"] == "12 of 12 names" and rows["sample-four"]["result"] == ""
    assert rows["sample-two"]["log"] == ["connect timed out"] and rows["sample-two"]["state"] == "failed"
    assert rows["sample-three"]["log"] is None and "has not run yet" in rows["sample-three"]["message"]
    assert rows["sample-four"]["log"] is None and "No log has been saved" in rows["sample-four"]["message"]


# #54: a job can name an extra Proxmox host; without a name it is the main host, as before.
def test_job_host_is_optional_and_defaults_to_the_main_host(tmp_path):
    jobs_list = jobs.load_jobs(write(tmp_path, VM_JOB, {**VM_JOB, "name": "Lab VMs", "host": "lab-b"}))
    assert [job["host"] for job in jobs_list] == [None, "lab-b"]


@pytest.mark.parametrize("entry", [
    {"name": "Bad", "source": jobs.PROXMOX, "host": "  "},
    {"name": "Bad", "source": jobs.PROXMOX, "host": "192.0.2.30"},
    {"name": "Bad", "source": jobs.PROXMOX, "host": 7},
    {"name": "Bad", "host": "lab-b"},
])
def test_bad_job_host_is_refused(tmp_path, entry):
    with pytest.raises(jobs.JobsError):
        jobs.load_jobs(write(tmp_path, entry))


def test_host_rows_pick_only_the_jobs_host():
    items = [{"host": None, "vmid": 101}, {"host": "lab-b", "vmid": 101}, {"host": "lab-b", "vmid": 102}]
    assert jobs.host_rows(items, None) == [{"host": None, "vmid": 101}]
    assert [row["vmid"] for row in jobs.host_rows(items, "lab-b")] == [101, 102]
    assert jobs.host_rows(items, "lab-z") == []
    assert jobs.host_rows(None, "lab-b") is None


def test_job_on_a_host_with_no_rows_is_not_checked_and_main_job_is_unchanged(tmp_path):
    routes = healthy_routes()
    lab = {**VM_JOB, "name": "Lab VMs", "host": "lab-z"}
    alone = client_for(tmp_path, routes, write(tmp_path, VM_JOB)).get("/api/jobs").json()["jobs"]
    got = client_for(tmp_path, routes, write(tmp_path, VM_JOB, lab)).get("/api/jobs").json()["jobs"]
    assert got[0] == alone[0]
    assert got[1]["state"] == "not_checked"
    assert got[1]["schedule"] == "Not read (listed: Weekly)"


# #339: a job with no log says why: turned off, not run yet (with its first due time when known), ran OK with no
# output, or, only when none of those applies, that the log has not been collected yet.
@pytest.mark.parametrize("entry,expected", [
    ({"ok": None, "state": "off", "words": "Turned off by owner"}, "This job is turned off."),
    ({"ok": None, "state": "waiting"}, "This job has not run yet."),
    ({"ok": None, "state": "waiting", "due": 1798333200},
     "This job has not run yet. First run due 27 Dec 2026 01:00 UTC."),
    ({"ok": True, "last_run": 1797990000}, "The last run finished OK and wrote no output."),
    ({"ok": False, "last_run": 1797990000, "log_file": "x.log"}, "The log has not been collected yet."),
    (None, "The log has not been collected yet."),
])
def test_no_log_reason_is_said_in_words(entry, expected):
    assert job_logs.no_log_message(entry, 0) == expected
