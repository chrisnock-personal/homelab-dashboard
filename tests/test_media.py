"""Media cards: each reader and route against a fake service. No real server is contacted."""

import asyncio
import json

import httpx
import pytest

import app as app_module
import media

URL = "http://192.0.2.70:8000"
SECRET = "sample-media-secret-0192"
USER = "viewer"


def jellyfin(request):
    if request.headers.get("Authorization") != f'MediaBrowser Token="{SECRET}"':
        return httpx.Response(401)
    if request.url.path == "/Sessions":
        return httpx.Response(200, json=[
            {"UserName": "ann", "NowPlayingItem": {"Name": "Film"}, "PlayState": {"IsPaused": True}},
            {"UserName": "ben", "NowPlayingItem": {"Name": "Show"}}, {"UserName": "idle"}])
    return httpx.Response(200, json={"MovieCount": 12, "SeriesCount": 3, "BookCount": 0})


def qbittorrent(request):
    if request.url.path == "/api/v2/auth/login":
        ok = SECRET in request.content.decode()
        return httpx.Response(200, text="Ok." if ok else "Fails.", headers={"Set-Cookie": "SID=abc"} if ok else {})
    if request.headers.get("Cookie") != "SID=abc":
        return httpx.Response(403)
    if request.url.path == "/api/v2/transfer/info":
        return httpx.Response(200, json={"dl_info_speed": 2_500_000, "up_info_speed": 100_000,
                                         "connection_status": "connected"})
    return httpx.Response(200, json=[{"state": "downloading", "eta": 600}, {"state": "stalledDL", "eta": 8640000},
                                     {"state": "uploading"}])


def calibre(request):
    if not request.headers.get("Authorization", "").startswith("Basic "):
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="calibre"'})
    if request.url.path == "/ajax/library-info":
        return httpx.Response(200, json={"default_library": "Books", "library_map": {"Books": "Books"}})
    if request.url.path == "/ajax/search/Books":
        return httpx.Response(200, json={"total_num": 40, "book_ids": [2, 1]})
    return httpx.Response(200, json={"1": {"title": "First", "authors": ["A"]}, "2": {"title": "Second", "authors": []}})


def music(request):
    if request.headers.get("Authorization") != f"Bearer {SECRET}":
        return httpx.Response(401)
    if json.loads(request.content)["command"] == "players/all":
        return httpx.Response(200, json=[
            {"player_id": "k", "display_name": "Kitchen", "playback_state": "playing",
             "current_media": {"title": "Song", "artist": "Band"}},
            {"player_id": "o", "display_name": "Office", "playback_state": "idle"},
            {"player_id": "x", "display_name": "Gone", "available": False}])
    return httpx.Response(200, json=[{"queue_id": "k", "items": 9}])


FAKES = {"jellyfin": jellyfin, "qbittorrent": qbittorrent, "calibre": calibre, "music": music}


def reader(service, secret=SECRET, handler=None):
    return media.SERVICES[service][0](URL, secret, USER, transport=httpx.MockTransport(handler or FAKES[service]))


def read(r):
    return asyncio.run(r.read())


def test_good_replies():
    j, q, c, m = (read(reader(s)) for s in ("jellyfin", "qbittorrent", "calibre", "music"))
    assert j["streams"] == 2 and j["paused"] == 1 and j["watching"] == ["ann", "ben"]
    assert j["libraries"] == [{"name": "Films", "items": 12}, {"name": "Shows", "items": 3}]
    assert (q["down_mbps"], q["up_mbps"], q["downloading"], q["waiting"], q["eta_s"]) == (2.5, 0.1, 1, 1, 600)
    assert c["books"] == 40 and [b["title"] for b in c["recent"]] == ["Second", "First"]
    assert m["players"] == 2 and m["playing"] == [{"player": "Kitchen", "title": "Song", "artist": "Band", "queued": 9}]


@pytest.mark.parametrize("service", ["jellyfin", "qbittorrent", "music"])
def test_wrong_secret_is_refused_and_not_shown(service):
    row = read(reader(service, secret="wrong-secret-0000"))
    assert row["ok"] is False and "refused" in row["error"] and "wrong-secret-0000" not in json.dumps(row)


@pytest.mark.parametrize("service", list(FAKES))
def test_timeout_keeps_last_good_figures_marked_old(service):
    r = reader(service)
    good = read(r)

    def slow(request):
        raise httpx.ConnectTimeout("too slow", request=request)

    r.transport = httpx.MockTransport(slow)
    row = read(r)
    assert row["stale"] is True and row["error"] == "could not reach the server"
    assert all(row[key] == good[key] for key in r.empty)


@pytest.mark.parametrize("service", list(FAKES))
def test_bad_shape_is_an_error_not_a_crash(service):
    row = read(reader(service, handler=lambda request: httpx.Response(200, json="nonsense")))
    assert row["ok"] is False and row["stale"] is False


def test_qbittorrent_new_login_style_and_no_retry_storm():
    def new_style(request):
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204, headers={"Set-Cookie": "SID=abc"})
        return qbittorrent(request)

    assert read(reader("qbittorrent", handler=new_style))["ok"] is True
    logins = []

    def refuse(request):
        logins.append(request.url.path)
        return httpx.Response(200, text="Fails.")

    r = reader("qbittorrent", handler=refuse)
    read(r), read(r), read(r)
    assert len(logins) == 1


@pytest.mark.parametrize("service", list(FAKES))
def test_route_is_hidden_when_unset_and_never_returns_the_secret(service, monkeypatch, pve_routes, people_file):
    from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

    _, url_key, secret_key, user_key = media.SERVICES[service]

    def make(env):
        monkeypatch.setattr(app_module, "read_env", lambda *a, **k: env)
        app = app_module.create_app(
            pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
            pve_transport=make_pve_transport(pve_routes), people_file=people_file,
            media_transports={service: httpx.MockTransport(FAKES[service])})
        return admin_client(people_file, app).get(f"/api/{service}")

    assert make({}).json() == {"configured": False, "row": None}
    env = {url_key: URL, secret_key: SECRET, **({user_key: USER} if user_key else {})}
    resp = make(env)
    assert resp.json()["row"]["ok"] is True and SECRET not in resp.text
