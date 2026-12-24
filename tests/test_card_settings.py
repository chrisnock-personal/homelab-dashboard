"""Card services set on the Settings tab (Plex, Sonarr, Radarr, NZBGet, ntfy).
Admin only. Their secrets are write-only and never in any response. A changed address needs its secret entered again.
Offline only: example addresses (192.0.2.x), made-up tokens, temporary files; no real .env or secrets.db."""
import stat

import httpx
from fastapi.testclient import TestClient

import app as app_module
import secrets_store
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

SECRET = "sample-plex-token-0192-000000000001"  # made-up, same shape as a real token
SECRET_NEW = "sample-plex-token-0192-000000000002"
PLEX = "http://192.0.2.40:32400"
PLEX_NEW = "http://192.0.2.41:32400"


def ok_transport(seen=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((str(request.url), request.headers.get("X-Plex-Token", "")))
        return httpx.Response(200, json={"MediaContainer": {}})
    return httpx.MockTransport(handle)


def make_app(tmp_path, people_file, plex_transport=None):
    return app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), people_file=people_file,
        bookmarks_file=tmp_path / "b.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
        smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"),
        plex_transport=plex_transport or ok_transport())


def test_card_settings_are_admin_only(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    app = make_app(tmp_path, people_file)
    anon = TestClient(app, base_url=SITE)
    assert anon.put("/api/config/settings/PLEX_URL", json={"value": PLEX}).status_code in (401, 403)
    assert anon.put("/api/config/secrets/PLEX_TOKEN", json={"value": SECRET}).status_code in (401, 403)
    assert anon.get("/api/config/secrets").status_code in (401, 403)


def test_secret_is_write_only_and_never_in_any_response(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX}).status_code == 200
    saved = admin.put("/api/config/secrets/PLEX_TOKEN", json={"value": SECRET})
    assert saved.status_code == 200
    seen = [admin.get(path).text for path in ("/api/config/secrets", "/api/config/settings", "/api/plex")]
    seen.append(saved.text)
    seen.append(admin.post("/api/config/secrets/PLEX_TOKEN/test", json={"value": SECRET}).text)
    for text in seen:
        assert SECRET not in text
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["PLEX_TOKEN"]["set"] is True
    assert "value" not in listing["PLEX_TOKEN"]
    assert stat.S_IMODE((tmp_path / "secrets.db").stat().st_mode) == 0o600


def test_plex_reads_saved_settings_at_once(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, ok_transport(seen)))
    assert admin.get("/api/plex").json() == {"configured": False, "row": None}
    admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX})
    admin.put("/api/config/secrets/PLEX_TOKEN", json={"value": SECRET})
    assert admin.get("/api/plex").json()["configured"] is True
    assert seen and seen[0][0].startswith(PLEX) and seen[0][1] == SECRET


def test_changing_a_card_address_needs_its_secret_entered_again(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX})
    admin.put("/api/config/secrets/PLEX_TOKEN", json={"value": SECRET})
    refused = admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW})
    assert refused.status_code == 409
    assert SECRET not in refused.text
    assert admin.get("/api/config/settings").json()  # still readable after the refusal
    allowed = admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW, "secret": SECRET_NEW})
    assert allowed.status_code == 200
    assert SECRET_NEW not in allowed.text
    assert admin.get("/api/config/secrets").json()["items"]  # secret saved with the address
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["PLEX_TOKEN"]["set"] is True


def test_address_with_no_secret_saved_changes_freely(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX}).status_code == 200
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW}).status_code == 200


def test_env_secret_counts_as_in_use_so_the_address_change_needs_it(tmp_path, people_file, monkeypatch):
    env = {"PLEX_URL": PLEX, "PLEX_TOKEN": SECRET}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: dict(env))
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, ok_transport(seen)))
    assert admin.get("/api/plex").json()["configured"] is True
    assert seen[0][1] == SECRET  # the .env token is used when nothing is saved
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW}).status_code == 409


