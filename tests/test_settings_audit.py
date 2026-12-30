"""Settings audit (#371): the read-only dashboard token is a write-only secret on the Settings tab, and the container
image check is a Settings value. Offline: made-up tokens, example data, no real services."""

from fastapi.testclient import TestClient

import app as app_module
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

READ_TOKEN = "lab-read-token-0192-000000000001"


def make_app(tmp_path, people_file):
    return app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), people_file=people_file,
        bookmarks_file=tmp_path / "b.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
        smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))


def test_the_read_token_is_saved_on_settings_and_applies_at_once(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["DASHBOARD_READ_TOKEN"]["set"] is False

    bearer = {"Authorization": f"Bearer {READ_TOKEN}"}
    assert admin.get("/api/vms").status_code == 200  # signed in, so the page itself still works
    anonymous = TestClient(admin.app, base_url=SITE)
    assert anonymous.get("/api/vms", headers=bearer).status_code == 401  # not saved yet

    saved = admin.put("/api/config/secrets/DASHBOARD_READ_TOKEN", json={"value": READ_TOKEN})
    assert saved.status_code == 200, saved.text
    assert READ_TOKEN not in saved.text
    item = {row["key"]: row for row in admin.get("/api/config/secrets").json()["items"]}["DASHBOARD_READ_TOKEN"]
    assert item["set"] is True and item["source"] == "set here" and "value" not in item
    assert anonymous.get("/api/vms", headers=bearer).status_code == 200  # applies at once, no restart
    assert anonymous.get("/api/host", headers=bearer).status_code == 401  # still opens only GET /api/vms
    for path in ("/api/config/secrets", "/api/config/settings", "/api/session"):
        assert READ_TOKEN not in admin.get(path).text


def test_a_short_read_token_is_refused_and_nothing_is_saved(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    refused = admin.put("/api/config/secrets/DASHBOARD_READ_TOKEN", json={"value": "too-short-1"})
    assert refused.status_code == 400
    assert "24 characters" in refused.json()["detail"]
    item = {row["key"]: row for row in admin.get("/api/config/secrets").json()["items"]}["DASHBOARD_READ_TOKEN"]
    assert item["set"] is False


def test_clearing_the_read_token_closes_it_again(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    admin.put("/api/config/secrets/DASHBOARD_READ_TOKEN", json={"value": READ_TOKEN})
    anonymous = TestClient(admin.app, base_url=SITE)
    assert anonymous.get("/api/vms", headers={"Authorization": f"Bearer {READ_TOKEN}"}).status_code == 200
    cleared = admin.delete("/api/config/secrets/DASHBOARD_READ_TOKEN")
    assert cleared.status_code == 200, cleared.text
    assert anonymous.get("/api/vms", headers={"Authorization": f"Bearer {READ_TOKEN}"}).status_code == 401


def test_image_update_check_is_a_setting_that_turns_the_check_off(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    fields = {row["key"]: row for row in admin.get("/api/config/settings").json()["items"]}
    assert fields["IMAGE_UPDATE_CHECK"]["value"] in ("on", "")  # default on

    bad = admin.put("/api/config/settings/IMAGE_UPDATE_CHECK", json={"value": "maybe"})
    assert bad.status_code == 400

    saved = admin.put("/api/config/settings/IMAGE_UPDATE_CHECK", json={"value": "off"})
    assert saved.status_code == 200, saved.text
    fields = {row["key"]: row for row in admin.get("/api/config/settings").json()["items"]}
    assert fields["IMAGE_UPDATE_CHECK"]["value"] == "off"
