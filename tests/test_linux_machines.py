"""Standalone Linux machines card (#113): the reply is checked, a missing value is never shown as 0,
the dashboard only sends `lab-report`, answers are cached for 30 s, and the last good figures are kept.
Offline only: example addresses (192.0.2.x), placeholder names, fake SSH runners; no real machines."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

import linux_machines as lm
from conftest import SITE, sign_in_admin

GOOD = {
    "v": 1,
    "os": {"id": "ubuntu", "version": "24.04"},
    "uptime_s": 90061,
    "cpu_pct": 12.5,
    "mem_total_kb": 8000000,
    "mem_avail_kb": 2000000,
    "disks": [{"mount": "/", "size_kb": 100000, "used_kb": 40000},
              {"mount": "/srv/data", "size_kb": 100000, "used_kb": 50000}],
    "temp_c": 55.0,
    "failed_units": [],
    "updates": {"count": 3, "security": 0, "checked_at": 1700000000, "lists_at": time.time()},
    "reboot_required": False,
}


def dumps(**changes):
    data = dict(GOOD)
    data.update(changes)
    return json.dumps(data)


# parse_machines

def test_duplicate_name_is_refused_with_a_message():
    machines, problems = lm.parse_machines("pi-01|labmon@192.0.2.21, pi-01|labmon@192.0.2.22")
    assert machines == [("pi-01", "labmon@192.0.2.21")]
    assert len(problems) == 1 and "listed twice" in problems[0]


def test_machines_are_name_and_target_pairs():
    machines, problems = lm.parse_machines("pi-01|labmon@192.0.2.21, nas|labmon@nas.example.lan")
    assert machines == [("pi-01", "labmon@192.0.2.21"), ("nas", "labmon@nas.example.lan")]
    assert problems == []


def test_bad_machine_entries_are_reported_not_used():
    machines, problems = lm.parse_machines("ok|labmon@192.0.2.5, no-target, bad name|x@y, a|-oProxyCommand=x")
    assert machines == [("ok", "labmon@192.0.2.5")]
    assert len(problems) == 3


def test_target_cannot_start_with_an_option():
    machines, _ = lm.parse_machines("evil|-oProxyCommand=id")
    assert machines == []


# check_report

def test_good_report_is_kept():
    r = lm.check_report(dumps())
    assert r["cpu_pct"] == 12.5 and r["disks"][0]["mount"] == "/" and r["os"] == "ubuntu 24.04"


def test_missing_temperature_is_none_not_zero():
    data = json.loads(dumps())
    del data["temp_c"]
    r = lm.check_report(json.dumps(data))
    assert r["temp_c"] is None
    assert lm.figures(r)["temp_c"] is None


def test_junk_is_refused():
    with pytest.raises(lm.ReportError):
        lm.check_report("<html>login</html>")


def test_wrong_version_is_refused():
    with pytest.raises(lm.ReportError):
        lm.check_report(dumps(v=2))


def test_oversized_reply_is_refused():
    with pytest.raises(lm.ReportError):
        lm.check_report(json.dumps({"v": 1, "os": {"id": "x" * (lm.MAX_REPLY + 10)}}))


def test_wrong_types_become_none():
    r = lm.check_report(dumps(cpu_pct="high", uptime_s=True, mem_total_kb=-5, reboot_required="yes"))
    assert r["cpu_pct"] is None and r["uptime_s"] is None and r["mem_total_kb"] is None
    assert r["reboot_required"] is None


def test_used_is_capped_at_size():
    r = lm.check_report(dumps(disks=[{"mount": "/", "size_kb": 100, "used_kb": 500}]))
    assert r["disks"][0]["used_kb"] == 100


def test_disk_and_unit_lists_are_capped():
    disks = [{"mount": f"/m{i}", "size_kb": 10, "used_kb": 1} for i in range(80)]
    units = [f"svc{i}.service" for i in range(80)]
    r = lm.check_report(dumps(disks=disks, failed_units=units))
    assert len(r["disks"]) == lm.MAX_DISKS and len(r["failed_units"]) == lm.MAX_UNITS


def test_control_characters_are_removed_from_text():
    r = lm.check_report(dumps(os={"id": "ubu\x1b[31mntu", "version": "24.04"}))
    assert "\x1b" not in r["os"]


# assess and figures

def test_healthy_machine_is_up():
    status, reasons = lm.assess(lm.check_report(dumps(disks=[{"mount": "/", "size_kb": 100, "used_kb": 10}])))
    assert status == "up" and reasons == []


def test_warning_reasons_are_plain_words():
    r = lm.check_report(dumps(temp_c=85.0, failed_units=["a.service"], reboot_required=True,
                              updates={"count": 4, "security": 2, "checked_at": 1, "lists_at": time.time()}))
    status, reasons = lm.assess(r)
    assert status == "warning"
    assert "temperature 85 C" in reasons
    assert "1 failed service" in reasons
    assert "reboot needed" in reasons
    assert "2 security updates" in reasons


def test_full_disk_is_a_warning():
    full = dumps(disks=[{"mount": "/srv/data", "size_kb": 100000, "used_kb": 95000}])
    status, reasons = lm.assess(lm.check_report(full))
    assert status == "warning" and any("/srv/data" in x and "95%" in x for x in reasons)


def test_unknown_values_are_not_a_warning():
    r = lm.check_report(json.dumps({"v": 1}))
    assert lm.assess(r) == ("up", [])
    f = lm.figures(r)
    assert f["cpu_pct"] is None and f["mem_pct"] is None and f["disk_pct"] is None
    assert f["failed"] is None and f["updates"] is None


def test_stale_package_lists_are_flagged():
    old = time.time() - 5 * 24 * 3600
    r = lm.check_report(dumps(updates={"count": 0, "security": 0, "checked_at": 1, "lists_at": old}))
    assert lm.figures(r)["lists_stale"] is True


def test_memory_percent_from_total_and_available():
    assert lm.figures(lm.check_report(dumps()))["mem_pct"] == 75.0


# LinuxMachineReader

class FakeClock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


def test_only_the_forced_command_is_sent():
    calls = []

    def runner(target, command, timeout):
        calls.append((target, command, timeout))
        return dumps()

    reader = lm.LinuxMachineReader([("pi-01", "labmon@192.0.2.21")], runner, FakeClock())
    reader.read_all()
    assert calls == [("labmon@192.0.2.21", "lab-report", lm.REPORT_TIMEOUT_S)]


def test_answer_is_reused_for_thirty_seconds():
    calls, clock = [], FakeClock()

    def runner(target, command, timeout):
        calls.append(1)
        return dumps()

    reader = lm.LinuxMachineReader([("pi-01", "labmon@192.0.2.21")], runner, clock)
    reader.read_all()
    clock.now += 29
    reader.read_all()
    assert len(calls) == 1
    clock.now += 2
    reader.read_all()
    assert len(calls) == 2


def test_unreachable_after_two_failures_with_last_values_kept():
    clock = FakeClock()
    state = {"fail": False}

    def runner(target, command, timeout):
        if state["fail"]:
            raise RuntimeError("timed out")
        return dumps()

    reader = lm.LinuxMachineReader([("pi-01", "labmon@192.0.2.21")], runner, clock)
    first = reader.read_all()[0]
    assert first["status"] == "up" and first["stale"] is False

    state["fail"] = True
    clock.now += lm.CACHE_S
    once = reader.read_all()[0]
    assert once["status"] == "up" and once["stale"] is True  # one miss: still shown as up, marked old

    clock.now += lm.CACHE_S
    twice = reader.read_all()[0]
    assert twice["status"] == "unreachable"
    assert twice["figures"] is not None and twice["figures"]["cpu_pct"] == 12.5
    assert twice["at"] is not None


def test_failed_first_read_has_no_figures():
    def runner(target, command, timeout):
        raise RuntimeError("refused")

    view = lm.LinuxMachineReader([("pi-01", "labmon@192.0.2.21")], runner, FakeClock()).read_all()[0]
    assert view["status"] == "unreachable" and view["figures"] is None


def test_bad_reply_keeps_last_good_and_says_why():
    clock = FakeClock()
    replies = [dumps(), "not json"]

    def runner(target, command, timeout):
        return replies.pop(0)

    reader = lm.LinuxMachineReader([("pi-01", "labmon@192.0.2.21")], runner, clock)
    reader.read_all()
    clock.now += lm.CACHE_S
    view = reader.read_all()[0]
    assert view["stale"] is True and view["figures"]["cpu_pct"] == 12.5
    assert reader.cache["pi-01"]["error"] == "the report is not JSON"


def test_no_machines_means_no_ssh():
    def runner(*a, **k):
        raise AssertionError("must not run")

    assert lm.LinuxMachineReader([], runner).read_all() == []



# The route: signed-in only, and no SSH when no machine is listed

def test_linux_route_needs_sign_in(client_factory):
    c = client_factory()
    sign_in_admin(c)  # the gate applies once an admin exists
    anon = TestClient(c.app, base_url=SITE)
    assert anon.get("/api/linux-machines").status_code == 401
    assert c.get("/api/linux-machines").json() == {"machines": [], "problems": [], "wakeable": [], "vm_links": {}}  # no machines: no SSH at all



# The real SSH runner, with a fake `ssh` on the PATH (no network)

def fake_ssh_on_path(tmp_path, monkeypatch, body):
    script = tmp_path / "ssh"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")


def test_capped_runner_returns_a_normal_reply(tmp_path, monkeypatch):
    import app as app_module
    fake_ssh_on_path(tmp_path, monkeypatch, "echo '{\"v\":1}'")
    assert json.loads(app_module._run_ssh_capped("labmon@192.0.2.21", "lab-report", 5, lm.MAX_REPLY)) == {"v": 1}


def test_capped_runner_stops_at_the_cap(tmp_path, monkeypatch):
    import app as app_module
    fake_ssh_on_path(tmp_path, monkeypatch, "head -c 40000 /dev/zero | tr '\\0' 'x'")
    with pytest.raises(lm.ReportError, match="too large"):
        app_module._run_ssh_capped("labmon@192.0.2.21", "lab-report", 5, lm.MAX_REPLY)


def test_capped_runner_times_out(tmp_path, monkeypatch):
    import app as app_module
    fake_ssh_on_path(tmp_path, monkeypatch, "sleep 5")
    with pytest.raises(app_module.SshError) as info:
        app_module._run_ssh_capped("labmon@192.0.2.21", "lab-report", 0.5, lm.MAX_REPLY)
    assert info.value.timed_out is True


# Machine-to-VM links (#217): machine=vm, lower-cased; bad entries are refused when saved

def test_parse_vm_links_keeps_good_pairs_and_skips_bad():
    assert lm.parse_vm_links("Lab-Box-02=vm-box-02, lab-spare=spare") == {"lab-box-02": "vm-box-02", "lab-spare": "spare"}
    assert lm.parse_vm_links("no-equals, bad name=vm, ok=fine") == {"ok": "fine"}
    assert lm.parse_vm_links("") == {}


def test_check_linux_vm_links_refuses_bad_form():
    import config_fields
    assert config_fields.check_linux_vm_links("lab-box-02=vm-box-02") == "lab-box-02=vm-box-02"
    assert config_fields.check_linux_vm_links("") == ""
    for bad in ["lab-box-02", "=vm", "lab box=vm", "lab-box-02=vm,lab-x"]:
        with pytest.raises(ValueError):
            config_fields.check_linux_vm_links(bad)
