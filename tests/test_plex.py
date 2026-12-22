"""Plex card: the reader and route against a fake Plex Media Server. No real server is contacted."""

import asyncio
import json

import httpx

import app as app_module
from plex import PlexReader

URL = "https://192.0.2.63:32400"
TOKEN = "plex-token-333"


def session(user, state="playing"):
    return {"User": {"title": user}, "Player": {"state": state}, "title": "Some film"}


def fake_plex(sessions=None, sections=None, counts=None, status_code=200, refuse=False):
    sessions = [session("ann"), session("ann", "paused"), session("ben")] if sessions is None else sessions
    sections = [{"key": "1", "title": "Films"}, {"key": "2", "title": "Shows"}] if sections is None else sections
    counts = {"1": 120, "2": 45} if counts is None else counts

    def handler(request: httpx.Request) -> httpx.Response:
        if refuse or request.headers.get("X-Plex-Token") != TOKEN:
            return httpx.Response(401)
        if "X-Plex-Token" in str(request.url) or "token" in request.url.params:
            return httpx.Response(400)  # the token must never travel in the URL
        if status_code != 200:
            return httpx.Response(status_code)
        path = request.url.path
        if path == "/status/sessions":
            return httpx.Response(200, json={"MediaContainer": {"size": len(sessions), "Metadata": sessions}})
        if path == "/library/sections":
            return httpx.Response(200, json={"MediaContainer": {"Directory": sections}})
        if path.startswith("/library/sections/") and path.endswith("/all"):
            key = path.split("/")[3]
            return httpx.Response(200, json={"MediaContainer": {"totalSize": counts[key], "size": 0}})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read())


def test_good_reply_gives_streams_viewers_paused_and_library_counts():
    row = read(PlexReader(URL, TOKEN, transport=fake_plex()))
    assert row["ok"] is True and row["stale"] is False and row["error"] is None
    assert row["streams"] == 3 and row["viewers"] == 2 and row["paused"] == 1
    assert row["libraries"] == [{"name": "Films", "items": 120}, {"name": "Shows", "items": 45}]


def test_no_sessions_is_zero_not_an_error():
    row = read(PlexReader(URL, TOKEN, transport=fake_plex(sessions=[])))
    assert row["ok"] is True and row["streams"] == 0 and row["viewers"] == 0


def test_wrong_token_is_refused_and_token_is_not_shown():
    row = read(PlexReader(URL, "wrong-token-000", transport=fake_plex()))
    assert row["ok"] is False and row["error"] == "the token was refused"
    assert TOKEN not in json.dumps(row) and "wrong-token-000" not in json.dumps(row)


def test_timeout_keeps_last_good_figures_marked_old():
    reader = PlexReader(URL, TOKEN, transport=fake_plex())
    read(reader)

    def slow(request):
        raise httpx.ConnectTimeout("too slow", request=request)

    reader.transport = httpx.MockTransport(slow)
    row = read(reader)
    assert row["ok"] is False and row["stale"] is True
    assert row["error"] == "could not reach the server"
    assert row["streams"] == 3 and row["libraries"][0]["items"] == 120


def test_failure_with_no_past_figures_shows_no_numbers():
    row = read(PlexReader(URL, TOKEN, transport=fake_plex(status_code=500)))
    assert row["ok"] is False and row["stale"] is False and row["streams"] is None


def test_bad_shape_is_an_error_not_a_crash():
    row = read(PlexReader(URL, TOKEN, transport=fake_plex(sessions="many")))
    assert row["ok"] is False and "expected shape" in row["error"]


def test_unset_reader_reports_not_set_up():
    row = read(PlexReader("", "", transport=fake_plex()))
    assert row["ok"] is False and row["error"] == "Plex is not set up"


def test_route_is_hidden_when_unset(monkeypatch, client_factory):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    resp = client_factory().get("/api/plex")
    assert resp.status_code == 200 and resp.json() == {"configured": False, "row": None}


def test_route_reads_through_the_injected_transport(monkeypatch, pve_routes, people_file):
    from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

    env = {"PLEX_URL": URL, "PLEX_TOKEN": TOKEN}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: env)
    app = app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
        pve_transport=make_pve_transport(pve_routes), people_file=people_file,
        plex_transport=fake_plex())
    resp = admin_client(people_file, app).get("/api/plex")
    body = resp.json()
    assert resp.status_code == 200 and body["configured"] is True and body["row"]["streams"] == 3
    assert TOKEN not in resp.text
