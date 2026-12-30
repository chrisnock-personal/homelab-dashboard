import json

import httpx
import pytest

import app as app_module
from app import Settings, SshError, create_app, load_settings, parse_podman_hosts, validate_container_name
from conftest import HOSTS, NODE, PODMAN_OK, fake_ssh, make_pve_transport, pve_settings


# ---------- Proxmox reads: normal ----------

def test_host_status_normal(client_factory):
    body = client_factory().get("/api/host").json()
    assert body["node"] == NODE and body["cpu"] == 2.5 and body["mem_total"] == 30.0
    assert body["disk_used"] == 23.5 and body["uptime"] == 179000


def test_vms_are_sorted_and_normalised(client_factory):
    vms = client_factory().get("/api/vms").json()
    assert [v["vmid"] for v in vms] == [101, 111]
    assert vms[1]["name"] == "vm_example_c" and vms[1]["maxmem"] == 8.0


def test_disks_lists_every_disk_returned(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sda", "model": "M1", "type": "ssd", "size": 1000204886016, "used": "LVM", "health": "PASSED", "wearout": 97},
        {"devpath": "/dev/sdb", "model": "M2", "type": "hdd", "size": 4000787030016, "used": "ext4", "health": "PASSED"},
        {"devpath": "/dev/sdc", "model": "M3", "type": "usb", "size": 8001563222016},
    ]
    items = client_factory().get("/api/disks").json()["items"]
    assert [d["device"] for d in items] == ["/dev/sda", "/dev/sdb", "/dev/sdc"]
    assert items[0]["size_gb"] == 931.5 and items[0]["wear"] == 97


# ---------- disks: empty and missing fields ----------

