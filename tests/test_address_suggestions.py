"""Settings: a card address is suggested from the bookmarks only when the field is empty, and only when a card can connect.
Offline only: example addresses (192.0.2.x, example.net), temporary files, no real .env or config.db."""
import json

import bookmarks
from conftest import admin_client
from test_config_settings import app_for


def view_for(*links):
    data = {"groups": [{"name": "Media", "links": [{"name": n, "url": u, **({"fallback": f} if f else {})} for n, u, f in links]}]}
    return bookmarks.check_bookmarks(data)


def test_only_addresses_a_card_can_reach_are_offered():
    ok = bookmarks.connectable_origin
    assert ok("http://192.0.2.20:32400/web/index.html") == "http://192.0.2.20:32400"
    assert ok("https://plex.example.net/web") == "https://plex.example.net"
    # Home names, private certificates and bare addresses over https are not offered.
    assert ok("https://plex.lab/web") == ""
    assert ok("https://sonarr.home/") == ""
    assert ok("https://192.0.2.20:8989/") == ""
    assert ok("https://nas") == ""
    # Credentials, odd schemes and broken addresses are never suggested.
    assert ok("http://user:pw@192.0.2.20:32400") == ""
    assert ok("ftp://192.0.2.20/") == ""
    assert ok("http://192.0.2.20:99999/") == ""


def test_suggestion_uses_the_first_connectable_address_of_a_matching_bookmark():
    view = view_for(("Plex", "https://plex.lab/web", "http://192.0.2.20:32400/web"),
                    ("Sonarr", "https://sonarr.lab", None),
                    ("Radarr", "https://radarr.example.net/radarr", None),
                    ("Speedtest Tracker", "http://192.0.2.30:8080", None))
    assert bookmarks.suggest_address(view, "PLEX_URL") == "http://192.0.2.20:32400"
    assert bookmarks.suggest_address(view, "SONARR_URL") == ""
    assert bookmarks.suggest_address(view, "RADARR_URL") == "https://radarr.example.net"
    assert bookmarks.suggest_address(view, "SPEEDTEST_TRACKER_URL") == "http://192.0.2.30:8080"
    # Keys with no card, and cards with no matching bookmark, get nothing.
    assert bookmarks.suggest_address(view, "PVE_HOST") == ""
    assert bookmarks.suggest_address({"groups": []}, "PLEX_URL") == ""


def write_bookmarks(path, links):
    path.write_text(json.dumps({"groups": [{"name": "Media", "links": links}]}))


def test_settings_offer_an_address_only_while_the_field_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    write_bookmarks(tmp_path / "b.json", [
        {"name": "Plex", "url": "https://plex.lab/web", "fallback": "http://192.0.2.20:32400/web"},
        {"name": "Sonarr", "url": "https://sonarr.lab/"},
    ])
    app = app_for(tmp_path)
    client = admin_client(tmp_path / "p.json", app)
    items = {item["key"]: item for item in client.get("/api/config/settings").json()["items"]}
    assert items["PLEX_URL"]["suggested"] == "http://192.0.2.20:32400"
    assert items["SONARR_URL"]["suggested"] == ""
    assert items["RADARR_URL"]["suggested"] == ""

    # Once an address is saved, nothing is suggested for it any more, and the saved value is not replaced.
    assert client.put("/api/config/settings/PLEX_URL", json={"value": "http://192.0.2.44:32400"}).status_code == 200
    items = {item["key"]: item for item in client.get("/api/config/settings").json()["items"]}
    assert items["PLEX_URL"]["value"] == "http://192.0.2.44:32400" and items["PLEX_URL"]["suggested"] == ""


def test_a_damaged_bookmarks_file_gives_no_suggestions_and_still_lists_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    (tmp_path / "b.json").write_text("{ not json")
    client = admin_client(tmp_path / "p.json", app_for(tmp_path))
    body = client.get("/api/config/settings").json()
    assert body["store_ok"] is True
    assert all(item["suggested"] == "" for item in body["items"])
