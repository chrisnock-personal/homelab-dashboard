"""VM memory (issue #10): a VM's own MemTotal - MemAvailable is used when it can be read; the Proxmox
figure (which includes file cache) is labelled and never warns on its own. Fake SSH and fake Proxmox only."""
import pytest

import app as app_module
from app import SshError, load_settings, parse_meminfo, parse_vm_memory_hosts
from conftest import HOSTS, NODE, fake_ssh, pve_settings

GIB_KB = 1024 * 1024
HOST_A = "container-host-a"
TARGET_A = HOSTS[HOST_A]


def meminfo(total_gb, avail_gb):
    return (f"MemTotal: {int(total_gb * GIB_KB)} kB\nMemFree: 1000 kB\n"
            f"MemAvailable: {int(avail_gb * GIB_KB)} kB\nBuffers: 1 kB\n")


def vm_by_id(client, vmid):
    return next(v for v in client.get("/api/vms").json() if v["vmid"] == vmid)


# ---------- the parser ----------

def test_parse_meminfo_uses_total_minus_available():
    used, total = parse_meminfo(meminfo(8, 6))
    assert round(used / 1024**3, 2) == 2.0 and round(total / 1024**3, 2) == 8.0


def test_parse_meminfo_lots_of_cache_is_not_counted_as_used():
    # Cached pages are reclaimable, so MemAvailable is high even when Cached is large.
    text = meminfo(8, 7.5) + "Cached: 6291456 kB\n"
    used, _ = parse_meminfo(text)
    assert used / 1024**3 < 1


def test_parse_meminfo_missing_lines_is_none():
    assert parse_meminfo("MemTotal: 1000 kB\n") is None
    assert parse_meminfo("") is None
    assert parse_meminfo(None) is None


# ---------- settings: explicit link, checked against PODMAN_HOSTS ----------

def test_vm_memory_hosts_only_accepts_known_hosts_and_numeric_ids():
    links = parse_vm_memory_hosts("111:container-host-a, 101:nope, x:container-host-b, 112", HOSTS)
    assert links == {111: HOST_A}


def test_load_settings_reads_vm_memory_hosts():
    s = load_settings({"PODMAN_HOSTS": f"{HOST_A}:{TARGET_A}", "VM_MEMORY_HOSTS": f"111:{HOST_A}"})
    assert s.vm_memory_hosts == {111: HOST_A}


# ---------- reads: plenty of cache, low memory, unknown ----------

def test_lots_of_cache_but_plenty_available_is_guest_and_not_full(client_factory):
    ssh = fake_ssh({TARGET_A: meminfo(8, 6)})
    client = client_factory(settings=pve_settings(vm_memory_hosts={111: HOST_A}), ssh=ssh)
    vm = vm_by_id(client, 111)
    assert vm["mem_source"] == "guest" and vm["mem_stale"] is False
    assert vm["mem"] == 2.0 and vm["maxmem"] == 8.0  # 25%, not the Proxmox 100%


def test_really_low_memory_is_reported_from_the_vm(client_factory):
    ssh = fake_ssh({TARGET_A: meminfo(8, 0.5)})
    client = client_factory(settings=pve_settings(vm_memory_hosts={111: HOST_A}), ssh=ssh)
    vm = vm_by_id(client, 111)
    assert vm["mem_source"] == "guest" and vm["mem"] == 7.5 and vm["maxmem"] == 8.0


def test_unlinked_vm_is_labelled_proxmox_and_keeps_the_proxmox_figure(client_factory):
    ssh = fake_ssh({TARGET_A: meminfo(8, 6)})
    client = client_factory(settings=pve_settings(vm_memory_hosts={}), ssh=ssh)
    vm = vm_by_id(client, 111)
    assert vm["mem_source"] == "proxmox" and vm["mem_stale"] is False
    assert vm["mem"] == 8.04 and vm["maxmem"] == 8.0
    assert ssh.calls == []  # nothing is read over SSH for an unlinked VM


def test_stopped_linked_vm_is_not_read(client_factory):
    ssh = fake_ssh({TARGET_A: meminfo(8, 6)})
    client = client_factory(settings=pve_settings(vm_memory_hosts={101: HOST_A}), ssh=ssh)
    vm = vm_by_id(client, 101)
    assert vm["status"] == "stopped" and vm["mem_source"] == "proxmox"
    assert ssh.calls == []


# ---------- failed reads: never break the list, and an old reading is marked old ----------

def test_failed_read_with_no_earlier_reading_falls_back_to_proxmox(client_factory):
    ssh = fake_ssh({TARGET_A: SshError("connection refused")})
    client = client_factory(settings=pve_settings(vm_memory_hosts={111: HOST_A}), ssh=ssh)
    body = client.get("/api/vms").json()
    assert [v["vmid"] for v in body] == [101, 111]  # the list is still there
    assert vm_by_id(client, 111)["mem_source"] == "proxmox"


def test_failed_read_after_a_good_one_keeps_the_reading_marked_old(client_factory):
    outputs = {TARGET_A: meminfo(8, 6)}
    ssh = fake_ssh(outputs)
    client = client_factory(settings=pve_settings(vm_memory_hosts={111: HOST_A}), ssh=ssh)
    assert vm_by_id(client, 111)["mem_source"] == "guest"
    outputs[TARGET_A] = SshError("timed out")
    vm = vm_by_id(client, 111)
    assert vm["mem_source"] == "guest" and vm["mem_stale"] is True and vm["mem"] == 2.0
    assert vm["mem_age"] is not None and vm["mem_age"] >= 0


def test_an_old_saved_reading_is_dropped_not_shown(client_factory, monkeypatch):
    outputs = {TARGET_A: meminfo(8, 6)}
    client = client_factory(settings=pve_settings(vm_memory_hosts={111: HOST_A}), ssh=fake_ssh(outputs))
    assert vm_by_id(client, 111)["mem_source"] == "guest"
    outputs[TARGET_A] = SshError("timed out")
    monkeypatch.setattr(app_module, "VM_MEM_MAX_AGE", -1)
    vm = vm_by_id(client, 111)
    assert vm["mem_source"] == "proxmox"


def test_unparseable_meminfo_is_a_failed_read(client_factory):
    ssh = fake_ssh({TARGET_A: "garbage output\n"})
    client = client_factory(settings=pve_settings(vm_memory_hosts={111: HOST_A}), ssh=ssh)
    assert vm_by_id(client, 111)["mem_source"] == "proxmox"


# ---------- the page: only a reading from inside the VM can warn ----------

def test_page_warns_on_guest_readings_only():
    from pathlib import Path
    page = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
    assert 'vm.mem_source !== "guest"' in page
    assert 'fromVm && memP >= WARN_PCT' in page
    assert "includes cache" in page
