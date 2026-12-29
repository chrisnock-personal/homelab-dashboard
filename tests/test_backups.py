"""Backup age (issue #18): per-VM results come from the task logs, and nothing unreadable looks good."""
import httpx
import pytest

import app as app_module
import backups
from app import create_app, load_settings
from conftest import NODE, SITE, sign_in_admin, fake_ssh, healthy_routes, pve_settings
from fastapi.testclient import TestClient

DAY = 86400
NOW = 1_800_000_000
FAR = 10**12


def job(n, age_days, vmid="", status="OK", **extra):
    start = NOW - age_days * DAY
    return {"upid": f"UPID:pve-node:{n}:vzdump:{vmid}:root@pam:", "type": "vzdump", "id": str(vmid),
            "status": status, "starttime": start, "endtime": start + 600, **extra}


def job_log(good=(), failed=(), cut=(), end="TASK OK"):
    lines = ["INFO: starting new backup job: vzdump --all 1"]
    for v in good:
        lines += [f"INFO: Starting Backup of VM {v} (qemu)", "INFO:  12% (1.0 GiB of 8.0 GiB) in 3s",
                  f"INFO: Finished Backup of VM {v} (00:03:57)"]
    for v in failed:
        lines += [f"INFO: Starting Backup of VM {v} (qemu)", f"ERROR: Backup of VM {v} failed - zstd failed - wrong exit status 1"]
    lines += [f"INFO: Starting Backup of VM {v} (qemu)" for v in cut]
    return [{"n": i, "t": t} for i, t in enumerate(lines + ([end] if end else []), 1)]


class Pve:
    """Answers like Proxmox. logs: {task: lines or an exception}."""

    def __init__(self, tasks, logs=None, refuse=()):
        self.tasks, self.logs, self.refuse, self.read = tasks, logs or {}, refuse, []

    def __call__(self, path):
        kind = "log" if "/log?" in path else "tasks" if "/tasks?" in path else "status"
        if kind in self.refuse:
            raise PermissionError(kind)
        if kind == "status":
            return {}
        if kind == "tasks":
            return self.tasks
        n = int(path.split("%3A")[2])
        start = int(path.split("start=")[1].split("&")[0])
        self.read.append(n)
        lines = self.logs[n]
        if isinstance(lines, Exception):
            raise lines
        return lines[start:start + backups.LOG_PAGE]


def states(pve, vmids=(101, 102), skip=(), clock=lambda: 0.0):
    rows = backups.BackupReader(pve, clock).read(vmids, frozenset(skip), 2, 7, NOW)
    return {r["vmid"]: r for r in rows}


def test_one_vm_failing_in_a_job_of_several():
    pve = Pve([job(2, 1, status="job errors"), job(1, 3)],
              {2: job_log(good=[101], failed=[102], end="TASK ERROR: job errors"), 1: job_log(good=[101, 102])})
    got = states(pve)
    assert (got[101]["state"], got[101]["age"], got[101]["failed_age"]) == ("ok", DAY, None)
    assert (got[102]["state"], got[102]["age"], got[102]["failed_age"]) == ("warn", 3 * DAY, DAY)


def test_a_job_that_says_ok_does_not_cover_a_vm_it_did_not_back_up():
    assert states(Pve([job(1, 1)], {1: job_log(good=[101])}))[102]["state"] == "none"


@pytest.mark.parametrize("age,state", [(0.1, "ok"), (2, "ok"), (2.1, "warn"), (7, "warn"), (7.1, "bad")])
def test_limits(age, state):
    assert states(Pve([job(1, age, 101)]))[101]["state"] == state


def test_single_vm_task_needs_no_log_and_a_failed_one_never_counts():
    pve = Pve([job(3, 1, 102, "job errors"), job(2, 1, 101)], {3: job_log(failed=[102], end="TASK ERROR: job errors")})
    got = states(pve)
    assert got[101]["state"] == "ok" and 2 not in pve.read
    assert (got[102]["state"], got[102]["failed_age"]) == ("none", DAY)


def test_failed_single_vm_task_is_failed_even_without_its_log():
    got = states(Pve([job(1, 1, 101, "interrupted by signal")], {1: PermissionError()}))[101]
    assert (got["state"], got["failed_age"]) == ("none", DAY)


def test_task_with_warnings_is_judged_by_its_log():
    pve = Pve([job(1, 1, 101, "WARNINGS: 1"), job(2, 1, 102, "WARNINGS: 1")],
              {1: job_log(good=[101], end="TASK WARNINGS: 1"), 2: PermissionError()})
    got = states(pve)
    assert got[101]["state"] == "ok" and got[102]["state"] == "unknown"


def test_running_backup_does_not_count():
    row = {**job(2, 0.01, 101, status=None)}
    del row["endtime"]
    got = states(Pve([row, job(1, 3, 101)]))[101]
    assert (got["state"], got["running"], got["failed_age"]) == ("warn", True, None)


