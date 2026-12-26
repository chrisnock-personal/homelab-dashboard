"""Sonarr and Radarr card: the reader and route against fake Arr APIs. No real service is contacted."""

import asyncio
import json

import httpx

import app as app_module
from arr import ArrApp, ArrReader

SONARR = "https://192.0.2.61:8989"
RADARR = "https://192.0.2.62:7878"
KEY_S = "sonarr-key-111"
KEY_R = "radarr-key-222"


def fake_arr(queue=None, history=None, missing_total=4, health=None, refuse=False, status_code=200):
    queue = {"totalRecords": 3, "records": [
        {"trackedDownloadStatus": "ok"}, {"trackedDownloadStatus": "warning"}, {"trackedDownloadStatus": "ok"}]} if queue is None else queue
    history = [{"eventType": "downloadFolderImported"}, {"eventType": "downloadFolderImported"}] if history is None else history
    health = [] if health is None else health

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("X-Api-Key")
        expected = {"192.0.2.61": KEY_S, "192.0.2.62": KEY_R}[request.url.host]
        if refuse or key != expected:
            return httpx.Response(401, json={})
        if status_code != 200:
            return httpx.Response(status_code)
        if "apikey" in request.url.params:
            return httpx.Response(400)  # the key must never travel in the URL
        path = request.url.path
        if path == "/api/v3/queue":
            return httpx.Response(200, json=queue)
        if path == "/api/v3/history/since":
            return httpx.Response(200, json=history)
        if path == "/api/v3/wanted/missing":
            return httpx.Response(200, json={"totalRecords": missing_total, "records": []})
        if path == "/api/v3/health":
            return httpx.Response(200, json=health)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def apps(sonarr_key=KEY_S, radarr_key=KEY_R):
    return (ArrApp("Sonarr", SONARR, sonarr_key), ArrApp("Radarr", RADARR, radarr_key))


def read(reader):
    return asyncio.run(reader.read_all())


def test_good_reply_gives_queue_stuck_imports_missing_and_warnings():
    rows = read(ArrReader(apps(), transport=fake_arr(health=[{"message": "Indexer down"}])))
    assert [r["name"] for r in rows] == ["Sonarr", "Radarr"]
    for row in rows:
        assert row["ok"] is True and row["stale"] is False and row["error"] is None
        assert row["queued"] == 3 and row["stuck"] == 1
        assert row["imported_recent"] == 2 and row["missing"] == 4 and row["warnings"] == 1


def test_wrong_key_is_refused_and_key_is_not_shown():
    rows = read(ArrReader(apps(sonarr_key="wrong-key-999"), transport=fake_arr()))
    sonarr = rows[0]
    assert sonarr["ok"] is False and sonarr["error"] == "the API key was refused"
    assert "wrong-key-999" not in json.dumps(rows) and KEY_S not in json.dumps(rows)
    assert rows[1]["ok"] is True


def test_timeout_keeps_last_good_figures_marked_old():
    reader = ArrReader(apps(), transport=fake_arr(missing_total=9))
    read(reader)

    def slow(request):
        raise httpx.ConnectTimeout("too slow", request=request)

    reader.transport = httpx.MockTransport(slow)
    rows = read(reader)
    sonarr = rows[0]
    assert sonarr["ok"] is False and sonarr["stale"] is True
    assert sonarr["error"] == "could not reach the server"
    assert sonarr["missing"] == 9 and sonarr["queued"] == 3


def test_failure_with_no_past_figures_shows_no_numbers():
    rows = read(ArrReader(apps(), transport=fake_arr(status_code=500)))
    assert rows[0]["ok"] is False and rows[0]["stale"] is False
    assert rows[0]["queued"] is None and rows[0]["error"] == "/api/v3/queue failed (HTTP 500)"


def test_bad_shape_is_an_error_not_a_crash():
    rows = read(ArrReader(apps(), transport=fake_arr(queue={"totalRecords": 2})))
    assert rows[0]["ok"] is False and "expected shape" in rows[0]["error"]


def test_app_without_settings_is_left_out():
    rows = read(ArrReader((ArrApp("Sonarr", "", ""), ArrApp("Radarr", RADARR, KEY_R)), transport=fake_arr()))
    assert [r["name"] for r in rows] == ["Radarr"]


def test_route_is_hidden_when_unset(monkeypatch, client_factory):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    resp = client_factory().get("/api/arr")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False, "rows": []}


def test_route_reads_through_the_injected_transport(monkeypatch, pve_routes, people_file):
    from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

    env = {"SONARR_URL": SONARR, "SONARR_API_KEY": KEY_S, "RADARR_URL": RADARR, "RADARR_API_KEY": KEY_R}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: env)
    app = app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
        pve_transport=make_pve_transport(pve_routes), people_file=people_file,
        arr_transport=fake_arr())
    resp = admin_client(people_file, app).get("/api/arr")
    body = resp.json()
    assert resp.status_code == 200 and body["configured"] is True and len(body["rows"]) == 2
    assert KEY_S not in resp.text and KEY_R not in resp.text


def test_health_warnings_keep_level_message_and_a_plain_help_link():
    health = [
        {"type": "error", "message": "Download client is unavailable.", "wikiUrl": "https://example.net/wiki/client"},
        {"type": "warning", "message": "Indexer not reachable at 192.168.1.20.", "wikiUrl": "javascript:alert(1)"},
        {"type": "weird", "message": "<img src=x onerror=alert(1)>", "wikiUrl": "http://user:pw@example.net/x"},
    ]
    row = read(ArrReader(apps(), transport=fake_arr(health=health)))[0]
    assert row["warnings"] == 3
    assert row["warning_list"] == [
        {"level": "error", "message": "Download client is unavailable.", "help": "https://example.net/wiki/client"},
        {"level": "warning", "message": "Indexer not reachable at [address removed].", "help": ""},
        {"level": "notice", "message": "<img src=x onerror=alert(1)>", "help": ""},
    ]


def test_a_warning_that_looks_like_a_secret_is_replaced_not_shown():
    health = [{"type": "warning", "message": "Sonarr API key abc123 was refused"},
              {"type": "notice", "message": "password=VALUE in the download URL"}]
    row = read(ArrReader(apps(), transport=fake_arr(health=health)))[0]
    assert [w["message"] for w in row["warning_list"]] == ["[line removed: it may hold a secret]"] * 2
    assert all("abc123" not in w["message"] and "VALUE" not in w["message"] for w in row["warning_list"])


def test_help_links_must_be_plain_http_or_https_without_a_secret_or_private_address():
    from arr import help_link
    assert help_link("https://example.net/wiki/a") == "https://example.net/wiki/a"
    assert help_link("http://example.net/wiki/a?x=1") == "http://example.net/wiki/a?x=1"
    for bad in ["javascript:alert(1)", "ftp://example.net/a", "https://user:pw@example.net/", "https://example.net/?apikey=abc",
                "http://192.168.1.5/wiki", "https://example.net/a b", None, 4]:
        assert help_link(bad) == "", bad


def test_warning_list_is_capped_and_the_count_is_full():
    from arr import MAX_WARNINGS
    health = [{"type": "notice", "message": f"note {n}"} for n in range(MAX_WARNINGS + 5)]
    row = read(ArrReader(apps(), transport=fake_arr(health=health)))[0]
    assert row["warnings"] == MAX_WARNINGS + 5 and len(row["warning_list"]) == MAX_WARNINGS
