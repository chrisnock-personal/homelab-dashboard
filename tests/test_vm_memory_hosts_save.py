"""#208: a VM memory link is refused on save when its host name is not a Container host, so a saved link is a used link.
Offline only: example addresses (192.0.2.x), temporary files, no real .env or config.db."""
import config_fields
from test_config_settings import app_for
from conftest import admin_client


def test_unknown_host_names_are_listed():
    assert config_fields.vm_memory_unknown_hosts("101:boxx,102:box1", {"box1"}) == [("101", "boxx")]
    assert config_fields.vm_memory_unknown_hosts("101:box1", {"box1"}) == []


def test_save_refuses_a_host_name_that_is_not_a_container_host(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    client = admin_client(tmp_path / "p.json", app_for(tmp_path))
    assert client.put("/api/config/settings/PODMAN_HOSTS", json={"value": "box1:deploy@192.0.2.11"}).status_code == 200

    refused = client.put("/api/config/settings/VM_MEMORY_HOSTS", json={"value": "101:boxx"})
    assert refused.status_code == 400
    assert "VM 101 names boxx" in refused.json()["detail"]
    items = {i["key"]: i for i in client.get("/api/config/settings").json()["items"]}
    assert items["VM_MEMORY_HOSTS"]["value"] != "101:boxx"

    saved = client.put("/api/config/settings/VM_MEMORY_HOSTS", json={"value": "101:box1"})
    assert saved.status_code == 200 and saved.json()["item"]["value"] == "101:box1"


def test_empty_value_still_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    client = admin_client(tmp_path / "p.json", app_for(tmp_path))
    assert client.put("/api/config/settings/VM_MEMORY_HOSTS", json={"value": ""}).status_code == 200


def _linked_client(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    client = admin_client(tmp_path / "p.json", app_for(tmp_path))
    assert client.put("/api/config/settings/PODMAN_HOSTS", json={"value": "box1:deploy@192.0.2.11"}).status_code == 200
    assert client.put("/api/config/settings/VM_MEMORY_HOSTS", json={"value": "101:box1"}).status_code == 200
    return client


def _stored(client, key):
    return next(i["value"] for i in client.get("/api/config/settings").json()["items"] if i["key"] == key)


def test_removing_a_host_that_vm_memory_uses_is_refused(tmp_path, monkeypatch):
    client = _linked_client(tmp_path, monkeypatch)
    refused = client.put("/api/config/settings/PODMAN_HOSTS", json={"value": ""})
    assert refused.status_code == 400
    assert "VM 101 still uses box1" in refused.json()["detail"]
    assert _stored(client, "PODMAN_HOSTS") == "box1:deploy@192.0.2.11"


def test_renaming_a_host_that_vm_memory_uses_is_refused(tmp_path, monkeypatch):
    client = _linked_client(tmp_path, monkeypatch)
    refused = client.put("/api/config/settings/PODMAN_HOSTS", json={"value": "box2:deploy@192.0.2.11"})
    assert refused.status_code == 400
    assert "VM 101 still uses box1" in refused.json()["detail"]
    assert _stored(client, "PODMAN_HOSTS") == "box1:deploy@192.0.2.11"
    assert _stored(client, "VM_MEMORY_HOSTS") == "101:box1"


def test_changing_only_the_address_of_a_used_host_is_saved(tmp_path, monkeypatch):
    client = _linked_client(tmp_path, monkeypatch)
    saved = client.put("/api/config/settings/PODMAN_HOSTS", json={"value": "box1:deploy@192.0.2.12"})
    assert saved.status_code == 200
    assert _stored(client, "VM_MEMORY_HOSTS") == "101:box1"


def test_removing_a_host_no_vm_memory_uses_is_saved(tmp_path, monkeypatch):
    client = _linked_client(tmp_path, monkeypatch)
    assert client.put("/api/config/settings/VM_MEMORY_HOSTS", json={"value": ""}).status_code == 200
    assert client.put("/api/config/settings/PODMAN_HOSTS", json={"value": ""}).status_code == 200