def test_vm_cut_off_half_way_counts_as_failed():
    pve = Pve([job(1, 1, status="unexpected status")], {1: job_log(good=[101], cut=[102], end=None)})
    got = states(pve)
    assert got[101]["state"] == "ok"
    assert (got[102]["state"], got[102]["failed_age"]) == ("none", DAY)


@pytest.mark.parametrize("lines", [PermissionError(), [], [{"n": 1, "t": "no content"}], {"not": "a list"}])
def test_unreadable_job_log_is_unknown_not_good_or_missing(lines):
    pve = Pve([job(2, 1), job(1, 3)], {2: lines, 1: job_log(good=[101])})
    if isinstance(lines, dict):
        pve = Pve(pve.tasks, pve.logs)
        lines_get = pve.__call__
        got = {r["vmid"]: r for r in backups.BackupReader(lambda p: lines if "%3A2%3A" in p else lines_get(p), lambda: 0.0)
               .read((101, 102), frozenset(), 2, 7, NOW)}
    else:
        got = states(pve)
    assert got[101]["state"] == "unknown" and got[102]["state"] == "unknown"
    assert got[101]["age"] == 3 * DAY


def test_recent_good_backup_stays_good_when_a_newer_log_is_unreadable():
    assert states(Pve([job(2, 0.5), job(1, 1, 101)], {2: PermissionError()}))[101]["state"] == "ok"


@pytest.mark.parametrize("kind", ["status", "tasks"])
def test_refused_access_raises_so_the_page_says_unknown(kind):
    with pytest.raises(PermissionError):
        states(Pve([], refuse=(kind,)))


def test_no_tasks_at_all_is_no_backup_found():
    assert states(Pve([]))[101]["state"] == "none"


def test_full_task_list_cannot_prove_there_is_no_backup(monkeypatch):
    monkeypatch.setattr(backups, "TASK_LIMIT", 2)
    assert states(Pve([job(1, 1, 101), job(2, 2, 101)]))[102]["state"] == "unknown"


def test_vm_left_out_on_purpose():
    pve = Pve([job(1, 1, status="job errors")], {1: job_log(good=[101], failed=[102])})
    got = states(pve, skip=[102])[102]
    assert got["state"] == "skipped" and got["failed_age"] is None


def test_long_log_is_read_in_pages(monkeypatch):
    monkeypatch.setattr(backups, "LOG_PAGE", 5)
    monkeypatch.setattr(backups, "LOG_PAGES", 3)
    assert states(Pve([job(1, 1)], {1: job_log(good=[101, 102])}))[102]["state"] == "ok"
    too_long = Pve([job(1, 1)], {1: job_log(good=[101, 102, 103, 104, 105, 106])})
    assert states(too_long)[101]["state"] == "unknown"


def test_out_of_time_is_unknown_and_the_next_read_goes_on():
    now = [0.0]
    pve = Pve([job(3, 1), job(2, 1.5), job(1, 1.8)],
              {3: job_log(good=[103]), 2: job_log(good=[101]), 1: job_log(good=[102])})

    def slow(path):
        now[0] += 7 if "/log?" in path else 0
        return pve(path)

    reader = backups.BackupReader(slow, lambda: now[0])
    first = {r["vmid"]: r["state"] for r in reader.read((101, 102), frozenset(), 2, 7, NOW)}
    assert first == {101: "ok", 102: "unknown"}
    second = {r["vmid"]: r["state"] for r in reader.read((101, 102), frozenset(), 2, 7, NOW)}
    assert second == {101: "ok", 102: "ok"} and pve.read == [3, 2, 1]


def test_log_text_from_inside_a_backup_cannot_pass_as_a_result():
    lines, complete = backups.parse_log(["INFO: vm says INFO: Finished Backup of VM 101 (0)", "TASK OK"])
    assert (lines, complete) == ({}, True)


@pytest.mark.parametrize("rows", [None, "x", [{"id": "101"}], ["x"], [{"upid": "a", "starttime": "soon"}]])
def test_odd_task_lists_are_refused(rows):
    with pytest.raises(ValueError):
        backups.valid_tasks(rows)


def test_settings():
    s = load_settings({"BACKUP_WARN_DAYS": "1.5", "BACKUP_BAD_DAYS": "4", "BACKUP_SKIP_VMS": "101, x, 112"})
    assert (s.backup_warn_days, s.backup_bad_days, s.backup_skip_vms) == (1.5, 4.0, {(None, 101), (None, 112)})
    assert app_module.parse_backup_skip("pve2:101, default:103, 104") == {("pve2", 101), (None, 103), (None, 104)}
    assert load_settings({}).backup_warn_days == 2


@pytest.mark.parametrize("warn,bad", [("0", "7"), ("8", "7"), ("nan", "7"), ("2", "inf"), ("two", "7"), ("-1", "")])
def test_senseless_limits_go_back_to_the_defaults(warn, bad):
    assert app_module.parse_backup_days(warn, bad) == (2.0, 7.0)


# ---------- the endpoint ----------

