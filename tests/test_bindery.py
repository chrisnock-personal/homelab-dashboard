"""Bindery card (#66): the reader and route against a fake Bindery. No real service is contacted.

Reply shapes are NOT checked against a real Bindery install; the fake replies follow the documented
REST paths only. The PR says so.
"""

import asyncio

import httpx

import app as app_module
from bindery import BinderyReader

URL = "https://192.0.2.70:8787"
KEY = "bindery-key-333"


def fake_bindery(queue=None, missing_total=12, health=None, refuse=False, status_code=200, timeout=False):
    queue = {"totalRecords": 4, "records": [
        {"trackedDownloadStatus": "ok"}, {"trackedDownloadStatus": "warning"},
        {"trackedDownloadStatus": "ok"}, {"trackedDownloadStatus": "ok"}]} if queue is None else queue
    health = [] if health is None else health

    def handler(request: httpx.Request) -> httpx.Response:
        if timeout:
            raise httpx.ReadTimeout("no answer", request=request)
        if refuse or request.headers.get("X-Api-Key") != KEY:
            return httpx.Response(401, json={})
        if status_code != 200:
            return httpx.Response(status_code)
        if "apikey" in request.url.params:
            return httpx.Response(400)  # the key must never travel in the URL
        path = request.url.path
        if path == "/api/v1/queue":
            return httpx.Response(200, json=queue)
        if path == "/api/v1/wanted/missing":
            return httpx.Response(200, json={"totalRecords": missing_total, "records": []})
        if path == "/api/v1/health":
            return httpx.Response(200, json=health)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read())


def test_good_reply_gives_queue_stuck_missing_and_warnings():
    row = read(BinderyReader(URL, KEY, transport=fake_bindery(health=[{"message": "Indexer down"}])))
    assert row["name"] == "Bindery"
    assert row["ok"] is True and row["stale"] is False and row["error"] is None
    assert row["queued"] == 4 and row["stuck"] == 1 and row["missing"] == 12 and row["warnings"] == 1


def test_a_bare_list_queue_reply_is_counted_too():
    queue = [{"trackedDownloadStatus": "error"}, {"trackedDownloadStatus": "ok"}]
    row = read(BinderyReader(URL, KEY, transport=fake_bindery(queue=queue)))
    assert row["ok"] is True and row["queued"] == 2 and row["stuck"] == 1


def test_wrong_credential_is_said_and_the_key_is_not_in_the_message():
    row = read(BinderyReader(URL, "wrong-key", transport=fake_bindery()))
    assert row["ok"] is False and row["queued"] is None
    assert row["error"] == "the API key was refused"
    assert "wrong-key" not in row["error"] and KEY not in row["error"]


def test_timeout_is_said_plainly():
    row = read(BinderyReader(URL, KEY, transport=fake_bindery(timeout=True)))
    assert row["ok"] is False and row["error"] == "the address did not answer in time"


def test_a_reply_in_an_unexpected_shape_is_not_guessed_at():
    row = read(BinderyReader(URL, KEY, transport=fake_bindery(queue={"oops": 1})))
    assert row["ok"] is False and row["error"] == "the queue reply was not in the expected shape"


def test_a_failed_read_after_a_good_one_keeps_the_figures_as_stale():
    good = fake_bindery()
    reader = BinderyReader(URL, KEY, transport=good)
    first = read(reader)
    assert first["ok"] is True
    reader.transport = fake_bindery(refuse=True)
    second = read(reader)
    assert second["ok"] is False and second["stale"] is True
    assert second["queued"] == 4 and second["stuck"] == 1 and second["missing"] == 12
    assert second["at"] == first["at"]
    assert second["error"] == "the API key was refused"


def test_no_good_reply_yet_means_no_figures_and_not_stale():
    row = read(BinderyReader(URL, KEY, transport=fake_bindery(status_code=500)))
    assert row["ok"] is False and row["stale"] is False and row["queued"] is None
    assert row["error"] == "/api/v1/queue failed (HTTP 500)"


def test_route_is_hidden_when_unset(monkeypatch, client_factory):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    resp = client_factory().get("/api/bindery")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False, "row": None}


def test_route_reads_through_the_injected_transport(monkeypatch, pve_routes, people_file):
    from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

    env = {"BINDERY_URL": URL, "BINDERY_API_KEY": KEY}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: env)
    app = app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
        pve_transport=make_pve_transport(pve_routes), people_file=people_file,
        bindery_transport=fake_bindery())
    resp = admin_client(people_file, app).get("/api/bindery")
    body = resp.json()
    assert resp.status_code == 200 and body["configured"] is True
    assert body["row"]["ok"] is True and body["row"]["queued"] == 4
    assert KEY not in resp.text
