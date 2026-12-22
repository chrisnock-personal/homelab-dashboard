"""Pi-hole tokens on the Settings tab (issue 57 follow-up). Write-only, one per host, bound to the host's address.
Admin only. Never in any response; the card is hidden until a token is set; .env keeps working.
Offline only: example addresses (192.0.2.x), made-up tokens, temporary files; no real .env or secrets.db."""
import json
import stat

import httpx
from fastapi.testclient import TestClient

import app as app_module
import secrets_store
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

TOKEN = "sample-pihole-token-0192-000000000001"  # made-up, same shape as a real token
TOKEN_NEW = "sample-pihole-token-0192-000000000002"
HOST = "http://192.0.2.50"
HOST_NEW = "http://192.0.2.51"


def pihole_transport(seen=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            if seen is not None:
                seen.append(json.loads(request.content)["password"])
            return httpx.Response(200, json={"session": {"sid": "sid-1"}})
        if request.url.path == "/api/stats/summary":
            return httpx.Response(200, json={"queries": {"total": 1200, "blocked": 310}})
        return httpx.Response(200, json={"blocking": "enabled"})
    return httpx.MockTransport(handle)


def make_app(tmp_path, people_file, seen=None):
    return app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), people_file=people_file,
        bookmarks_file=tmp_path / "b.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
        smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"),
        pihole_transport=pihole_transport(seen))


def name_key(name):
    return f"PIHOLE_TOKEN:{name}"


def test_pihole_is_admin_only(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    app = make_app(tmp_path, people_file)
    anon = TestClient(app, base_url=SITE)
    assert anon.put(f"/api/config/secrets/{name_key('lab')}", json={"value": TOKEN}).status_code in (401, 403)
    assert anon.get("/api/config/secrets").status_code in (401, 403)


def test_token_is_write_only_and_the_card_is_hidden_until_set(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, seen))
    admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST}"})
    assert admin.get("/api/pihole").json() == {"hosts": []}  # no token yet: the card stays hidden
    saved = admin.put(f"/api/config/secrets/{name_key('lab')}", json={"value": TOKEN})
    assert saved.status_code == 200
    texts = [admin.get(path).text for path in ("/api/config/secrets", "/api/config/settings", "/api/pihole")]
    texts += [saved.text, admin.post(f"/api/config/secrets/{name_key('lab')}/test", json={"value": TOKEN}).text]
    for text in texts:
        assert TOKEN not in text
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing[name_key("lab")]["set"] is True
    assert "value" not in listing[name_key("lab")]
    assert admin.get("/api/pihole").json()["hosts"][0]["ok"] is True
    assert seen == [TOKEN]  # the server signed in with it, and the page never saw it
    assert stat.S_IMODE((tmp_path / "secrets.db").stat().st_mode) == 0o600


def test_a_token_is_bound_to_its_host_address(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST}"})
    admin.put(f"/api/config/secrets/{name_key('lab')}", json={"value": TOKEN})
    refused = admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST_NEW}"})
    assert refused.status_code == 409
    assert TOKEN not in refused.text
    assert admin.get("/api/pihole").json()["hosts"][0]["ok"] is True  # the old address is unchanged


def test_the_token_is_cleared_before_the_address_moves(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST}"})
    admin.put(f"/api/config/secrets/{name_key('lab')}", json={"value": TOKEN})
    assert admin.delete(f"/api/config/secrets/{name_key('lab')}").status_code == 200
    assert admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST_NEW}"}).status_code == 200
    assert admin.get("/api/pihole").json() == {"hosts": []}  # no token for the new address yet


def test_a_token_stored_for_another_address_is_not_used(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    app = make_app(tmp_path, people_file)
    admin = admin_client(people_file, app)
    admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST}"})
    store = secrets_store.SecretStore(tmp_path / "secrets.db")
    store.set(name_key("lab"), TOKEN, changed_by="test", address="http://192.0.2.99")  # bound elsewhere
    store.close()
    assert admin.get("/api/pihole").json() == {"hosts": []}


def test_env_token_still_works_with_its_own_address(tmp_path, people_file, monkeypatch):
    env = {"PIHOLE_HOSTS": f"lab|{HOST}", "PIHOLE_TOKEN_LAB": TOKEN}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: dict(env))
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    assert admin.get("/api/pihole").json()["hosts"][0]["ok"] is True
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing[name_key("lab")]["set"] is True and listing[name_key("lab")]["source"] == ".env"


def test_the_pihole_token_has_no_separate_test(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"lab|{HOST}"})
    body = admin.post(f"/api/config/secrets/{name_key('lab')}/test", json={"value": TOKEN}).json()
    assert body["ok"] is False and "No separate test" in body["message"]
