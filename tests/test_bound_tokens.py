"""Proxmox and Home Assistant tokens are bound to the address they were entered for (issue 54 follow-up).
A token is never sent to a new address: changing PVE_HOST, PVE_EXTRA_HOSTS or HA_URL drops it until it is entered
again; a .env token works only with the .env address; a token saved before this rule is bound once on upgrade.
Offline only: example addresses (192.0.2.x), made-up tokens, temporary files."""
import pytest
import secrets_store
from app import create_app, PveHost
from conftest import PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

SAMPLE = "sample-bound-token-0192-000000000001"
SAMPLE_NEW = "sample-bound-token-0192-000000000002"
PVE_A = "https://192.0.2.10:8006"
PVE_B = "https://192.0.2.11:8006"
HA_A = "http://192.0.2.30:8123"
HA_B = "http://192.0.2.31:8123"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """The app with the .env addresses set in the environment (what the app reads on each save)."""
    monkeypatch.setenv("PVE_HOST", PVE_A)
    monkeypatch.setenv("HA_URL", HA_A)
    monkeypatch.setenv("PVE_EXTRA_HOSTS", f"lab-b|{PVE_B}|pve|dashboard@pve!lab")
    lab_b = PveHost(name="lab-b", host=PVE_B, node="pve", token_id="dashboard@pve!lab", token_secret="")
    app = create_app(pve_settings(extra_pve_hosts=(lab_b,)), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
                     pve_transport=make_pve_transport(healthy_routes()), bookmarks_file=tmp_path / "b.json",
                     people_file=tmp_path / "p.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    return admin_client(tmp_path / "p.json", app), tmp_path / "secrets.db"


def listed(client, key):
    return next(item for item in client.get("/api/config/secrets").json()["items"] if item["key"] == key)


def test_a_token_is_saved_bound_to_its_address(lab):
    client, path = lab
    assert client.put("/api/config/secrets/PVE_TOKEN_SECRET", json={"value": SAMPLE}).status_code == 200
    store = secrets_store.SecretStore(path)
    assert store.bound_address("PVE_TOKEN_SECRET") == PVE_A
    store.close()


def test_a_token_cannot_be_saved_before_its_address(tmp_path, monkeypatch):
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.delenv("PVE_EXTRA_HOSTS", raising=False)
    app = create_app(pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
                     pve_transport=make_pve_transport(healthy_routes()), bookmarks_file=tmp_path / "b.json",
                     people_file=tmp_path / "p.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    client = admin_client(tmp_path / "p.json", app)
    reply = client.put("/api/config/secrets/HA_TOKEN", json={"value": SAMPLE})
    assert reply.status_code == 400 and "HA_URL" in reply.json()["detail"]


def test_changing_the_proxmox_address_drops_the_saved_token(lab):
    client, _ = lab
    client.put("/api/config/secrets/PVE_TOKEN_SECRET", json={"value": SAMPLE})
    moved = client.put("/api/config/settings/PVE_HOST", json={"value": PVE_B})
    assert moved.status_code == 409  # a token is never sent to the new address without being entered again
    assert listed(client, "PVE_TOKEN_SECRET")["set"] is True


def test_changing_the_address_with_a_new_token_binds_it_to_the_new_address(lab):
    client, path = lab
    client.put("/api/config/secrets/PVE_TOKEN_SECRET", json={"value": SAMPLE})
    moved = client.put("/api/config/settings/PVE_HOST", json={"value": PVE_B, "secret": SAMPLE_NEW})
    assert moved.status_code == 200
    store = secrets_store.SecretStore(path)
    assert store.value("PVE_TOKEN_SECRET") == SAMPLE_NEW and store.bound_address("PVE_TOKEN_SECRET") == PVE_B
    store.close()


def test_clearing_the_address_does_not_send_the_token_anywhere(lab):
    client, _ = lab
    client.put("/api/config/secrets/HA_TOKEN", json={"value": SAMPLE})
    assert client.put("/api/config/settings/HA_URL", json={"value": ""}).status_code == 200
    assert listed(client, "HA_TOKEN")["set"] is False  # not in use while no address is set


def test_reset_to_env_address_does_not_use_a_token_bound_elsewhere(lab):
    client, _ = lab
    client.put("/api/config/settings/PVE_HOST", json={"value": PVE_B})  # the .env address is PVE_A
    client.put("/api/config/secrets/PVE_TOKEN_SECRET", json={"value": SAMPLE})  # bound to PVE_B
    assert client.delete("/api/config/settings/PVE_HOST").status_code == 200  # back to PVE_A
    assert listed(client, "PVE_TOKEN_SECRET")["set"] is False


def test_the_env_token_works_only_with_the_env_address(tmp_path):
    env_file = {"PVE_HOST": PVE_A, "PVE_TOKEN_SECRET": "env-token-0192-000000000003"}
    env = dict(env_file)
    env["PVE_HOST"] = PVE_B  # a saved address change
    secrets_store.apply_secrets(env, tmp_path / "secrets.db", env_file)
    assert env["PVE_TOKEN_SECRET"] == ""
    env = dict(env_file)
    secrets_store.apply_secrets(env, tmp_path / "secrets.db", env_file)
    assert env["PVE_TOKEN_SECRET"] == "env-token-0192-000000000003"


def test_a_token_saved_before_the_rule_is_bound_once_on_upgrade(tmp_path):
    path = tmp_path / "secrets.db"
    store = secrets_store.SecretStore(path)
    store.set("HA_TOKEN", SAMPLE, changed_by="Owner")  # no address recorded: saved before this rule
    store.close()
    env = {"HA_URL": HA_A}
    assert secrets_store.apply_secrets(env, path, {"HA_URL": HA_A}) == ""
    assert env["HA_TOKEN"] == SAMPLE
    store = secrets_store.SecretStore(path)
    assert store.bound_address("HA_TOKEN") == HA_A  # bound now
    store.close()
    moved = {"HA_URL": HA_B}
    secrets_store.apply_secrets(moved, path, {"HA_URL": HA_B})
    assert moved["HA_TOKEN"] == ""  # and it does not follow the address


def test_a_proxmox_host_token_is_bound_and_blocks_an_address_change(lab):
    client, path = lab
    key = "PVE_TOKEN_SECRET:lab-b"
    assert client.put(f"/api/config/secrets/{key}", json={"value": SAMPLE}).status_code == 200
    store = secrets_store.SecretStore(path)
    assert store.bound_address(key) == PVE_B
    store.close()
    moved = "lab-b|https://192.0.2.12:8006|pve|dashboard@pve!lab"
    assert client.put("/api/config/settings/PVE_EXTRA_HOSTS", json={"value": moved}).status_code == 409
    assert client.delete(f"/api/config/secrets/{key}").status_code == 200
    assert client.put("/api/config/settings/PVE_EXTRA_HOSTS", json={"value": moved}).status_code == 200


def test_unreadable_store_uses_env_tokens_only_at_the_env_address(tmp_path):
    path = tmp_path / "secrets.db"
    path.write_bytes(b"not a database")  # the store cannot be opened
    env_file = {"PVE_HOST": PVE_A, "PVE_TOKEN_SECRET": "env-token-0192-000000000004"}
    moved = {"PVE_HOST": PVE_B, "PVE_TOKEN_SECRET": "env-token-0192-000000000004"}  # address changed in Settings
    assert secrets_store.apply_secrets(moved, path, env_file) != ""
    assert moved["PVE_TOKEN_SECRET"] == ""
    same = dict(env_file)
    secrets_store.apply_secrets(same, path, env_file)
    assert same["PVE_TOKEN_SECRET"] == "env-token-0192-000000000004"
