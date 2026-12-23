"""Config store (config.db): first-run copy from .env, database wins, history, file mode, safe fallback.
Offline only: example addresses (192.0.2.x) and a temporary folder. No real config.db is touched."""
import os
import stat

import pytest
from fastapi.testclient import TestClient

import config_store
from config_store import ConfigStore, ConfigStoreError, PUBLIC_ERROR, apply_store
from app import create_app, load_settings
from conftest import fake_ssh, healthy_routes, make_pve_transport, pve_settings, sign_in_admin

ENV = {
    "PVE_HOST": "https://pve.example.com:8006",
    "PVE_NODE": "pve-example",
    "PODMAN_HOSTS": "container-host-a:deploy@192.0.2.10",
    "CLEANUP_KEEP": "docker.io/example/app:1",
    "PVE_TOKEN_SECRET": "not-for-the-database",  # secrets stay in .env until issue 52
    "HA_TOKEN": "not-for-the-database",
}


def test_first_run_copies_stored_keys_from_env_and_skips_secrets():
    store = ConfigStore(config_store.MEMORY)
    moved = store.migrate(ENV)
    assert sorted(moved) == sorted(["PVE_HOST", "PVE_NODE", "PODMAN_HOSTS", "CLEANUP_KEEP"])
    values = store.values()
    assert values["PVE_HOST"] == "https://pve.example.com:8006"
    assert "PVE_TOKEN_SECRET" not in values and "HA_TOKEN" not in values
    store.close()


def test_migrate_does_not_change_the_env_dict():
    env = dict(ENV)
    before = dict(env)
    store = ConfigStore(config_store.MEMORY)
    store.migrate(env)
    assert env == before
    store.close()


def test_settings_in_file_survive_restart_and_db_value_wins_over_env(tmp_path):
    path = tmp_path / "config.db"
    env = dict(ENV)
    assert apply_store(env, path) == ""
    assert env["PVE_NODE"] == "pve-example"  # first run: .env value is used
    store = ConfigStore(path)
    store.set("PVE_NODE", "pve-moved", source="settings", changed_by="admin")
    store.close()

    env2 = dict(ENV)  # .env still says pve-example; the database says pve-moved
    assert apply_store(env2, path) == ""
    assert env2["PVE_NODE"] == "pve-moved"
    assert env2["PVE_HOST"] == ENV["PVE_HOST"]


def test_history_records_old_and_new_values(tmp_path):
    store = ConfigStore(tmp_path / "config.db")
    store.set("PVE_NODE", "one", source="settings", changed_by="admin")
    store.set("PVE_NODE", "two", source="settings", changed_by="admin")
    rows = store._db.execute(
        "SELECT old_value, new_value, changed_by FROM history WHERE key = 'PVE_NODE' ORDER BY id").fetchall()
    assert rows == [(None, "one", "admin"), ("one", "two", "admin")]
    store.close()


def test_database_file_is_private(tmp_path):
    path = tmp_path / "config.db"
    ConfigStore(path).close()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_keys_that_are_not_stored_are_refused():
    store = ConfigStore(config_store.MEMORY)
    with pytest.raises(ValueError):
        store.set("PVE_TOKEN_SECRET", "x", source="settings", changed_by="admin")
    store.close()


def test_corrupt_file_falls_back_to_env_and_reports_a_public_error(tmp_path):
    path = tmp_path / "config.db"
    path.write_bytes(b"this is not a sqlite database at all" * 50)
    env = dict(ENV)
    error = apply_store(env, path)
    assert error == PUBLIC_ERROR
    assert env == ENV  # nothing changed: .env values are used as they were
    with pytest.raises(ConfigStoreError):
        ConfigStore(path)


def test_load_settings_with_broken_database_still_loads_env_values(tmp_path, monkeypatch):
    bad = tmp_path / "config.db"
    bad.write_bytes(b"garbage" * 200)
    env_file = tmp_path / ".env"
    env_file.write_text("PVE_HOST=https://pve.example.com:8006\nPVE_NODE=pve-example\n")
    monkeypatch.setenv("HOMELAB_ENV_FILE", str(env_file))
    monkeypatch.setenv("CONFIG_DB", str(bad))
    settings = load_settings()
    assert settings.pve_host == "https://pve.example.com:8006"
    assert settings.pve_node == "pve-example"
    assert settings.config_store_error == PUBLIC_ERROR


def test_load_settings_with_good_database_has_no_error(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("PVE_NODE=pve-example\n")
    monkeypatch.setenv("HOMELAB_ENV_FILE", str(env_file))
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    settings = load_settings()
    assert settings.config_store_error == ""
    assert settings.pve_node == "pve-example"
    assert (tmp_path / "config.db").exists()
    assert env_file.read_text() == "PVE_NODE=pve-example\n"  # the original .env is untouched


def test_config_status_endpoint_reports_ok_and_error(tmp_path):
    def client(error):
        s = pve_settings(config_store_error=error)
        app = create_app(s, ssh_runner=fake_ssh({}), pve_transport=make_pve_transport(healthy_routes()),
                         bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                         chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                         smarthome_file=tmp_path / "s.json")
        return sign_in_admin(TestClient(app, base_url="http://192.0.2.80"))

    assert client("").get("/api/config/status").json() == {"ok": True, "error": ""}
    body = client(PUBLIC_ERROR).get("/api/config/status").json()
    assert body["ok"] is False
    assert "garbage" not in str(body)
