"""NZBGet card: the reader and the route against a fake NZBGet JSON-RPC server. No real server is contacted."""

import asyncio
import base64
import json

import httpx

import app as app_module
from nzbget import NzbgetReader

USER = "nzb-user"
PASSWORD = "pw-test-789"
URL = "https://192.0.2.60:6789"
MB = 1024 * 1024


def fake_nzbget(rate=2 * MB, remaining=500, paused=False, status_code=200, groups=None, status_body=None):
    groups = [{"NZBID": 1}, {"NZBID": 2}, {"NZBID": 3}] if groups is None else groups

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/jsonrpc":
            return httpx.Response(404)
        auth = request.headers.get("Authorization", "")
        if auth != "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode():
            return httpx.Response(401)
        if status_code != 200:
            return httpx.Response(status_code)
        method = json.loads(request.read())["method"]
        if method == "status":
            body = status_body if status_body is not None else {"DownloadRate": rate, "RemainingSizeMB": remaining, "DownloadPaused": paused}
            return httpx.Response(200, json={"result": body, "id": 1})
        if method == "listgroups":
            return httpx.Response(200, json={"result": groups, "id": 1})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read())


def test_good_reply_gives_speed_queue_and_time_left():
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(rate=2 * MB, remaining=500)))
    assert row["ok"] is True and row["stale"] is False and row["error"] is None
    assert row["download_mbps"] == 2.0
    assert row["queue_items"] == 3
    assert row["remaining_mb"] == 500
    assert row["time_left_s"] == 250  # 500 MB at 2 MB/s
    assert row["paused"] is False


def test_zero_speed_gives_no_time_left():
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(rate=0, remaining=500)))
    assert row["ok"] is True and row["time_left_s"] is None


def test_paused_is_reported():
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(paused=True)))
    assert row["paused"] is True


def test_wrong_login_is_refused_and_password_is_not_shown():
    row = read(NzbgetReader(URL, USER, "wrong-pass", transport=fake_nzbget()))
    assert row["ok"] is False and row["error"] == "the login was refused"
    assert PASSWORD not in json.dumps(row) and "wrong-pass" not in json.dumps(row)


def test_timeout_keeps_last_good_figures_marked_old():
    good = NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(rate=MB, remaining=100))
    read(good)

    def slow(request):
        raise httpx.ConnectTimeout("too slow", request=request)

    good.transport = httpx.MockTransport(slow)
    row = read(good)
    assert row["ok"] is False and row["stale"] is True
    assert row["error"] == "could not reach the server"
    assert row["download_mbps"] == 1.0 and row["remaining_mb"] == 100


def test_failure_with_no_past_figures_shows_no_numbers():
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(status_code=500)))
    assert row["ok"] is False and row["stale"] is False
    assert row["download_mbps"] is None and row["error"] == "status failed (HTTP 500)"


def test_bad_shape_is_an_error_not_a_crash():
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(status_body={"DownloadRate": "fast"})))
    assert row["ok"] is False and "expected shape" in row["error"]


def test_unset_reader_reports_not_set_up():
    row = read(NzbgetReader("", "", "", transport=fake_nzbget()))
    assert row["ok"] is False and row["error"] == "NZBGet is not set up"


def test_route_is_hidden_when_unset(monkeypatch, client_factory):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    resp = client_factory().get("/api/nzbget")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False, "row": None}


def test_route_reads_through_the_injected_transport(monkeypatch, pve_routes, people_file):
    from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

    env = {"NZBGET_URL": URL, "NZBGET_USERNAME": USER, "NZBGET_PASSWORD": PASSWORD}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: env)
    app = app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
        pve_transport=make_pve_transport(pve_routes), people_file=people_file,
        nzbget_transport=fake_nzbget(rate=4 * MB, remaining=800))
    resp = admin_client(people_file, app).get("/api/nzbget")
    body = resp.json()
    assert resp.status_code == 200 and body["configured"] is True
    assert body["row"]["download_mbps"] == 4.0 and body["row"]["time_left_s"] == 200
    assert PASSWORD not in resp.text


def test_queue_total_is_the_sum_of_the_group_sizes():
    groups = [{"NZBID": 1, "FileSizeMB": 1000}, {"NZBID": 2, "FileSizeMB": 1578}]
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget(remaining=500, groups=groups)))
    assert row["ok"] is True and row["total_mb"] == 2578


def test_queue_total_is_none_when_the_sizes_are_missing():
    row = read(NzbgetReader(URL, USER, PASSWORD, transport=fake_nzbget()))
    assert row["ok"] is True and row["total_mb"] is None
