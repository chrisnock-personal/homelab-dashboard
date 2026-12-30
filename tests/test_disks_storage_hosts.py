"""Physical disks, SMART and storage for every Proxmox host (#356), and VM counts for VM Hosts from Proxmox's list
only (#356). Sample data only: placeholder addresses (192.0.2.x) and generic device and pool names."""
import httpx

from conftest import NODE, pve_settings
from app import PveHost

SECOND = PveHost(name="lab-b", host="https://192.0.2.30:8006", node="pve-b", token_id="dash@pve!read", token_secret="sample-b")


def disk(devpath, model="EXAMPLE SSD 1000"):
    return {"devpath": devpath, "model": model, "type": "ssd", "size": 1000204886016, "health": "PASSED", "wearout": 90}


def routes(disks, pools, vms=(), status=None):
    """Sample Proxmox answers for one host. Keys are the end of the request path."""
    return {
        "/disks/list": disks,
        "/disks/smart": {"type": "sata", "health": "PASSED", "attributes": [
            {"id": 194, "name": "Temperature_Celsius", "raw": "38 (Min/Max 20/50)"},
            {"id": 9, "name": "Power_On_Hours", "raw": "100"}]},
        "/storage": pools,
        "/qemu": list(vms),
        "/status": status or {"cpu": 0.01, "uptime": 10, "memory": {"used": 1024**3, "total": 4 * 1024**3},
                              "rootfs": {"used": 2 * 1024**3, "total": 10 * 1024**3}},
        "/rrddata": [],
    }


def transport(hosts):
    """Fake Proxmox by address. A host whose entry is None cannot be reached."""
    def handler(request: httpx.Request) -> httpx.Response:
        table = hosts.get(request.url.host)
        if table is None:
            raise httpx.ConnectError("sample failure", request=request)
        for suffix, data in table.items():
            if request.url.path.endswith(suffix):
                return httpx.Response(200, json={"data": data})
        return httpx.Response(404, text="no sample route")
    return httpx.MockTransport(handler)


def no_ssh(*args, **kwargs):
    raise AssertionError("VM Hosts counts must not read the guests over SSH")


POOLS_MAIN = [{"storage": "local", "type": "dir", "content": "iso", "active": 1, "shared": 0,
               "total": 100 * 1024**3, "used": 50 * 1024**3},
              {"storage": "shared-nfs", "type": "nfs", "content": "images", "active": 1, "shared": 1,
               "total": 400 * 1024**3, "used": 360 * 1024**3}]
POOLS_SECOND = [{"storage": "local", "type": "dir", "content": "backup", "active": 1, "shared": 0,
                 "total": 200 * 1024**3, "used": 20 * 1024**3},
                {"storage": "shared-nfs", "type": "nfs", "content": "images", "active": 1, "shared": 1,
                 "total": 400 * 1024**3, "used": 360 * 1024**3}]


def two_hosts():
    return {"pve.example.com": routes([disk("/dev/sda"), disk("/dev/sdb")], POOLS_MAIN,
                                       vms=[{"vmid": 1, "name": "a", "status": "running"}, {"vmid": 2, "name": "b", "status": "stopped"}]),
            "192.0.2.30": routes([disk("/dev/sda", "EXAMPLE HDD 4000")], POOLS_SECOND,
                                 vms=[{"vmid": 7, "name": "c", "status": "running"}])}


def settings_two():
    return pve_settings(extra_pve_hosts=(SECOND,))


def test_disks_cover_both_hosts_with_the_same_device_name_kept_apart(client_factory):
    client = client_factory(settings=settings_two(), transport=transport(two_hosts()))
    body = client.get("/api/disks").json()
    assert [(d["host"], d["device"]) for d in body["items"]] == [("default", "/dev/sda"), ("default", "/dev/sdb"), ("lab-b", "/dev/sda")]
    assert {d["host_name"] for d in body["items"]} == {NODE, "lab-b"}
    assert [h["ok"] for h in body["hosts"]] == [True, True]


def test_an_unreachable_host_says_why_and_the_other_host_still_shows(client_factory):
    hosts = two_hosts()
    hosts["192.0.2.30"] = None
    client = client_factory(settings=settings_two(), transport=transport(hosts))
    body = client.get("/api/disks").json()
    assert [d["host"] for d in body["items"]] == ["default", "default"]
    failed = [h for h in body["hosts"] if h["key"] == "lab-b"][0]
    assert failed["ok"] is False and failed["error"]


def test_smart_is_read_for_each_host_under_its_own_key(client_factory):
    client = client_factory(settings=settings_two(), transport=transport(two_hosts()))
    items = client.get("/api/disks/smart").json()["items"]
    assert [(i["host"], i["device"]) for i in items] == [("default", "/dev/sda"), ("default", "/dev/sdb"), ("lab-b", "/dev/sda")]
    assert all(i["temperature_c"] == 38 for i in items)


def test_storage_marks_the_shared_pool_and_lists_each_host(client_factory):
    client = client_factory(settings=settings_two(), transport=transport(two_hosts()))
    body = client.get("/api/storage").json()
    assert [(s["host"], s["storage"], s["shared"]) for s in body["items"]] == [
        ("default", "local", False), ("default", "shared-nfs", True),
        ("lab-b", "local", False), ("lab-b", "shared-nfs", True)]
    assert body["message"] is None


def test_storage_host_failure_keeps_the_other_host(client_factory):
    hosts = two_hosts()
    hosts["192.0.2.30"] = None
    client = client_factory(settings=settings_two(), transport=transport(hosts))
    body = client.get("/api/storage").json()
    assert {s["host"] for s in body["items"]} == {"default"}
    assert [h["ok"] for h in body["hosts"]] == [True, False]


def test_single_host_keeps_one_entry_with_the_default_key(client_factory):
    client = client_factory(transport=transport({"pve.example.com": routes([disk("/dev/sda")], POOLS_MAIN)}))
    body = client.get("/api/storage").json()
    assert len(body["hosts"]) == 1 and body["hosts"][0]["key"] == "default"
    assert {s["host"] for s in body["items"]} == {"default"}


def test_vm_hosts_counts_come_from_proxmox_list_without_ssh(client_factory):
    client = client_factory(settings=settings_two(), transport=transport(two_hosts()), ssh=no_ssh)
    rows = client.get("/api/hosts").json()["hosts"]
    assert [(r["key"], r["vms_running"], r["vms_total"]) for r in rows] == [("default", 1, 2), ("lab-b", 1, 1)]
    assert all(r["ok"] for r in rows)


def test_vm_hosts_count_stays_unknown_when_only_the_list_fails(client_factory):
    hosts = two_hosts()
    del hosts["192.0.2.30"]["/qemu"]
    client = client_factory(settings=settings_two(), transport=transport(hosts), ssh=no_ssh)
    second = [r for r in client.get("/api/hosts").json()["hosts"] if r["key"] == "lab-b"][0]
    assert second["ok"] is True
    assert second["vms_running"] is None and second["vms_total"] is None