def test_disks_empty_list(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = []
    assert client_factory().get("/api/disks").json()["items"] == []


def test_disks_missing_fields_are_none_not_invented(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = [{"devpath": "/dev/sdz"}]
    item = client_factory().get("/api/disks").json()["items"][0]
    item = {k: v for k, v in item.items() if k not in ("host", "host_name")}  # the host tags are added in #356
    assert item == {"device": "/dev/sdz", "model": None, "type": None, "size_gb": None,
                    "used": None, "main_use": None, "boot_partitions": [],
                    "health": None, "wear": None, "serial": None}


def test_disk_wear_bool_is_not_treated_as_a_number(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = [{"devpath": "/dev/sda", "wearout": True}]
    assert client_factory().get("/api/disks").json()["items"][0]["wear"] is None


# ---------- storage: empty message names the permission ----------

def test_storage_normal(client_factory):
    item = client_factory().get("/api/storage").json()["items"][0]
    assert item["storage"] == "local" and item["used_pct"] == 25.0 and item["total_gb"] == 93.9
    assert item["active"] is True


def test_storage_empty_names_datastore_audit(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/storage"] = []
    body = client_factory().get("/api/storage").json()
    assert body["items"] == []
    assert "Datastore.Audit" in body["message"] and "/storage" in body["message"]


def test_storage_missing_size_fields(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/storage"] = [{"storage": "nas"}]
    item = client_factory().get("/api/storage").json()["items"][0]
    assert item["used_pct"] is None and item["total_gb"] is None


# ---------- failures: 403, timeout, unreachable, not configured ----------

def test_403_names_the_permission_for_disks(client_factory):
    transport = make_pve_transport({}, status_overrides={"/disks/list": 403})
    r = client_factory(transport=transport).get("/api/disks")
    assert r.status_code == 403 and "Sys.Audit" in r.json()["detail"]


def test_403_on_storage_names_datastore_audit(client_factory):
    transport = make_pve_transport({}, status_overrides={"/storage": 403})
    r = client_factory(transport=transport).get("/api/storage")
    assert r.status_code == 403 and "Datastore.Audit" in r.json()["detail"]


def test_timeout_from_proxmox_is_504(client_factory):
    transport = make_pve_transport({}, raise_for=lambda p: p.endswith("/qemu"))
    r = client_factory(transport=transport).get("/api/vms")
    assert r.status_code == 504 and "in time" in r.json()["detail"]


def test_proxmox_down_is_502_and_does_not_leak_details(client_factory):
    def boom(request):
        raise httpx.ConnectError("refused to 192.0.2.5", request=request)
    r = client_factory(transport=httpx.MockTransport(boom)).get("/api/host")
    assert r.status_code == 502 and "192.0.2.5" not in r.text


def test_proxmox_not_configured_is_503(client_factory):
    r = client_factory(settings=pve_settings(pve_token_secret="")).get("/api/host")
    assert r.status_code == 503


def test_token_header_format(pve_routes, client_factory):
    seen = []
    client_factory(transport=make_pve_transport(pve_routes, record=seen)).get("/api/host")
    assert seen[0][2] == "PVEAPIToken=dashboard@pve!test=secret-for-tests"


# ---------- VM actions ----------

@pytest.mark.parametrize("action", ["start", "stop", "shutdown", "reboot"])
def test_vm_actions_post_to_the_right_path(action, pve_routes, client_factory):
    seen = []
    c = client_factory(transport=make_pve_transport(pve_routes, record=seen))
    r = c.post(f"/api/vms/111/{action}")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert seen[-1][0] == "POST" and seen[-1][1].endswith(f"/nodes/{NODE}/qemu/111/status/{action}")


def test_vm_action_rejects_unknown_action(client_factory):
    assert client_factory().post("/api/vms/111/destroy").status_code == 422


def test_vm_action_forbidden_names_power_permission(client_factory):
    transport = make_pve_transport({}, status_overrides={"/status/start": 403})
    r = client_factory(transport=transport).post("/api/vms/111/start")
    assert r.status_code == 403 and "VM.PowerMgmt" in r.json()["detail"]


# ---------- containers: normal, empty, one host down, parallel ----------

def test_containers_normal_two_hosts(client_factory):
    hosts = client_factory().get("/api/containers").json()["hosts"]
    assert sorted(h["host"] for h in hosts) == sorted(HOSTS)
    a = next(h for h in hosts if h["host"] == "container-host-a")
    assert a["ok"] is True and a["host_ip"] == "192.0.2.10"
    app_example_d = next(c for c in a["containers"] if c["name"] == "app_example_d")
    assert app_example_d["cpu"] is None and app_example_d["mem_usage"] == "9MB / 8GB"
    assert app_example_d["ports"] == [{"host_port": 11434, "container_port": 11434, "protocol": "tcp"}]
    stopped = next(c for c in a["containers"] if c["name"] == "app_example_c")
    assert stopped["status"] == "exited"  # stopped containers stay visible


def test_containers_no_hosts_configured(client_factory):
    body = client_factory(settings=pve_settings(podman_hosts={})).get("/api/containers").json()
    assert body["hosts"] == []


def test_containers_empty_output_is_ok_with_no_containers(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": "[]\n---STATS---\n[]", "deploy@192.0.2.11": "[]\n---STATS---\n[]"})
    hosts = client_factory(ssh=ssh).get("/api/containers").json()["hosts"]
    assert all(h["ok"] and h["containers"] == [] for h in hosts)


def test_containers_missing_fields_do_not_crash(client_factory):
    raw = json.dumps([{"Names": ["bare"], "Ports": "0.0.0.0:80->80/tcp"}])
    ssh = fake_ssh({"deploy@192.0.2.10": raw, "deploy@192.0.2.11": "[]"})
    host = next(h for h in client_factory(ssh=ssh).get("/api/containers").json()["hosts"] if h["host"] == "container-host-a")
    c = host["containers"][0]
    assert host["ok"] and c["name"] == "bare" and c["ports"] == [] and c["cpu"] == 0.0 and c["status"] == "unknown"


def test_one_host_down_does_not_blank_the_other(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": SshError("connection refused")})
    hosts = {h["host"]: h for h in client_factory(ssh=ssh).get("/api/containers").json()["hosts"]}
    assert hosts["container-host-a"]["ok"] is True and len(hosts["container-host-a"]["containers"]) == 2
    assert hosts["container-host-b"]["ok"] is False and hosts["container-host-b"]["error"] == "connection refused"


def test_slow_host_times_out_while_the_other_answers(monkeypatch, client_factory):
    import threading
    import time
    monkeypatch.setattr(app_module, "HOST_QUERY_TIMEOUT", 0.2)
    # The slow host waits on this event, not on a fixed sleep, so the test does not race the timeout on a busy machine.
    release = threading.Event()

    def ssh(target, command, timeout, merge_stderr=False):
        if target == "deploy@192.0.2.11":
            release.wait(timeout=30)
        return PODMAN_OK

    try:
        started = time.monotonic()
        body = client_factory(ssh=ssh).get("/api/containers").json()
        elapsed = time.monotonic() - started
    finally:
        release.set()
    hosts = {h["host"]: h for h in body["hosts"]}
    assert hosts["container-host-a"]["ok"] is True
    assert hosts["container-host-b"]["ok"] is False and hosts["container-host-b"]["error"].startswith("The host did not answer in time. ")
    # The answer comes after the short wait (0.2 s + 1 s grace), far short of the 30 s the slow host is held for.
    assert elapsed < 10, "a slow host must not stall the whole response"


def test_container_query_error_is_isolated_to_its_host(monkeypatch, client_factory):
    def ssh(target, command, timeout, merge_stderr=False):
        if target == "deploy@192.0.2.11":
            raise RuntimeError("unexpected")
        return PODMAN_OK
    hosts = {h["host"]: h for h in client_factory(ssh=ssh).get("/api/containers").json()["hosts"]}
    assert hosts["container-host-a"]["ok"] is True
    assert hosts["container-host-b"]["error"] == "Something unexpected went wrong. The server log has the details"


def test_html_in_names_is_returned_as_plain_data(client_factory):
    evil = "<img src=x onerror=alert(1)>"
    raw = json.dumps([{"Names": [evil], "Image": "<b>x</b>", "State": "running"}])
    ssh = fake_ssh({"deploy@192.0.2.10": raw + "\n---STATS---\n[]", "deploy@192.0.2.11": "[]"})
    host = next(h for h in client_factory(ssh=ssh).get("/api/containers").json()["hosts"] if h["host"] == "container-host-a")
    assert host["containers"][0]["name"] == evil  # the page must escape it; see test_frontend_safety.py


# ---------- container names and actions ----------

@pytest.mark.parametrize("name", ["app_example_d", "a-b_c.d", "9lives", "x"])
def test_valid_container_names(name):
    validate_container_name(name)


@pytest.mark.parametrize("name", ["-rf", "--all", ".hidden", "_x", "a b", "a;rm -rf /", "a$(id)", "../etc", "", "x" * 129, "naïve", "a\nb"])
def test_bad_container_names_are_rejected(name):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        validate_container_name(name)
    assert exc.value.status_code == 400


def test_action_with_option_like_name_is_400_and_never_reaches_ssh(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": ""})
    r = client_factory(ssh=ssh).post("/api/containers/container-host-a/-rf/start")
    assert r.status_code == 400 and ssh.calls == []


def test_logs_with_bad_name_is_400(client_factory):
    assert client_factory().get("/api/containers/container-host-a/-x/logs").status_code == 400


def test_unknown_host_is_404(client_factory):
    assert client_factory().post("/api/containers/nope/app_example_d/start").status_code == 404


def test_container_action_runs_and_reports_ssh_error(client_factory):
    ok = fake_ssh({"deploy@192.0.2.10": "app_example_d\n"})
    r = client_factory(ssh=ok).post("/api/containers/container-host-a/app_example_d/restart")
    assert r.status_code == 200 and ok.calls[-1][1] == "podman restart app_example_d"

    failing = fake_ssh({"deploy@192.0.2.10": SshError("Error: no container with name or ID")})
    r = client_factory(ssh=failing).post("/api/containers/container-host-a/app_example_d/stop")
    assert r.status_code == 500 and "no container" in r.json()["detail"]


def test_logs_return_text_and_clamp_tail(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": "line one\nline two\n"})
    r = client_factory(ssh=ssh).get("/api/containers/container-host-a/app_example_d/logs?tail=50")
    assert r.status_code == 200 and r.json()["logs"].startswith("line one")
    assert ssh.calls[-1][1] == "podman logs --tail 50 --timestamps app_example_d"
    assert client_factory().get("/api/containers/container-host-a/app_example_d/logs?tail=5000").status_code == 422


def test_logs_timeout_is_504(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": SshError("no answer within 15 s", timed_out=True)})
    assert client_factory(ssh=ssh).get("/api/containers/container-host-a/app_example_d/logs").status_code == 504


# ---------- settings and config paths ----------

def test_parse_podman_hosts_skips_bad_entries():
    got = parse_podman_hosts("a:deploy@192.0.2.10, bad, c:x;rm, -d:deploy@192.0.2.12, e:192.0.2.13")
    assert got == {"a": "deploy@192.0.2.10", "e": "192.0.2.13"}


def test_load_settings_defaults_verify_ssl_on_and_trims():
    s = load_settings({"PVE_HOST": "https://pve.example.com:8006/", "PVE_TOKEN_ID": "t", "PVE_TOKEN_SECRET": "s"})
    assert s.pve_host == "https://pve.example.com:8006" and s.pve_verify_ssl is True and s.pve_configured


def test_env_file_next_to_app_is_read_when_no_environ_given(tmp_path, monkeypatch):
    env = tmp_path / "custom.env"
    env.write_text("# comment\nPVE_HOST=https://pve.example.com:8006\nPVE_NODE=pve-node\nPVE_TOKEN_ID=t\nPVE_TOKEN_SECRET=s\nPVE_VERIFY_SSL=false\n")
    monkeypatch.setenv("HOMELAB_ENV_FILE", str(env))
    monkeypatch.delenv("PVE_HOST", raising=False)
    s = load_settings()
    assert s.pve_node == "pve-node" and s.pve_verify_ssl is False


def test_static_page_served_from_repo_folder(client_factory):
    r = client_factory().get("/")
    assert r.status_code == 200 and "Homelab" in r.text and r.headers["content-type"].startswith("text/html")


def test_each_vm_links_to_its_own_proxmox_page_and_containers_get_no_link(client_factory):
    rows = client_factory().get("/api/vms").json()
    vm = next(r for r in rows if r["vmid"] == 111)
    assert vm["console"] == "https://pve.example.com:8006/?console=kvm&novnc=1&vmid=111&node=pve-node"
    assert all("console" not in r for r in rows if r.get("type") != "vm")


# ---------- disks: main use from partitions (#318) ----------

def test_disk_main_use_is_the_largest_non_boot_partition(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sda", "type": "ssd", "used": "partitions", "size": 512110190592},
        {"type": "partition", "parent": "/dev/sda", "size": 1031168, "used": "BIOS boot"},
        {"type": "partition", "parent": "/dev/sda", "size": 1073741824, "used": "EFI"},
        {"type": "partition", "parent": "/dev/sda", "size": 511035383296, "used": "LVM"},
    ]
    items = client_factory().get("/api/disks").json()["items"]
    assert len(items) == 1, "partition entries must not be listed as disks"
    assert items[0]["main_use"] == "LVM"
    assert items[0]["boot_partitions"] == ["BIOS boot", "EFI"]


def test_disk_without_partitions_keeps_its_own_label(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sdb", "type": "unknown", "used": "ext4", "size": 500107862016},
    ]
    item = client_factory().get("/api/disks").json()["items"][0]
    assert item["main_use"] == "ext4"
    assert item["boot_partitions"] == []


def test_disk_with_only_boot_partitions_reports_the_disk_label(pve_routes, client_factory):
    pve_routes[f"/api2/json/nodes/{NODE}/disks/list"] = [
        {"devpath": "/dev/sdc", "type": "ssd", "used": "partitions"},
        {"type": "partition", "parent": "/dev/sdc", "size": 1031168, "used": "BIOS boot"},
    ]
    item = client_factory().get("/api/disks").json()["items"][0]
    assert item["main_use"] == "partitions"
    assert item["boot_partitions"] == ["BIOS boot"]