def test_card_address_must_be_http_or_https(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    assert admin.put("/api/config/settings/NZBGET_URL", json={"value": "ftp://192.0.2.50"}).status_code == 400
    assert admin.put("/api/config/settings/NTFY_TOPIC", json={"value": "bad\nline"}).status_code == 400


def test_http_address_typed_as_host_and_port_is_saved_with_http(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    for key, typed, saved in (
        ("NZBGET_URL", "192.0.2.50:6789", "http://192.0.2.50:6789"),
        ("CALIBRE_URL", "192.0.2.51:8080/", "http://192.0.2.51:8080"),
        ("HA_URL", "192.0.2.30:8123", "http://192.0.2.30:8123"),
    ):
        reply = admin.put(f"/api/config/settings/{key}", json={"value": typed})
        assert reply.status_code == 200, (key, reply.text)
        assert reply.json()["item"]["value"] == saved


def test_scheme_is_added_only_to_plain_host_and_port(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    assert admin.put("/api/config/settings/NZBGET_URL", json={"value": "javascript:alert(1)"}).status_code == 400
    assert admin.put("/api/config/settings/SONARR_URL", json={"value": "user:pw@192.0.2.52:8989"}).status_code == 400
    assert admin.put("/api/config/settings/HA_URL", json={"value": "ftp://192.0.2.30"}).status_code == 400
    # Proxmox stays https only: a bare host is refused, not given a scheme.
    assert admin.put("/api/config/settings/PVE_HOST", json={"value": "192.0.2.10:8006"}).status_code == 400


def test_card_secret_test_is_not_a_proxmox_check(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    reply = admin.post("/api/config/secrets/PLEX_TOKEN/test", json={"value": SECRET})
    assert reply.status_code == 200 and reply.json()["ok"] is False
    assert SECRET not in reply.text


def test_card_keys_are_known_to_the_secret_store():
    for key in secrets_store.CARD_SECRET_KEYS:
        assert key in secrets_store.SECRET_KEYS
    for url_key, secret_key in secrets_store.CARD_URL_SECRETS.items():
        assert secret_key in secrets_store.CARD_SECRET_KEYS


def test_address_and_new_token_save_together_and_the_token_follows_the_address(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, ok_transport(seen)))
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX}).status_code == 200
    assert admin.put("/api/config/secrets/PLEX_TOKEN", json={"value": SECRET}).status_code == 200
    moved = admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW, "secret": SECRET_NEW})
    assert moved.status_code == 200 and SECRET_NEW not in moved.text
    admin.get("/api/plex")
    assert seen and seen[-1][0].startswith(PLEX_NEW) and seen[-1][1] == SECRET_NEW


def test_clearing_the_saved_token_does_not_send_the_env_token_to_a_new_address(tmp_path, people_file, monkeypatch):
    env = {"PLEX_URL": PLEX, "PLEX_TOKEN": SECRET}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: dict(env))
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, ok_transport(seen)))
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW, "secret": SECRET_NEW}).status_code == 200
    assert admin.delete("/api/config/secrets/PLEX_TOKEN").status_code == 200
    seen.clear()
    admin.get("/api/plex")
    assert all(token != SECRET for _, token in seen)
    assert all(not url.startswith(PLEX_NEW) or token != SECRET for url, token in seen)


def test_reset_to_env_address_does_not_send_a_token_saved_for_another_address(tmp_path, people_file, monkeypatch):
    env = {"PLEX_URL": PLEX, "PLEX_TOKEN": SECRET}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: dict(env))
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, ok_transport(seen)))
    assert admin.put("/api/config/settings/PLEX_URL", json={"value": PLEX_NEW, "secret": SECRET_NEW}).status_code == 200
    assert admin.delete("/api/config/settings/PLEX_URL").status_code == 200
    seen.clear()
    admin.get("/api/plex")
    assert seen and all(token != SECRET_NEW for _, token in seen)
    assert seen[-1][0].startswith(PLEX) and seen[-1][1] == SECRET  # the .env pair applies again


def test_card_address_with_user_name_or_password_is_refused(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    for bad in ("http://user:hunter2-example@192.0.2.50", "http://user@192.0.2.50"):
        reply = admin.put("/api/config/settings/NZBGET_URL", json={"value": bad})
        assert reply.status_code == 400
        assert "hunter2-example" not in reply.text


def test_a_refused_address_stores_no_token(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    refused = admin.put("/api/config/settings/PLEX_URL", json={"value": "ftp://192.0.2.40", "secret": SECRET})
    assert refused.status_code == 400
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["PLEX_TOKEN"]["set"] is False
    assert admin.get("/api/config/settings").json()["items"][0]  # settings still readable


def test_a_token_needs_an_address_first(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    reply = admin.put("/api/config/secrets/PLEX_TOKEN", json={"value": SECRET})
    assert reply.status_code == 400 and SECRET not in reply.text


def test_speedtest_address_saves_with_its_token(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    saved = admin.put("/api/config/settings/SPEEDTEST_TRACKER_URL", json={"value": "https://speed.example.com", "secret": SECRET})
    assert saved.status_code == 200
    assert SECRET not in saved.text
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["SPEEDTEST_TRACKER_TOKEN"]["set"] is True
