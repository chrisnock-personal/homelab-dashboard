"""LXC containers beside the VMs, read only. Sample data only."""
from fastapi.testclient import TestClient

from app import create_app
from conftest import NODE, SITE, sign_in_admin, healthy_routes, make_pve_transport, pve_settings

LXC = f"/api2/json/nodes/{NODE}/lxc"
PERMS = "/api2/json/access/permissions"
SAMPLE = [
    {"vmid": "205", "name": "sample-web", "status": "running", "cpu": 0.02, "mem": 2**29, "maxmem": 2**30,
     "disk": 2**30, "maxdisk": 2**33, "uptime": 100},
    {"vmid": 104, "name": "sample-old", "status": "stopped", "maxmem": 2**30},
    {"vmid": 900, "name": "sample-template", "status": "stopped", "template": 1},
]


def client(tmp_path, routes, **kwargs):
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes, **kwargs),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    return sign_in_admin(TestClient(app, base_url=SITE))


def routes(lxc, perms=None):
    found = healthy_routes()
    found[LXC] = lxc
    found[PERMS] = perms if perms is not None else {"/vms": {"VM.Audit": 1}}
    return found


def test_lxc_listed_with_vms_without_templates(tmp_path):
    web = client(tmp_path, routes(SAMPLE))
    rows = web.get("/api/vms").json()
    assert [r["vmid"] for r in rows] == sorted(r["vmid"] for r in rows)
    lxc = {r["vmid"]: r for r in rows if r["type"] == "lxc"}
    assert set(lxc) == {104, 205} and lxc[205]["maxdisk"] == 8.0
    assert any(r["type"] == "vm" for r in rows)
    assert web.get("/api/vms/host-errors").json()["lxc_errors"] == []


def test_no_containers_with_permission_says_nothing(tmp_path):
    web = client(tmp_path, routes([]))
    web.get("/api/vms")
    assert web.get("/api/vms/host-errors").json()["lxc_errors"] == []


def test_empty_list_without_permission_is_not_checked(tmp_path):
    web = client(tmp_path, routes([], perms={"/vms": {}}))
    web.get("/api/vms")
    [error] = web.get("/api/vms/host-errors").json()["lxc_errors"]
    assert "VM.Audit" in error["detail"]


def test_refused_lxc_keeps_the_vm_list(tmp_path):
    web = client(tmp_path, routes(SAMPLE), status_overrides={"/lxc": 403})
    assert web.get("/api/vms").json()
    assert web.get("/api/vms/host-errors").json()["lxc_errors"]


def test_backups_cover_lxc_and_actions_never_reach_a_container(tmp_path):
    record = []
    found = routes(SAMPLE)
    found[f"/api2/json/nodes/{NODE}/tasks"] = []
    web = client(tmp_path, found, record=record)
    assert {104, 205} <= {row["vmid"] for row in web.get("/api/backups").json()["items"]}
    web.post("/api/vms/205/start", headers={"Origin": SITE})
    assert not [path for method, path, _ in record if method == "POST" and "/lxc" in path]


def test_history_of_a_container_reads_lxc(tmp_path):
    record = []
    web = client(tmp_path, routes(SAMPLE), record=record)
    web.get("/api/history/vms/205?type=lxc")
    assert any("/lxc/205/rrddata" in path for _, path, _ in record)
