"""Write-only tokens (Proxmox token secret, Home Assistant token): never returned, never logged, admin only.
Offline only: example addresses (192.0.2.x), temporary files, no real .env or secrets.db."""
import logging
import sqlite3
import stat

import httpx
import pytest
from fastapi.testclient import TestClient

import secrets_store
from app import create_app
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

SAMPLE = "sample-token-0192-0000-0000-000000000001"  # made-up token, same shape as a real one
SAMPLE_NEW = "sample-token-0192-0000-0000-000000000002"


def app_for(tmp_path, settings=None, record=None, status_overrides=None, ha_transport=None):
    return create_app(settings or pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
                      pve_transport=make_pve_transport(healthy_routes(), record=record, status_overrides=status_overrides),
                      bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                      chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                      smarthome_file=tmp_path / "s.json", ha_transport=ha_transport,
                      secrets_file=str(tmp_path / "secrets.db"))


def test_check_secret_accepts_tokens_and_refuses_junk():
    assert secrets_store.check_secret(SAMPLE) == SAMPLE
    for bad in ["has a space in it", "two\nlines-here", "short", "x" * 513, "tab\there-token"]:
        with pytest.raises(ValueError):
            secrets_store.check_secret(bad)


def test_store_file_is_private_and_holds_no_values_in_status_or_history(tmp_path):
    path = tmp_path / "secrets.db"
    store = secrets_store.SecretStore(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    store.set("HA_TOKEN", SAMPLE, changed_by="Owner")
    assert store.value("HA_TOKEN") == SAMPLE
    assert SAMPLE not in repr(store.status())
    assert store.status()["HA_TOKEN"]["updated_by"] == "Owner"
    store.delete("HA_TOKEN", changed_by="Owner")
    assert store.value("HA_TOKEN") == "" and "HA_TOKEN" not in store.status()
    store.close()
    db = sqlite3.connect(path)
    history = db.execute("SELECT key, action, changed_by FROM secret_history ORDER BY id").fetchall()
    columns = [row[1] for row in db.execute("PRAGMA table_info(secret_history)")]
    db.close()
    assert history == [("HA_TOKEN", "saved", "Owner"), ("HA_TOKEN", "removed", "Owner")]
    assert "value" not in columns  # the history never holds a token
    with pytest.raises(KeyError):
        secrets_store.SecretStore(tmp_path / "other.db").value("PVE_NODE")


def test_listing_is_admin_only_and_never_shows_a_value(tmp_path, monkeypatch):
    monkeypatch.setenv("PVE_HOST", "https://192.0.2.10:8006")
    monkeypatch.setenv("HA_URL", "http://192.0.2.30:8123")
    app = app_for(tmp_path)
    assert TestClient(app, base_url=SITE).get("/api/config/secrets").status_code == 401
    admin = admin_client(tmp_path / "p.json", app)
    assert admin.put("/api/config/secrets/HA_TOKEN", json={"value": SAMPLE}).status_code == 200
    reply = admin.get("/api/config/secrets")
    assert reply.status_code == 200
    assert SAMPLE not in reply.text
    assert {item["key"] for item in reply.json()["items"]} >= {"PVE_TOKEN_SECRET", "HA_TOKEN"}


def test_save_is_used_at_once_and_never_echoed_or_logged(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("PVE_HOST", "https://192.0.2.10:8006")
    sent = []
    app = app_for(tmp_path, record=sent)
    admin = admin_client(tmp_path / "p.json", app)
    caplog.set_level(logging.DEBUG)
    reply = admin.put("/api/config/secrets/PVE_TOKEN_SECRET", json={"value": SAMPLE_NEW})
    assert reply.status_code == 200
    assert SAMPLE_NEW not in reply.text
    assert reply.json()["item"] == {**reply.json()["item"], "set": True, "source": "set here", "updated_by": "Owner"}
    admin.get("/api/host")  # a Proxmox call made after the save
    assert any(auth and auth.endswith(SAMPLE_NEW) for _, _, auth in sent)
    assert SAMPLE_NEW not in caplog.text and SAMPLE_NEW not in repr(caplog.records)


def test_bad_or_unknown_values_are_refused_without_echoing_them(tmp_path):
    app = app_for(tmp_path)
    admin = admin_client(tmp_path / "p.json", app)
    reply = admin.put("/api/config/secrets/HA_TOKEN", json={"value": "bad value " + SAMPLE})
    assert reply.status_code == 400 and SAMPLE not in reply.text
    assert admin.put("/api/config/secrets/HA_TOKEN", json={"value": 12345}).status_code == 400
    assert admin.put("/api/config/secrets/PVE_NODE", json={"value": SAMPLE}).status_code == 404


def test_remove_brings_back_not_set_and_records_it(tmp_path):
    app = app_for(tmp_path)
    admin = admin_client(tmp_path / "p.json", app)
    admin.put("/api/config/secrets/HA_TOKEN", json={"value": SAMPLE})
    reply = admin.delete("/api/config/secrets/HA_TOKEN")
    assert reply.status_code == 200 and reply.json()["item"]["set"] is False
    assert SAMPLE not in reply.text


def test_test_endpoint_checks_proxmox_without_saving(tmp_path):
    app = app_for(tmp_path)
    admin = admin_client(tmp_path / "p.json", app)
    reply = admin.post("/api/config/secrets/PVE_TOKEN_SECRET/test", json={"value": SAMPLE_NEW})
    assert reply.status_code == 200 and reply.json()["ok"] is True
    assert SAMPLE_NEW not in reply.text
    assert all(item["source"] != "set here" for item in admin.get("/api/config/secrets").json()["items"])  # nothing saved

    refused_dir = tmp_path / "refused"
    refused_dir.mkdir()
    refused = app_for(refused_dir, status_overrides={"/status": 401})
    admin = admin_client(refused_dir / "p.json", refused)
    reply = admin.post("/api/config/secrets/PVE_TOKEN_SECRET/test", json={"value": SAMPLE_NEW})
    assert reply.json()["ok"] is False and SAMPLE_NEW not in reply.text


def test_test_endpoint_checks_home_assistant_with_the_value(tmp_path):
    seen = []

    def ha(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        if request.headers.get("Authorization") == f"Bearer {SAMPLE}":
            return httpx.Response(200, json=[])
        return httpx.Response(401, json={"message": "Invalid authentication"})

    settings = pve_settings(ha_url="http://192.0.2.30:8123")
    app = app_for(tmp_path, settings=settings, ha_transport=httpx.MockTransport(ha))
    admin = admin_client(tmp_path / "p.json", app)
    good = admin.post("/api/config/secrets/HA_TOKEN/test", json={"value": SAMPLE})
    assert good.json()["ok"] is True and SAMPLE not in good.text
    bad = admin.post("/api/config/secrets/HA_TOKEN/test", json={"value": SAMPLE_NEW})
    assert bad.json()["ok"] is False and SAMPLE_NEW not in bad.text
    assert seen == [f"Bearer {SAMPLE}", f"Bearer {SAMPLE_NEW}"]


def test_stored_tokens_override_env_on_start(tmp_path):
    path = tmp_path / "secrets.db"
    store = secrets_store.SecretStore(path)
    store.set("PVE_TOKEN_SECRET", SAMPLE, changed_by="Owner", address="https://192.0.2.10:8006")
    store.close()
    env = {"PVE_HOST": "https://192.0.2.10:8006", "PVE_TOKEN_SECRET": "old-env-token-0000", "HA_TOKEN": "env-ha-token-0000"}
    assert secrets_store.apply_secrets(env, path) == ""
    assert env["PVE_TOKEN_SECRET"] == SAMPLE
    assert env["HA_TOKEN"] == ""  # no HA_URL, so no address for this .env token: it is not used


def test_unreadable_store_keeps_env_tokens_and_says_so(tmp_path):
    env = {"HA_URL": "http://192.0.2.30:8123", "HA_TOKEN": "env-ha-token-0000"}
    assert secrets_store.apply_secrets(env, tmp_path) == secrets_store.PUBLIC_ERROR  # a directory, not a file
    assert env == {"HA_URL": "http://192.0.2.30:8123", "HA_TOKEN": "env-ha-token-0000"}
