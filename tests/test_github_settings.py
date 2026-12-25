"""GitHub card (#269), Settings and route: the read-only token is write-only, needs no address, and is used by /api/github.
Admin only for saving; the route is signed in only. Offline: made-up token, example data, no real GitHub."""

import httpx
from fastapi.testclient import TestClient

import app as app_module
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

TOKEN = "ghp_sample-token-0192-000000000001"
NEW_TOKEN = "ghp_sample-token-0192-000000000002"


def github_transport(seen=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.headers.get("Authorization", ""))
        if request.url.path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": "sample/alpha", "open_issues_count": 0, "archived": False}])
        return httpx.Response(200, json=[])
    return httpx.MockTransport(handle)


def make_app(tmp_path, people_file, transport=None):
    return app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), people_file=people_file,
        bookmarks_file=tmp_path / "b.json", chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
        smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"),
        github_transport=transport or github_transport())


def test_github_token_saves_without_an_address_and_is_write_only(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["GITHUB_TOKEN"]["set"] is False

    saved = admin.put("/api/config/secrets/GITHUB_TOKEN", json={"value": TOKEN})
    assert saved.status_code == 200, saved.text
    assert TOKEN not in saved.text
    listing = {item["key"]: item for item in admin.get("/api/config/secrets").json()["items"]}
    assert listing["GITHUB_TOKEN"]["set"] is True and listing["GITHUB_TOKEN"]["source"] == "set here"
    assert "value" not in listing["GITHUB_TOKEN"]
    for path in ("/api/config/secrets", "/api/config/settings", "/api/github"):
        assert TOKEN not in admin.get(path).text
    # the Home Assistant token is a different secret and is not touched by a GitHub save
    assert listing["HA_TOKEN"]["set"] is False


def test_saved_token_is_used_by_the_route_and_removed_cleanly(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    seen = []
    admin = admin_client(people_file, make_app(tmp_path, people_file, github_transport(seen)))
    assert admin.get("/api/github").json()["configured"] is False
    admin.put("/api/config/secrets/GITHUB_TOKEN", json={"value": TOKEN})
    body = admin.get("/api/github").json()
    assert body["configured"] is True and body["row"]["ok"] is True
    assert seen and all(auth == f"Bearer {TOKEN}" for auth in seen)

    admin.put("/api/config/secrets/GITHUB_TOKEN", json={"value": NEW_TOKEN})
    admin.get("/api/github")
    assert seen[-1] == f"Bearer {NEW_TOKEN}"

    removed = admin.delete("/api/config/secrets/GITHUB_TOKEN")
    assert removed.status_code == 200 and NEW_TOKEN not in removed.text
    assert admin.get("/api/github").json()["configured"] is False


def test_github_route_is_signed_in_only(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    anon = TestClient(make_app(tmp_path, people_file), base_url=SITE)
    assert anon.get("/api/github").status_code in (401, 403)
