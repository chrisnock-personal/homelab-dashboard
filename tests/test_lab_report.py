"""The two scripts that go on the lab machines (#113), tested with sample text only.
tools/lab_report.py (read-only report) and tools/labmon_collect.py (package list counts).
Offline: no real /proc, no real package manager; sample data only."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lab = load("lab_report")
collect = load("labmon_collect")


def test_os_release_reads_id_and_version():
    text = 'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n'
    assert lab.os_release(text) == {"id": "ubuntu", "version": "24.04"}


def test_os_release_missing_fields_are_none():
    assert lab.os_release("") == {"id": None, "version": None}


def test_uptime_from_proc_text():
    assert lab.uptime_s("90061.52 300.1\n") == 90061


def test_cpu_percent_from_two_samples():
    first = (1000, 800)
    second = (1100, 850)  # 100 jiffies passed, 50 of them idle
    assert lab.cpu_pct(first, second) == 50.0


def test_cpu_sample_counts_iowait_as_idle():
    text = "cpu  100 0 50 800 50 0 0 0 0 0\n"
    total, idle = lab.cpu_sample(text)
    assert total == 1000 and idle == 850


def test_cpu_unknown_when_no_time_passed():
    assert lab.cpu_pct((10, 5), (10, 5)) is None


def test_meminfo_values_in_kb():
    text = "MemTotal:        8000000 kB\nMemFree:  100 kB\nMemAvailable:    2000000 kB\n"
    assert lab.meminfo(text) == (8000000, 2000000)


def test_df_keeps_mount_points_with_spaces():
    out = ("Filesystem     1024-blocks    Used Available Capacity Mounted on\n"
           "/dev/sda1          100000   40000     60000      40% /\n"
           "/dev/sdb1          100000   95000      5000      95% /mnt/usb drive\n")
    assert lab.parse_df(out) == [
        {"mount": "/", "size_kb": 100000, "used_kb": 40000},
        {"mount": "/mnt/usb drive", "size_kb": 100000, "used_kb": 95000},
    ]


def test_df_skips_junk_lines():
    assert lab.parse_df("header\nnot a row\n") == []


def test_temperature_takes_the_highest_valid_reading(monkeypatch):
    values = {"/a/temp": "55000\n", "/b/temp": "81500\n", "/c/temp": "0\n", "/d/temp": "999999\n", "/e/temp": "oops"}
    monkeypatch.setattr(lab.glob, "glob", lambda pattern: list(values) if "thermal" in pattern or "hwmon" in pattern else [])
    monkeypatch.setattr(lab, "read_text", lambda path: values.get(path))
    assert lab.temperature() == 81.5


def test_temperature_none_when_no_sensor(monkeypatch):
    monkeypatch.setattr(lab.glob, "glob", lambda pattern: [])
    assert lab.temperature() is None


def test_reboot_marker_file_wins(monkeypatch):
    monkeypatch.setattr(lab.os.path, "exists", lambda p: p == "/run/reboot-required")
    assert lab.reboot_required({"reboot_required": False}) is True


def test_reboot_comes_from_the_collector_file(monkeypatch):
    monkeypatch.setattr(lab.os.path, "exists", lambda p: False)
    assert lab.reboot_required({"reboot_required": False}) is False
    assert lab.reboot_required({"reboot_required": True}) is True


def test_reboot_unknown_is_none_not_false(monkeypatch):
    monkeypatch.setattr(lab.os.path, "exists", lambda p: False)
    assert lab.reboot_required(None) is None
    assert lab.reboot_required({"reboot_required": "yes"}) is None


def test_df_output_is_used_even_when_one_mount_fails(monkeypatch):
    class Done:
        returncode = 1
        stdout = ("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                  "/dev/sda1 100000 40000 60000 40% /\n")
        stderr = "df: /mnt/locked: Permission denied"
    monkeypatch.setattr(lab.subprocess, "run", lambda *a, **k: Done())
    assert lab.disks() == [{"mount": "/", "size_kb": 100000, "used_kb": 40000}]


def test_report_is_one_json_object_with_version(monkeypatch):
    monkeypatch.setattr(lab, "cpu_sample", lambda text=None: None)
    monkeypatch.setattr(lab.time, "sleep", lambda s: None)
    monkeypatch.setattr(lab, "meminfo", lambda text=None: (None, None))
    monkeypatch.setattr(lab, "disks", lambda: None)
    monkeypatch.setattr(lab, "temperature", lambda: None)
    monkeypatch.setattr(lab, "failed_units", lambda: None)
    monkeypatch.setattr(lab, "updates", lambda: None)
    monkeypatch.setattr(lab, "reboot_required", lambda os_id: None)
    data = lab.report()
    assert data["v"] == 1
    assert data["cpu_pct"] is None and data["failed_units"] is None  # unknown stays unknown
    json.dumps(data)


def test_dnf_list_stops_at_the_obsoleting_section():
    out = ("Last metadata expiration check: 0:10:00 ago.\n"
           "bash.x86_64    5.2.26-1.fc40    updates\n"
           "\n"
           "Obsoleting Packages\n"
           "oldlib.x86_64  1.0-1.fc40    updates\n")
    assert collect.parse_dnf_list(out) == 1


def test_apt_simulation_counts_upgrades_and_security():
    out = ("Reading package lists...\n"
           "Inst libssl3 [3.0.2-0ubuntu1.14] (3.0.2-0ubuntu1.15 Ubuntu:22.04/jammy-security [amd64])\n"
           "Inst curl [7.81.0] (7.81.0-1ubuntu1.16 Ubuntu:22.04/jammy-updates [amd64])\n"
           "Conf curl (7.81.0-1ubuntu1.16)\n")
    assert collect.parse_apt_simulation(out) == (2, 1)


def test_apt_simulation_debian_security_label():
    out = "Inst bash (5.2 Debian-Security:12/stable-security [amd64])\n"
    assert collect.parse_apt_simulation(out) == (1, 1)


def test_dnf_check_upgrade_lines_are_counted():
    out = ("Last metadata expiration check: 0:10:00 ago.\n"
           "bash.x86_64    5.2.26-1.fc40    updates\n"
           "openssl.x86_64 3.2.2-1.fc40     updates\n"
           "\n"
           "Obsoleting Packages\n")
    assert collect.parse_dnf_list(out) == 2


def test_newest_mtime_of_missing_folder_is_none(tmp_path):
    assert collect.newest_mtime(str(tmp_path / "missing")) is None


def test_write_atomic_writes_json_with_readable_mode(tmp_path):
    target = tmp_path / "labmon" / "updates.json"
    collect.write_atomic(str(target), {"count": 3, "security": 0})
    assert json.loads(target.read_text()) == {"count": 3, "security": 0}
    assert oct(target.stat().st_mode & 0o777) == "0o644"
    assert list(target.parent.glob(".updates-*")) == []


def test_dnf_cache_follows_xdg_cache_home(monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", "/var/cache/labmon")
    assert collect.dnf_cache() == "/var/cache/labmon/libdnf5"


def test_dnf_cache_falls_back_to_home_cache(monkeypatch):
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", "/home/labmon")
    assert collect.dnf_cache() == "/home/labmon/.cache/libdnf5"


def test_reboot_check_runs_before_the_package_checks(monkeypatch):
    calls = []
    monkeypatch.setattr(collect.os.path, "exists", lambda p: p == "/usr/bin/dnf")
    monkeypatch.setattr(collect, "reboot_status", lambda: calls.append("reboot") or True)
    monkeypatch.setattr(collect, "dnf_status", lambda: calls.append("dnf") or {"count": 0, "security": 0, "lists_at": None})
    status = collect.collect()
    assert calls == ["reboot", "dnf"]
    assert status["reboot_required"] is True