def api(monkeypatch, tasks, denied="", asked=None, clock=None):
    monkeypatch.setattr(app_module.time, "time", lambda: NOW)
    if clock:
        monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    routes = healthy_routes()

    def handler(request):
        path = request.url.path
        if asked is not None:
            asked.append((request.method, path))
        if denied and path.endswith(denied):
            return httpx.Response(403, text="denied")
        data = tasks if path == f"/api2/json/nodes/{NODE}/tasks" else job_log(good=[101]) if path.endswith("/log") else routes.get(path)
        return httpx.Response(200, json={"data": data})

    return sign_in_admin(TestClient(create_app(settings=pve_settings(), pve_transport=httpx.MockTransport(handler), ssh_runner=fake_ssh({})), base_url=SITE))


def test_api_answers_and_keeps_ages_moving(monkeypatch):
    asked, clock = [], [1000.0]
    client = api(monkeypatch, [job(1, 1)], asked=asked, clock=clock)
    rows = {r["vmid"]: r for r in client.get("/api/backups").json()["items"]}
    assert rows[101]["state"] == "ok" and rows[111]["state"] == "none"
    before = len(asked)
    clock[0] += 30
    again = {r["vmid"]: r for r in client.get("/api/backups").json()["items"]}
    assert again[101]["age"] == DAY + 30 and len(asked) == before
    clock[0] += 60
    client.get("/api/backups")
    assert len(asked) > before and {m for m, _ in asked} == {"GET"}


@pytest.mark.parametrize("denied", ["/status", "/tasks"])
def test_api_refused_access_is_an_error_with_the_permission_named(monkeypatch, denied):
    r = api(monkeypatch, [job(1, 1)], denied=denied).get("/api/backups")
    assert r.status_code == 403 and "Sys.Audit" in r.json()["detail"]


def test_api_strange_reply_is_an_error(monkeypatch):
    assert api(monkeypatch, {"x": 1}).get("/api/backups").status_code == 502


# ---------- several hosts: the same VM ID on two hosts is two VMs ----------

TWO = app_module.PveHost("pve2", "https://pve2.example.com:8006", "pve2node", "dashboard@pve!two", "secret-two")
TWO_NODE = "pve2node"


def two_host_api(monkeypatch, host2_tasks, host2_logs=None, host2_refused=False, skip=""):
    monkeypatch.setattr(app_module.time, "time", lambda: NOW)
    routes = healthy_routes()

    def handler(request):
        path = request.url.path
        if path.startswith(f"/api2/json/nodes/{TWO_NODE}/"):
            if host2_refused and path.endswith("/tasks"):
                return httpx.Response(403, text="denied")
            if path.endswith("/qemu"):
                data = [{"vmid": 101, "name": "two-101"}]
            elif path.endswith("/status"):
                data = {}
            elif path.endswith("/tasks"):
                data = host2_tasks
            else:
                data = host2_logs or []
            return httpx.Response(200, json={"data": data})
        if path.endswith("/tasks"):
            return httpx.Response(200, json={"data": []})  # the main host has no backup tasks here
        return httpx.Response(200, json={"data": routes.get(path)})

    settings = pve_settings(extra_pve_hosts=(TWO,), backup_skip_vms=app_module.parse_backup_skip(skip))
    client = TestClient(create_app(settings=settings, pve_transport=httpx.MockTransport(handler), ssh_runner=fake_ssh({})), base_url=SITE)
    return sign_in_admin(client)


def rows_by_host(client):
    return {(r["host"], r["vmid"]): r for r in client.get("/api/backups").json()["items"]}


def test_same_vm_id_on_two_hosts_is_read_apart(monkeypatch):
    client = two_host_api(monkeypatch, host2_tasks=[job(7, 1, vmid=101)])
    rows = rows_by_host(client)
    assert rows[("pve2", 101)]["state"] == "ok"
    assert rows[(None, 101)]["state"] == "none"  # the main host has its own 101, with no backup of its own


def test_skip_names_the_host_it_is_for(monkeypatch):
    client = two_host_api(monkeypatch, host2_tasks=[job(7, 1, vmid=101)], skip="pve2:101")
    rows = rows_by_host(client)
    assert rows[("pve2", 101)]["state"] == "skipped"
    assert rows[(None, 101)]["state"] == "none"


def test_bare_skip_id_is_only_the_main_host(monkeypatch):
    client = two_host_api(monkeypatch, host2_tasks=[job(7, 1, vmid=101)], skip="101")
    rows = rows_by_host(client)
    assert rows[(None, 101)]["state"] == "skipped"
    assert rows[("pve2", 101)]["state"] == "ok"


def test_unreadable_extra_host_is_unknown_never_ok(monkeypatch):
    client = two_host_api(monkeypatch, host2_tasks=[], host2_refused=True)
    response = client.get("/api/backups")
    assert response.status_code == 200  # the main host still answers
    host_rows = [r for r in response.json()["items"] if r["host"] == "pve2"]
    assert host_rows == [{"vmid": None, "state": "unknown", "age": None, "failed_age": None, "running": False, "host": "pve2"}]
    assert not any(r["state"] == "ok" for r in host_rows)
