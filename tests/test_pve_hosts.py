"""Several Proxmox hosts: parsing, VM list with host names, and routing of VM actions. Sample data only (192.0.2.x)."""
import httpx
import pytest

from app import PveHost, parse_pve_hosts
from config_fields import check_pve_hosts
from conftest import pve_settings

LAB_B = PveHost(name="lab-b", host="https://192.0.2.30:8006", node="pve-b", token_id="dash@pve!read", token_secret="sample-b")


def test_parse_skips_bad_entries_and_reads_secret_from_env():
    hosts = parse_pve_hosts(
        "lab-b|https://192.0.2.30:8006|pve-b|dashboard@pve!read,"
        "default|https://192.0.2.31:8006|pve|x@pve!y,"
        "bad name|https://192.0.2.32:8006|pve|x@pve!y,"
        "lab-c|http://192.0.2.33:8006|pve|x@pve!y,"
        "lab-d|https://192.0.2.34:8006|pve",
        {"PVE_TOKEN_SECRET_LAB_B": "sample-secret-b"},
    )
    assert [h.name for h in hosts] == ["lab-b"]
    assert hosts[0].token_secret == "sample-secret-b"
    assert hosts[0].host == "https://192.0.2.30:8006"


def test_config_field_check_rejects_bad_format():
    assert check_pve_hosts("lab-b|https://192.0.2.30:8006|pve-b|dashboard@pve!read")
    with pytest.raises(ValueError):
        check_pve_hosts("lab-b|192.0.2.30|pve-b|x")
    with pytest.raises(ValueError):
        check_pve_hosts("default|https://192.0.2.30:8006|pve|x")


def _transport(vms_by_address):
    """Fake Proxmox. A host whose entry is None fails to connect. Returns the transport and the hosts it was asked."""
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        vms = vms_by_address.get(request.url.host)
        if vms is None:
            raise httpx.ConnectError("sample failure", request=request)
        if request.method == "GET" and request.url.path.endswith("/qemu"):
            return httpx.Response(200, json={"data": vms})
        return httpx.Response(200, json={"data": "UPID:sample"})

    return httpx.MockTransport(handler), asked


def _settings_with_lab_b():
    return pve_settings(extra_pve_hosts=(LAB_B,))


def test_vm_list_marks_host_and_keeps_going_when_a_host_fails(client_factory):
    main_vms = [{"vmid": 111, "name": "main-vm", "status": "running", "cpu": 0.1, "mem": 1, "maxmem": 2, "uptime": 5}]
    transport, _ = _transport({"pve.example.com": main_vms, "192.0.2.30": None})
    client = client_factory(settings=_settings_with_lab_b(), transport=transport)
    rows = client.get("/api/vms").json()
    assert [r["host"] for r in rows] == ["default"]
    errors = client.get("/api/vms/host-errors").json()["errors"]
    assert [e["host"] for e in errors] == ["lab-b"]


def test_vm_list_shows_extra_host_rows(client_factory):
    transport, _ = _transport({"pve.example.com": [], "192.0.2.30": [
        {"vmid": 111, "name": "lab-vm", "status": "stopped", "cpu": 0, "mem": 0, "maxmem": 1, "uptime": 0}]})
    client = client_factory(settings=_settings_with_lab_b(), transport=transport)
    rows = client.get("/api/vms").json()
    assert [(r["host"], r["vmid"]) for r in rows] == [("lab-b", 111)]


def test_vm_action_goes_to_named_host_and_unknown_host_is_404(client_factory):
    transport, asked = _transport({"pve.example.com": [], "192.0.2.30": []})
    client = client_factory(settings=_settings_with_lab_b(), transport=transport)
    assert client.post("/api/vms/111/start?host=nope").status_code == 404
    assert client.post("/api/vms/111/start?host=lab-b").status_code == 200
    assert asked[-1] == "192.0.2.30"
    assert client.post("/api/vms/111/start").status_code == 200
    assert asked[-1] == "pve.example.com"


def test_per_host_token_is_write_only_and_used_for_that_host(tmp_path, monkeypatch):
    monkeypatch.setenv("PVE_EXTRA_HOSTS", "lab-b|https://192.0.2.30:8006|pve|dashboard@pve!lab")
    from app import create_app
    from conftest import fake_ssh, PODMAN_OK, admin_client
    import secrets_store
    seen_auth = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "192.0.2.30":
            seen_auth.append(request.headers.get("authorization", ""))
        if request.method == "GET" and request.url.path.endswith("/qemu"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": "UPID:sample"})

    app = create_app(_settings_with_lab_b(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
                     pve_transport=httpx.MockTransport(handler), bookmarks_file=tmp_path / "b.json",
                     people_file=tmp_path / "p.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    client = admin_client(tmp_path / "p.json", app)
    key = "PVE_TOKEN_SECRET:lab-b"
    new_secret = "sample-host-token-0192-0000-0000-000003"
    listing = client.get("/api/config/secrets").json()
    item = next(i for i in listing["items"] if i["key"] == key)
    assert item["set"] is True and item["source"] == ".env"
    assert client.put(f"/api/config/secrets/{key}", json={"value": new_secret}).status_code == 200
    text = client.get("/api/config/secrets").text
    assert new_secret not in text
    client.post("/api/vms/111/start?host=lab-b")
    assert seen_auth and seen_auth[-1].endswith(new_secret)
    # Stored value comes back at startup under the .env name
    # The token is used only for the host's address, so the host entry comes with it.
    env = {"PVE_EXTRA_HOSTS": "lab-b|https://192.0.2.30:8006|pve|dashboard@pve!lab"}
    secrets_store.apply_secrets(env, tmp_path / "secrets.db")
    assert env == {"PVE_EXTRA_HOSTS": "lab-b|https://192.0.2.30:8006|pve|dashboard@pve!lab",
                   "PVE_TOKEN_SECRET_LAB_B": new_secret}
    assert client.delete(f"/api/config/secrets/{key}").status_code == 200
    assert client.put("/api/config/secrets/PVE_TOKEN_SECRET:nope", json={"value": new_secret}).status_code == 404


def test_host_status_names_extra_hosts_before_and_after_the_check(client_factory):
    transport, _ = _transport({"pve.example.com": [], "192.0.2.30": None})
    client = client_factory(settings=_settings_with_lab_b(), transport=transport)
    before = client.get("/api/vms/host-errors").json()
    assert before == {"hosts": ["lab-b"], "checked": False, "errors": [], "lxc_errors": []}
    client.get("/api/vms")
    after = client.get("/api/vms/host-errors").json()
    assert after["hosts"] == ["lab-b"] and after["checked"] is True
    assert [e["host"] for e in after["errors"]] == ["lab-b"]
